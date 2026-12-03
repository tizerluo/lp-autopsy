"""C82 (owner 10-21, package section 7): the live kill exit takes decrease minimums from the price band (the mint's
C52 pattern) and sells the risky leg from what actually arrived. Offline: liquidity math, plan shape, preflight's price
guard and the follower's two phases on a fake wallet."""
from __future__ import annotations

import importlib
from math import isqrt
from types import SimpleNamespace

import pytest

import lpbot.exec.txbuild as TB
import lpbot.live.follower as F
from lpbot import v3math
from lpbot.exec.txbuild import _decrease_band_mins, _released, build_exit
from lpbot.live.follower import LiveFollower
from lpbot.types import PoolMeta, Position, TokenMeta
from lpbot.v3math.sqrtprice import get_amount0_delta, get_amount1_delta

PF = importlib.import_module("lpbot.exec.preflight")   # the module (lpbot.exec re-exports a function `preflight`)
E18 = 10 ** 18
U, B, X = "0x" + "55" * 20, "0x" + "bb" * 20, "0x" + "9b" * 20     # USDT (stable), WBNB (wrapped native), FXIon
W = "0x" + "cc" * 20
FXW = PoolMeta("bsc", "0x" + "02" * 20, "pcs_v3", TokenMeta(X, "FXIon", 18), TokenMeta(B, "WBNB", 18), 2500, 50, 0)
FXU = PoolMeta("bsc", "0x" + "87" * 20, "pcs_v3", TokenMeta(U, "USDT", 18), TokenMeta(X, "FXIon", 18), 2500, 50, 0)
ODD = PoolMeta("bsc", "0x" + "77" * 20, "pcs_v3", TokenMeta("0x" + "71" * 20, "AAA", 18),
               TokenMeta("0x" + "72" * 20, "BBB", 18), 2500, 50, 0)                 # neither leg stable / native
CFG = {"bsc": {"stables": [U], "wrapped_native": B, "npm": "0x" + "46" * 20, "router": "0x" + "13" * 20,
               "quoter_v2": "0x" + "b0" * 20}}
NOW = 1_792_540_975
LO, HI, LIQ = -30900, -30650, 44_660_000_000_000_000_000          # the 10-21 00:02Z live position (#100003 range)


def _pos(meta=FXW, lo=LO, hi=HI, liq=LIQ, fees=(0, 0)):
    return Position("live", f"bsc:{meta.address}", lo, hi, liq, 0, 0, 0, 0, fees0=fees[0], fees1=fees[1],
                    is_virtual=False, token_id=100003)


def _pool_gives(sp, lo, hi, liq):
    """What a full decrease pays at slot0 sqrt price sp: amounts rounded DOWN, in / below / above range by the tick."""
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    t = v3math.get_tick_at_sqrt_ratio(sp)
    if t < lo:
        return get_amount0_delta(sa, sb, liq, False), 0
    if t < hi:
        return get_amount0_delta(sp, sb, liq, False), get_amount1_delta(sa, sp, liq, False)
    return 0, get_amount1_delta(sa, sb, liq, False)


def _passes(sp, mins, lo=LO, hi=HI, liq=LIQ):
    a0, a1 = _pool_gives(sp, lo, hi, liq)
    return a0 >= mins[0] and a1 >= mins[1]


# ----------------------------------------------------------------------------- liquidity math
def test_the_1021_decrease_passes_one_tick_lower_and_still_guards_the_price():
    """10-21 00:02:51Z: built one tick inside the range floor (-30899), simulated at -30900; the flat x 0.995 minimum on
    the WBNB leg reverted the decrease ('Price slippage check'). The band minimums pass it and every price in the band,
    and still refuse a move well beyond the 50 bp tolerance."""
    sp = v3math.get_sqrt_ratio_at_tick(-30899) + 10 ** 12
    old = _released(FXW, _pos(), sp, 50)[:2]
    pre = v3math.get_sqrt_ratio_at_tick(-30900)
    assert not _passes(pre, old)                                               # the old rule's failure
    m0, m1, (b0, b1) = _decrease_band_mins(_pos(), sp, 50)
    assert _passes(pre, (m0, m1))
    for k in range(0, 101):
        assert _passes(b0 + (b1 - b0) * k // 100, (m0, m1))
    assert not _passes(b1 * 1_002 // 1_000, (m0, m1))                          # above the band: too little FXIon
    # below the band the minimum on the WBNB leg is 0 here (the band reaches below the range floor), so the price
    # bound on that side is preflight's explicit guard (next tests); the amounts guard the side still inside the range
    assert m1 == 0 and m0 > 0


def test_mid_range_band_mins_bound_both_sides():
    sp = v3math.get_sqrt_ratio_at_tick(-30775)
    m0, m1, (b0, b1) = _decrease_band_mins(_pos(), sp, 50)
    assert m0 > 0 and m1 > 0
    assert _passes(b0, (m0, m1)) and _passes(b1, (m0, m1)) and _passes(sp, (m0, m1))
    assert not _passes(b1 * 1_002 // 1_000, (m0, m1)) and not _passes(b0 * 998 // 1_000, (m0, m1))
    flat = _released(FXW, _pos(), sp, 50)[:2]
    assert m0 < flat[0] and m1 < flat[1]                                       # looser than the flat rule ...
    assert not _passes(v3math.get_sqrt_ratio_at_tick(-30775 + 2 * 50 + 50), (m0, m1))  # ... but not unbounded


def test_a_band_covering_both_range_ends_is_narrowed_and_dust_is_refused():
    lo, hi = -10, 10
    sp, liq = v3math.get_sqrt_ratio_at_tick(0), 10 ** 21
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    m0, m1, (b0, b1) = _decrease_band_mins(_pos(lo=lo, hi=hi, liq=liq), sp, 50)
    assert m0 > 0 and m1 > 0 and sa < b0 < sp < b1 < sb
    assert not _passes(isqrt(sp * sp * 27_183 // 10_000), (m0, m1), lo, hi, liq)
    for t in (-8, 8):
        assert not _passes(v3math.get_sqrt_ratio_at_tick(t), (m0, m1), lo, hi, liq)
    with pytest.raises(ValueError, match="degenerate"):
        _decrease_band_mins(_pos(lo=lo, hi=hi, liq=1), sp, 50)


def test_out_of_range_position_keeps_its_only_leg_bounded():
    sp = v3math.get_sqrt_ratio_at_tick(-31200)                                 # below the range: all FXIon
    m0, m1, _ = _decrease_band_mins(_pos(), sp, 50)
    full0 = _pool_gives(sp, LO, HI, LIQ)[0]
    assert m1 == 0 and 0.999 * full0 < m0 <= full0


# ----------------------------------------------------------------------------- plan
def test_build_exit_band_declares_the_band_and_builds_no_swap():
    sp = v3math.get_sqrt_ratio_at_tick(-30775)
    p = build_exit(FXW, CFG, W, _pos(fees=(3, 5)), sp, 50, NOW + 260, swap_to_target=False, band=True)
    assert p.expected["kinds"] == ["decrease", "collect", "burn"] and p.expected["swap"] is None
    d = p.expected["decrease"]
    m0, m1, (b0, b1) = _decrease_band_mins(_pos(), sp, 50)
    assert (d["amount0_min"], d["amount1_min"]) == (m0, m1)
    assert (d["sqrt_price_min"], d["sqrt_price_build"], d["sqrt_price_max"]) == (b0, sp, b1)
    with pytest.raises(ValueError, match="swap_to_target"):
        build_exit(FXW, CFG, W, _pos(), sp, 50, NOW + 260, band=True)


def test_default_exit_and_rebalance_are_unchanged():
    sp = v3math.get_sqrt_ratio_at_tick(-30775)
    p = build_exit(FXU, CFG, W, _pos(FXU, -35400, -35150), v3math.get_sqrt_ratio_at_tick(-35300), 50, NOW)
    assert p.expected["kinds"] == ["decrease", "collect", "burn", "approve", "swap"]
    assert "sqrt_price_min" not in p.expected["decrease"]
    flat = _released(FXW, _pos(), sp, 50)[:2]
    q = build_exit(FXW, CFG, W, _pos(), sp, 50, NOW, swap_to_target=False)
    assert (q.expected["decrease"]["amount0_min"], q.expected["decrease"]["amount1_min"]) == flat


# ----------------------------------------------------------------------------- preflight price guard
def _guard(monkeypatch, sp_now, exp, kinds=("decrease", "collect", "burn")):
    monkeypatch.setattr(PF.abi, "dec_slot0", lambda raw: (sp_now, 0, 0))
    rpc = SimpleNamespace(eth_call=lambda to, data, block=None: b"")
    steps = [{"kind": k} for k in kinds]
    return PF._check_price_band(rpc, exp, steps, "latest", "decrease"), PF._check_mint_price(rpc, exp, steps, "latest")


def test_preflight_guards_a_band_exit_price_and_ignores_plans_without_a_band(monkeypatch):
    sp = v3math.get_sqrt_ratio_at_tick(-30775)
    p = build_exit(FXW, CFG, W, _pos(), sp, 50, NOW + 260, swap_to_target=False, band=True)
    d = p.expected["decrease"]
    assert _guard(monkeypatch, sp, p.expected) == ([], [])
    out, mint = _guard(monkeypatch, d["sqrt_price_max"] + 1, p.expected)
    assert len(out) == 1 and out[0].startswith("decrease price guard") and mint == []
    assert _guard(monkeypatch, d["sqrt_price_min"] - 1, p.expected)[0][0].startswith("decrease price guard")
    flat = build_exit(FXW, CFG, W, _pos(), sp, 50, NOW, swap_to_target=False)
    assert _guard(monkeypatch, sp * 2, flat.expected) == ([], [])             # no band declared: amounts only


def test_review_p4_a_position_at_or_beyond_the_edge_of_a_narrow_range_is_bounded_not_refused():
    lo, hi, liq = 0, 50, 10 ** 21
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    for sp in (sb, sb + 10 ** 12, sa, sa - 10 ** 12):
        m0, m1, (b0, b1) = _decrease_band_mins(_pos(lo=lo, hi=hi, liq=liq), sp, 50)
        assert m0 > 0 or m1 > 0
        assert _passes(sp, (m0, m1), lo, hi, liq) and _passes(b0, (m0, m1), lo, hi, liq)
        assert _passes(b1, (m0, m1), lo, hi, liq)
    m0, m1, _ = _decrease_band_mins(_pos(lo=lo, hi=hi, liq=liq), sb, 50)
    assert not _passes(isqrt(sb * sb * 9_900 // 10_000), (m0, m1), lo, hi, liq)     # a 1 % drop is refused


# ----------------------------------------------------------------------------- follower: two phases
def _transfer(token, frm, to, amount):
    pad = lambda a: "0x" + "0" * 24 + a.lower()[2:]                       # noqa: E731
    return {"address": token, "topics": [F.TRANSFER_T0, pad(frm), pad(to)], "data": hex(amount)}


class _Sender:
    """Phase 1 pays `gives` through the collect receipt and applies `other` (unrelated wallet transfers that land
    during the exit); `on_exit` runs after it (e.g. the price moves)."""

    def __init__(self, wallet, gives, other=None, on_exit=None):
        self.wallet, self.w, self.gives, self.other, self.on_exit, self.plans = W, wallet, gives, other or {}, on_exit, []

    def execute(self, plan):
        self.plans.append(plan)
        if plan.kind == "exit":
            for t, v in {**self.gives}.items():
                self.w[t] = self.w.get(t, 0) + v
            for t, v in self.other.items():
                self.w[t] = self.w.get(t, 0) + v
            if self.on_exit:
                self.on_exit()
            logs = [_transfer(t, "0x" + "99" * 20, W, v) for t, v in self.gives.items()]
            logs.append(_transfer(X, W, "0x" + "98" * 20, 5))                    # an outgoing transfer is not proceeds
            return [{"kind": "decrease", "tx_hash": "0xd", "receipt": {"logs": []}},
                    {"kind": "collect", "tx_hash": "0xc", "receipt": {"logs": logs}},
                    {"kind": "burn", "tx_hash": "0xb", "receipt": {"logs": []}}]
        if plan.kind == "oneplan":
            return [{"kind": "decrease"}, {"kind": "collect"}, {"kind": "burn"}, {"kind": "approve"}, {"kind": "swap"}]
        self.w[plan.t_in] -= plan.amount
        return [{"kind": "approve", "tx_hash": "0xa"}, {"kind": "swap", "tx_hash": "0xs"}]


@pytest.fixture
def run(tmp_path, monkeypatch):
    def make(meta, wallet, gives, other=None, crash=False, pos=None, tick=-30775, rate_after=20):
        got = {"exit": [], "quote": []}
        rate = [30]
        p_ = pos or _pos(meta)
        sp = v3math.get_sqrt_ratio_at_tick(tick)
        monkeypatch.setattr(F, "position", lambda rpc, cfg, m, tid: p_)
        monkeypatch.setattr(F, "price", lambda rpc, m: (sp, tick))
        monkeypatch.setattr(F, "balance", lambda rpc, token, who: wallet.get(token.lower(), 0))

        def quoter_out(rpc, cfg, m, zfo, amt):
            got["quote"].append((zfo, amt))
            return int(amt * rate[0])
        monkeypatch.setattr(F, "quoter_out", quoter_out)

        def bx(m, cfg, w, pos_, sp_, slip, deadline, **kw):
            got["exit"].append({k: v for k, v in kw.items() if k != "quote_out"})
            if not kw.get("band"):
                return SimpleNamespace(kind="oneplan")
            m0, m1, (b0, b1) = _decrease_band_mins(pos_, sp_, slip)
            return SimpleNamespace(kind="exit", expected={"decrease": {"amount0_min": m0, "amount1_min": m1,
                                                                       "sqrt_price_min": b0, "sqrt_price_max": b1}})
        monkeypatch.setattr(F, "build_exit", bx)

        real_bs = TB.build_swap

        def bs(m, cfg, w, zfo, amt, out, slip, **kw):
            t_in = (m.token0 if zfo else m.token1).address.lower()
            real = real_bs(m, CFG, w, zfo, amt, out, slip, **kw)                 # the real calldata and expectations
            return SimpleNamespace(kind="swap", t_in=t_in, amount=amt, out=out, zfo=zfo, real=real)
        monkeypatch.setattr(TB, "build_swap", bs)
        s = _Sender(wallet, gives, other, on_exit=(lambda: rate.__setitem__(0, rate_after)) if crash else None)
        f = LiveFollower(tmp_path / "paper", tmp_path / "live", None, CFG, None, {}, 90.0, s, clock=lambda: NOW)
        return f, s, got
    return make


FX_IN = 1_310_000_000_000_000_000


def test_kill_exit_sells_exactly_the_risky_leg_the_collect_paid(run):
    wallet = {U: 5 * E18, X: 7 * 10 ** 15}                                   # loose FXIon dust already in the wallet
    f, s, got = run(FXU, wallet, {U: 44 * E18, X: FX_IN})
    txs = f.exit(FXU, 100003, kill=True)
    assert got["exit"] == [{"swap_to_target": False, "band": True}]
    swap = s.plans[1]
    assert swap.kind == "swap" and swap.t_in == X and swap.amount == FX_IN     # the collect's FXIon, not the dust
    assert [t["kind"] for t in txs] == ["decrease", "collect", "burn", "approve", "swap"]
    assert wallet[X] == 7 * 10 ** 15                                          # the dust stays


def _band_max_risky(pos, tick, k=1):
    sp = v3math.get_sqrt_ratio_at_tick(tick)
    _, _, (b0, b1) = _decrease_band_mins(pos, sp, 50)
    sa, sb = v3math.get_sqrt_ratio_at_tick(pos.tick_lower), v3math.get_sqrt_ratio_at_tick(pos.tick_upper)
    return max(v3math.get_amounts_for_liquidity(p, sa, sb, pos.liquidity)[k] for p in (b0, sp, b1))


def test_review_p1_the_swap_is_anchored_before_phase_1_and_refused_after_a_drop(run):
    """The anchor is quoted before phase 1 for the most FXIon the band can release; after a one-third drop the fresh
    quote is far below it per unit, so the exit refuses (pauses) instead of selling at the new price. A move within
    the slippage still sells, at the fresh quote."""
    f, s, got = run(FXU, {U: 0, X: 0}, {U: 44 * E18, X: FX_IN}, crash=True)
    with pytest.raises(RuntimeError, match="below the build-time anchor"):
        f.exit(FXU, 100003, kill=True)
    assert got["quote"][0] == (False, _band_max_risky(_pos(FXU), -30775)) and len(s.plans) == 1
    f, s, got = run(FXU, {U: 0, X: 0}, {U: 44 * E18, X: FX_IN}, crash=True, rate_after=30)
    f.exit(FXU, 100003, kill=True)
    assert s.plans[1].amount == FX_IN and s.plans[1].out == FX_IN * 30


def test_review_r3_p1_the_swap_minimum_is_the_anchor_less_the_slippage_not_twice(run):
    """Round 3: a fresh quote 40 bp below the anchor passes the check; the swap's amountOutMinimum (calldata and the
    declared expectation) must still be the anchor less 50 bp, not the fresh quote less another 50 bp."""
    from lpbot.exec import encode
    f, s, got = run(FXU, {U: 0, X: 0}, {U: 44 * E18, X: FX_IN}, crash=True, rate_after=30 * 0.996)
    f.exit(FXU, 100003, kill=True)
    real = s.plans[1].real
    floor = -(-(30 * FX_IN) * 9_950 // 10_000)                   # anchor per unit (rate 30) x received, less 50 bp
    d = encode.decode_calldata(real.calls[1].data)
    assert d.kind == "swap" and d.args["amount_out_min"] == real.expected["swap"]["amount_out_min"]
    assert abs(d.args["amount_out_min"] - floor) <= 1 and d.args["amount_out_min"] > int(FX_IN * 30 * 0.996) * 9_950 // 10_000
    assert real.expected["swap"]["quote_out"] == int(FX_IN * 30 * 0.996)          # preflight still checks the fresh quote


def test_review_r2_p1_a_range_entry_inside_the_band_is_anchored(run):
    """Round 2: built at the range edge where the position holds no FXIon (token1 of USDT/FXIon at the lower tick);
    a move inside the band releases FXIon. The anchor is the most FXIon the band can release, never a fresh quote."""
    pos = _pos(FXU)
    f, s, got = run(FXU, {U: 0, X: 0}, {U: 80 * E18, X: 10 ** 16}, pos=pos, tick=LO)
    sa = v3math.get_sqrt_ratio_at_tick(LO)
    assert v3math.get_amounts_for_liquidity(sa, sa, v3math.get_sqrt_ratio_at_tick(HI), LIQ)[1] == 0
    f.exit(FXU, 1, kill=True)
    anchor = got["quote"][0]
    assert anchor == (False, _band_max_risky(pos, LO)) and anchor[1] > 0
    assert s.plans[1].amount == 10 ** 16


def test_review_r2_p1_fees_on_a_position_out_of_range_are_anchored_on_the_whole_risky_side(run):
    """Band entirely below the range (all USDT): no FXIon principal can arrive, but fees accrued in range can (owed
    fees are not poked). They are sold against a per-unit anchor on the range's whole FXIon side, not refused."""
    pos = _pos(FXU)
    f, s, got = run(FXU, {U: 0, X: 0}, {U: 80 * E18, X: 3 * 10 ** 15}, pos=pos, tick=LO - 2000)
    f.exit(FXU, 1, kill=True)
    sa, sb = v3math.get_sqrt_ratio_at_tick(LO), v3math.get_sqrt_ratio_at_tick(HI)
    assert got["quote"][0] == (False, v3math.get_amounts_for_liquidity(sb, sa, sb, LIQ)[1])
    assert s.plans[1].amount == 3 * 10 ** 15


def test_review_p2_other_transfers_do_not_change_the_amount_sold_or_make_it_ambiguous(run):
    f, s, _ = run(FXU, {U: 0, X: 0}, {U: 44 * E18, X: FX_IN}, other={X: 7 * E18})   # an unrelated deposit
    f.exit(FXU, 100003, kill=True)
    assert s.plans[1].amount == FX_IN                                         # not FX_IN + 7
    f, s, _ = run(FXU, {U: 0, X: 20 * E18}, {U: 44 * E18, X: FX_IN}, other={X: -15 * E18})   # an outgoing transfer
    with pytest.raises(RuntimeError, match="ambiguous"):
        f.exit(FXU, 100003, kill=True)
    assert len(s.plans) == 1                                                  # phase 1 done, no swap guessed


def test_kill_exit_without_risky_proceeds_or_target_leg_sends_no_swap(run):
    f, s, got = run(FXU, {U: E18}, {U: 89 * E18})                             # all came out as USDT
    assert [t["kind"] for t in f.exit(FXU, 1, kill=True)] == ["decrease", "collect", "burn"] and len(s.plans) == 1
    f, s, got = run(ODD, {}, {ODD.token0.address.lower(): E18, ODD.token1.address.lower(): E18})
    assert len(f.exit(ODD, 1, kill=True)) == 3 and len(s.plans) == 1 and got["quote"] == []


def test_review_p5_only_a_kill_takes_the_band_exit(run):
    f, s, got = run(FXU, {U: 0, X: 0}, {U: 44 * E18, X: FX_IN})
    assert len(f.exit(FXU, 1)) == 5 and got["exit"] == [{}]                   # default: the one-plan exit
    cur = {"pool": "bsc:" + FXU.address, "token_id": 1, "tick_lower": LO, "tick_upper": HI}
    seen = []
    f.exit = lambda meta, tid, kill=False: seen.append(kill) or []
    base = {"id": "t", "pool": "bsc:" + FXU.address, "tick_lower": LO, "tick_upper": HI}
    other = "bsc:" + FXW.address
    ks = {"ts": NOW, "prev": cur["pool"], "pool": other, "reason": "kill_exit"}
    for tgt, want in (({**base, "flat": True}, True), ({**base, "halted": True}, True),
                      ({**base, "tick_lower": None}, True), ({**base, "pool": other}, False),
                      ({**base, "pool": other, "switch": ks}, True),                       # round 2: kill to an open backup
                      ({**base, "pool": other, "switch": {**ks, "reason": "weekly"}}, False),
                      ({**base, "pool": other, "switch": {**ks, "prev": "bsc:0x" + "11" * 20}}, False)):
        f._execute("exit", FXU, tgt, cur)
        assert seen[-1] is want, tgt
