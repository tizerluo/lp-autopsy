"""M4a C43 (owner default 2026-10-19, option B, pending veto): the live main follower follows the engine into a pool whose
quote leg the slot does not hold (FXIon/WBNB after the E11 kill exit left the slot in USDT). The open first converts
the slot's USDT into WBNB through the chain's USD reference pool, then swaps to the pool's ratio and mints, all inside
the $90 budget and the same caps. Offline: wallet balances, quotes and sends are faked; the fork test
(tests/test_exec_fork.py::test_fork_cross_quote_open_from_the_real_wallet) runs the same open on an anvil fork."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import lpbot.exec.txbuild as TB
import lpbot.live.follower as F
from lpbot.exec.sender import CapExceeded, SendGuard, SendPaused, Sender
from lpbot.live import recon
from lpbot.live.follower import LiveFollower
from lpbot.types import PoolMeta, TokenMeta

E18 = 10 ** 18
U, B, X = "0x" + "55" * 20, "0x" + "bb" * 20, "0x" + "9b" * 20     # USDT (stable), WBNB (wrapped native), FXIon
PX = {U: 1.0, B: 600.0, X: 34.0}                                   # USD per whole token
W = "0x" + "cc" * 20
FXW = PoolMeta("bsc", "0x" + "02" * 20, "pcs_v3", TokenMeta(X, "FXIon", 18), TokenMeta(B, "WBNB", 18), 2500, 50, 0)
FXU = PoolMeta("bsc", "0x" + "87" * 20, "pcs_v3", TokenMeta(U, "USDT", 18), TokenMeta(X, "FXIon", 18), 2500, 50, 0)
REF = PoolMeta("bsc", "0x" + "36" * 20, "pcs_v3", TokenMeta(U, "USDT", 18), TokenMeta(B, "WBNB", 18), 500, 10, 0)
CFG = {"bsc": {"stables": [U], "wrapped_native": B, "npm": "0x" + "46" * 20, "router": "0x" + "13" * 20,
               "quoter_v2": "0x" + "b0" * 20}}
NOW = 1_792_380_000


def usd(chain, token):
    return PX[token.lower()] / E18


class Wallet(dict):
    """Raw balances; swaps fill at the USD price less 0.2 %."""

    def swap(self, t_in, t_out, amount):
        self[t_in] -= amount
        out = int(amount * PX[t_in] / PX[t_out] * 0.998)
        self[t_out] = self.get(t_out, 0) + out
        return out


class FakeSender(Sender):
    def __init__(self, d, wallet: Wallet):
        self.guard, self.wallet, self.w, self.plans = SendGuard(d, clock=lambda: NOW), W, wallet, []
        self.chain = "bsc"

    def spent_today(self):
        return self.guard.spent_today()

    def execute(self, plan):
        self.plans.append(plan)
        if plan.kind == "swap":
            self.w.swap(plan.t_in, plan.t_out, plan.amount)
            return [{"kind": "swap", "tx_hash": f"0x{len(self.plans)}"}]
        self.w[plan.t0] -= plan.a0
        self.w[plan.t1] -= plan.a1
        return [{"kind": "mint", "tx_hash": f"0x{len(self.plans)}", "receipt": {}}]


def quote(rpc, cfg, meta, zfo, amt):
    """Quoter: the same fill as Wallet.swap."""
    t_in, t_out = (meta.token0, meta.token1) if zfo else (meta.token1, meta.token0)
    return int(amt * PX[t_in.address.lower()] / PX[t_out.address.lower()] * 0.998)


def to_half(meta, sp, lo, hi, a0, a1):
    """Ratio sizing: half the value in each leg (swap half the excess of the larger leg)."""
    v0, v1 = a0 * PX[meta.token0.address.lower()], a1 * PX[meta.token1.address.lower()]
    if v0 > v1:
        return True, int((v0 - v1) / 2 / PX[meta.token0.address.lower()])
    return False, int((v1 - v0) / 2 / PX[meta.token1.address.lower()])


@pytest.fixture
def env(tmp_path, monkeypatch):
    wallet = Wallet({U: 89_871_208_644_749_810_000, B: 61_379_679_294_660, X: 10_300_317_649_820_244})
    monkeypatch.setattr(F, "balance", lambda rpc, token, who: wallet.get(token.lower(), 0))
    monkeypatch.setattr(F, "price", lambda rpc, meta: (2 ** 96, -30586))
    monkeypatch.setattr(F, "quoter_out", quote)
    monkeypatch.setattr(F, "minted_token_id", lambda rc, npm, w: 4242)
    monkeypatch.setattr(F, "swap_size_to_target", to_half)

    def build_swap(meta, cfg, w, zfo, amt, out, slip):
        t_in, t_out = (meta.token0, meta.token1) if zfo else (meta.token1, meta.token0)
        return SimpleNamespace(kind="swap", pool=meta.address, t_in=t_in.address.lower(), t_out=t_out.address.lower(),
                               amount=amt)
    monkeypatch.setattr(TB, "build_swap", build_swap)
    monkeypatch.setattr(F, "build_open", lambda meta, cfg, w, dec, a0, a1, *a, **k: SimpleNamespace(
        kind="mint", pool=meta.address, a0=a0, a1=a1, lo=dec.tick_lower, hi=dec.tick_upper,
        t0=meta.token0.address.lower(), t1=meta.token1.address.lower()))
    live = tmp_path / "live"
    live.mkdir()
    # the production live book after the E11 exit (live_status.json 10-19 02:52Z): the slot holds 89.70 USDT of the
    # wallet's 89.87 plus 0.0103 FXIon dust; the 0.00006 WBNB in the wallet is not the slot's
    (live / "live_book.json").write_text(json.dumps({
        "budget_usd": 90.0, "chain": "bsc", "quote": U, "gas_usd": 0.0622, "n_actions": 2,
        "loose": {U: 89_700_911_106_427_284_462, X: 10_300_317_649_820_244},
        "basket": {X: 1_273_690_278_350_935_298, U: 46_524_910_446_425_488_627}, "value_open": 89.8914,
        "paper_open": None, "opened_ts": 1792286069}))
    s = FakeSender(live / "exec", wallet)
    f = LiveFollower(tmp_path / "paper", live, None, CFG, usd, {"bsc:" + FXW.address: FXW, "bsc:" + FXU.address: FXU},
                     90.0, s, funding_pools=(REF,), clock=lambda: NOW)
    return f, s, wallet


SLOT_U, DUST_X, WALLET_U, WALLET_B = 89_700_911_106_427_284_462, 10_300_317_649_820_244, 89_871_208_644_749_810_000, \
    61_379_679_294_660


def _value(a0, a1, meta):
    return (a0 * PX[meta.token0.address.lower()] + a1 * PX[meta.token1.address.lower()]) / E18


def test_cross_quote_open_converts_the_slot_usdt_then_swaps_to_ratio_and_mints(env):
    f, s, w = env
    txs, tid = f.open_at(FXW, -30700, -30350)
    conv, ratio, mint = s.plans
    assert tid == 4242 and [t["kind"] for t in txs] == ["swap", "swap", "mint"]
    # 1) USDT -> WBNB through the reference pool: the budget less what the slot already holds of the pool's legs (its
    #    FXIon dust, C43 review 2), from the slot's USDT only (never the wallet's 0.17 surplus)
    held = DUST_X * PX[X] / E18
    assert (conv.pool, conv.t_in, conv.t_out) == (REF.address, U, B)
    assert conv.amount == int((90.0 - held) / usd("bsc", U)) and conv.amount <= SLOT_U
    assert w[U] == WALLET_U - conv.amount
    # 2) to the pool's ratio inside FXIon/WBNB, from the converted WBNB plus the FXIon dust (wallet WBNB dust stays)
    got = int(conv.amount * PX[U] / PX[B] * 0.998)
    assert (ratio.pool, ratio.t_in, ratio.t_out) == (FXW.address, B, X)
    assert ratio.amount == to_half(FXW, 0, 0, 0, DUST_X, got)[1]
    # 3) mint at the paper ticks with everything the slot now holds of both legs
    assert (mint.pool, mint.lo, mint.hi) == (FXW.address, -30700, -30350)
    assert mint.a1 == got - ratio.amount and mint.a0 == DUST_X + int(ratio.amount * PX[B] / PX[X] * 0.998)
    assert w[B] == WALLET_B and w[X] == 0                              # the wallet's own WBNB dust untouched
    assert 89.0 < _value(mint.a0, mint.a1, FXW) < 90.0                 # inside the $90 budget, ~0.4 % friction


def test_no_funding_pool_refuses_before_anything_is_sent(env):
    f, s, w = env
    f.funding_pools = ()
    with pytest.raises(RuntimeError, match="no funding pool"):
        f.open_at(FXW, -30700, -30350)
    assert s.plans == []


def test_same_quote_pool_opens_with_what_the_slot_holds_without_converting(env):
    """FXIon/USDT (option C path): the slot holds 89.70 USDT + 0.0103 FXIon ($90.05 > budget): both legs scaled to the
    $90 budget, no conversion, the wallet's surplus never touched."""
    f, s, w = env
    f.open_at(FXU, -1000, 1000)
    assert [p.kind for p in s.plans] == ["swap", "mint"] and s.plans[0].pool == FXU.address and s.plans[0].t_in == U
    assert w[U] >= WALLET_U - SLOT_U
    assert 89.5 < _value(s.plans[-1].a0, s.plans[-1].a1, FXU) <= 90.0


def test_too_little_capital_refuses_before_anything_is_sent(env):
    f, s, w = env
    bk = f.book()
    bk["loose"][U] = 30 * E18
    f._write("live_book.json", bk)
    with pytest.raises(RuntimeError, match="slot holds"):
        f.open_at(FXU, -1000, 1000)
    assert s.plans == []


def test_review3_too_little_capital_refuses_before_the_conversion(env):
    """C43 review 3: $30 of USDT for FXIon/WBNB. The deployable amount (conversion quote less slippage) is checked
    BEFORE anything is broadcast: zero broadcasts, refuse (before the fix the USDT -> WBNB swap went out first)."""
    f, s, w = env
    bk = f.book()
    bk["loose"] = {U: 30 * E18}
    f._write("live_book.json", bk)
    with pytest.raises(RuntimeError, match="slot holds .* deployable"):
        f.open_at(FXW, -30700, -30350)
    assert s.plans == [] and not [r for r in s.guard.records() if r.get("event") == "broadcast"]
    assert w[U] == WALLET_U and w[B] == WALLET_B


def test_review2_both_legs_held_open_without_converting(env):
    """C43 review 2: the slot holds $45 of WBNB and $45 of FXIon and no USDT: it opens from both legs, no conversion
    is demanded and nothing is swapped (already at the 50/50 the fake sizing asks for)."""
    f, s, w = env
    hb, hx = int(45 / PX[B] * E18), int(45 / PX[X] * E18)
    w.update({U: 0, B: hb + WALLET_B, X: hx})
    bk = f.book()
    bk["loose"] = {B: hb, X: hx}
    f._write("live_book.json", bk)
    f.open_at(FXW, -30700, -30350)
    assert [p.kind for p in s.plans] == ["mint"]
    mint = s.plans[0]
    assert (mint.a0, mint.a1) == (hx, hb) and w[B] == WALLET_B           # the wallet's own WBNB dust stays


def test_c54_dust_conversion_is_not_sent_but_a_small_ratio_swap_is(env):
    """C54 (fork rehearsal of the C52 resume): the slot holds ~$89.5 of WBNB + FXIon and $0.05 of USDT. Converting the
    $0.05 (approve + swap, ~$0.02 of gas on BSC) is skipped and the USDT dust stays loose; the $0.15 ratio swap still
    goes (C54 review: the ratio swap is never skipped)."""
    f, s, w = env
    hb, hx = int(44.9 / PX[B] * E18), int(44.6 / PX[X] * E18)
    du = 52_181_561_321_810_926
    w.update({U: 222_478_000_000_000_000, B: hb + WALLET_B, X: hx})
    bk = f.book()
    bk["loose"] = {U: du, B: hb, X: hx}
    f._write("live_book.json", bk)
    f.open_at(FXW, -30700, -30350)
    assert [p.kind for p in s.plans] == ["swap", "mint"] and s.plans[0].pool == FXW.address
    assert s.plans[0].amount * PX[s.plans[0].t_in] / E18 < 1.0          # a sub-$1 ratio swap, sent
    assert w[U] == 222_478_000_000_000_000                             # no conversion of the USDT dust


def test_c54_review_a_small_ratio_swap_the_mint_depends_on_is_sent_and_the_full_budget_deployed(env, monkeypatch):
    """C54 review repro: the slot holds $90 of FXIon only and the price sits just above the range's lower end, where
    the position needs a small WBNB leg: the required ratio swap is ~$0.89. Skipping it (3ccebec) left the mint with
    no WBNB, so it took almost nothing of the $90. With the real sizing and liquidity math the swap goes and ~$90 is
    minted."""
    from lpbot import v3math
    from lpbot.exec.txbuild import swap_size_to_target
    f, s, w = env
    lo, hi = -28700, -28350
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    sp = sa * 100_017 // 100_000                                       # 1.7 ticks above the lower end
    monkeypatch.setattr(F, "price", lambda rpc, meta: (sp, v3math.get_tick_at_sqrt_ratio(sp)))
    monkeypatch.setattr(F, "swap_size_to_target", swap_size_to_target)
    hx = int(90 / PX[X] * E18)
    w.update({U: 0, B: WALLET_B, X: hx})
    bk = f.book()
    bk["loose"] = {X: hx}
    f._write("live_book.json", bk)
    # without the swap the mint takes nothing: the WBNB leg binds at zero
    liq0 = v3math.get_liquidity_for_amounts(sp, sa, sb, hx, 0)
    assert sum(a * PX[t] for a, t in zip(v3math.get_amounts_for_liquidity(sp, sa, sb, liq0), (X, B))) / E18 < 1.0
    f.open_at(FXW, lo, hi)
    swap, mint = s.plans
    assert (swap.kind, swap.pool, swap.t_in, swap.t_out) == ("swap", FXW.address, X, B)
    assert 0.8 < swap.amount * PX[X] / E18 < 1.0                       # the reviewer's ~$0.89 swap
    liq = v3math.get_liquidity_for_amounts(sp, sa, sb, mint.a0, mint.a1)
    took = v3math.get_amounts_for_liquidity(sp, sa, sb, liq)
    assert sum(a * PX[t] for a, t in zip(took, (X, B))) / E18 > 89.0   # the full budget, less the swap friction


def test_c54_a_conversion_worth_a_dollar_or_more_still_goes(env):
    f, s, w = env
    hb, hx = int(43.0 / PX[B] * E18), int(45.0 / PX[X] * E18)
    w.update({B: hb + WALLET_B, X: hx})
    bk = f.book()
    bk["loose"] = {U: 2 * E18, B: hb, X: hx}
    f._write("live_book.json", bk)
    f.open_at(FXW, -30700, -30350)
    assert [p.kind for p in s.plans][0] == "swap" and s.plans[0].pool == REF.address and abs(s.plans[0].amount - 2 * E18) < 10 ** 6


def test_daily_cap_still_refuses_the_whole_open_before_the_conversion(env):
    f, s, w = env
    s.guard.audit({"event": "broadcast", "spend_usd": 30.0, "tx_hash": "0xold"})       # $30 of new capital today
    with pytest.raises(CapExceeded):
        f.open_at(FXW, -30700, -30350)                                 # 30 + 2 x 90 > 200
    assert s.plans == []


def test_balances_and_live_book_debit_the_converted_usdt(env):
    """_balances covers the funding token and the slot's loose tokens, so the book debits the USDT the conversion spent
    (with the pool's two tokens only, the 89.70 USDT would stay in the book next to the new position: equity ~$179)."""
    f, s, w = env
    f.rpc = SimpleNamespace(call=lambda m, p: hex(10 ** 16))
    before = f._balances(FXW)
    assert set(before) == {U, B, X, "native"}
    _, _ = f.open_at(FXW, -30700, -30350)
    after = f._balances(FXW)
    conv, mint = s.plans[0], s.plans[-1]
    pos = {X: mint.a0, B: mint.a1}
    bk = recon.book_apply(f.book(), "open", before, after, 600.0 / E18, NOW, pos, {t: usd("bsc", t) for t in PX}, None)
    assert bk["loose"][U] == SLOT_U - conv.amount and bk["loose"][B] == 0 and bk["loose"][X] == 0
    ev = recon.evaluate(bk, pos, {}, {t: usd("bsc", t) for t in PX}, None)
    assert 89.0 < ev["equity"] < 90.0


def _step_env(f, monkeypatch):
    f.rpc = SimpleNamespace(call=lambda m, p: hex(10 ** 16))
    f.verify_current = lambda cur: None
    f.target = lambda: {"id": "t1", "ts": NOW, "wall": NOW, "kind": "open", "pool": "bsc:" + FXW.address,
                        "active": "bsc:" + FXW.address, "tick_lower": -30700, "tick_upper": -30350, "flat": False}
    f._pos_tokens = lambda meta, rec: {}


def test_first_ever_open_books_the_funding_token_as_the_quote(env, monkeypatch):
    f, s, w = env
    (f.dir / "live_book.json").unlink()
    _step_env(f, monkeypatch)
    out = f.step(armed=True)
    assert out["executed"], out
    # no book yet: the quote is the funding token (USDT, not the pool's WBNB leg); the capital is what the open took
    # from the wallet (C43 review 1), so no phantom USDT is left in the book
    bk = f.book()
    assert bk["quote"] == U and bk["loose"][U] == 0 and bk["budget_usd"] == 90.0
    assert bk["capital_usd"] == pytest.approx(90.0, abs=0.01)


def test_review1_underfunded_first_open_books_the_actual_capital(env, monkeypatch):
    """C43 review 1: the wallet holds only $60 of USDT and no book exists. The open goes ahead (>= 50 % of the budget);
    the book's capital is the $60 the slot put in, not the $90 budget, so equity ~ $60 and P&L ~ -friction (before the
    fix the $30 shortfall stayed in the book as phantom USDT: equity ~ $89.8, P&L hiding a $30 hole)."""
    f, s, w = env
    (f.dir / "live_book.json").unlink()
    w.update({U: 60 * E18, B: 0, X: 0})
    _step_env(f, monkeypatch)
    assert f.step(armed=True)["executed"]
    bk = f.book()
    assert bk["capital_usd"] == pytest.approx(60.0) and bk["loose"].get(U, 0) == 0
    mint = s.plans[-1]
    pos = {X: mint.a0, B: mint.a1}
    ev = recon.evaluate(bk, pos, {}, {t: usd("bsc", t) for t in PX}, None)
    assert 59.5 < ev["equity"] < 60.0 and -0.5 < ev["pnl_usd"] < 0 and -0.5 < ev["net"] < 0


def test_review4_bought_assets_of_a_failed_open_are_the_slots_next_attempt(env, monkeypatch):
    """C43 review 4: the conversion buys WBNB, then the mint fails. Sending pauses (as before) and the balance deltas
    are booked: the WBNB (and the ratio swap's FXIon) belong to the slot. After the human resumes, the next attempt
    opens from them without converting again."""
    f, s, w = env
    _step_env(f, monkeypatch)
    real = s.execute

    def failing(plan):
        s.guard.audit({"event": "broadcast", "kind": plan.kind, "spend_usd": 0.0, "tx_hash": f"0x{len(s.plans)}"})
        if plan.kind == "mint":
            s.plans.append(plan)
            raise RuntimeError("mint reverted")
        return real(plan)
    s.execute = failing
    out = f.step(armed=True)
    assert out["broadcasts"] == 3 and "mint reverted" in out["error"] and s.guard.paused()
    bk = f.book()
    conv = s.plans[0]
    assert conv.pool == REF.address and bk["loose"][U] == SLOT_U - conv.amount
    assert bk["loose"][B] > 0 and bk["loose"][X] > DUST_X and bk["basket"] is not None and "partial" in bk
    held = _value(bk["loose"][X], bk["loose"][B], FXW)
    assert 89.0 < held < 90.0                                          # the slot's capital, now in WBNB + FXIon
    with pytest.raises(SendPaused, match="residual recovery"):
        s.guard.resume("checked by hand")
    # This balance-attribution fixture has synthetic sends and no on-chain allowances;
    # model the operator's settled/cleared recovery before resuming its next open.
    s.guard.audit({"event": "residual_recovered", "chain": "bsc", "wallet": s.wallet})
    s.guard.resume("checked by hand")
    (f.dir / "inflight.json").unlink()
    s.execute, n, left_u = real, len(s.plans), bk["loose"][U]
    assert f.step(armed=True)["executed"]
    again = s.plans[n:]
    tops = [p for p in again if p.pool == REF.address]
    # no second conversion of the slot's capital: at most a top-up from the $0.05 of USDT the first try left loose
    assert len(tops) <= 1 and sum(p.amount for p in tops) <= left_u and again[-1].kind == "mint"
    mint = again[-1]
    assert mint.a1 >= bk["loose"][B] * 0.4 and 89.0 < _value(mint.a0, mint.a1, FXW) < 90.0


class ThinPool:
    """One-range constant-liquidity pool (token0 FXIon, token1 WBNB) whose own swap moves the price, like FXIon/WBNB
    in C57 ($27.65 moved it ~4 ticks). QuoterV2 and the router both fill on this curve."""
    Q = 2 ** 96

    def __init__(self, sp: int, liq: int, fee: int = 2500):
        self.sp, self.liq, self.fee = sp, liq, fee

    def quote(self, zfo: bool, amt: int) -> tuple[int, int]:
        x = amt * (1_000_000 - self.fee) // 1_000_000
        if zfo:                                                        # FXIon in, price down
            after = self.liq * self.sp // (self.liq + x * self.sp // self.Q)
            return self.liq * (self.sp - after) // self.Q, after
        after = self.sp + x * self.Q // self.liq                       # WBNB in, price up
        return self.liq * self.Q * (after - self.sp) // (self.sp * after), after

    def swap(self, zfo: bool, amt: int) -> int:
        out, self.sp = self.quote(zfo, amt)
        return out


def _thin_env(env, monkeypatch, pool, hb=0, hx=0):
    from lpbot import v3math
    from lpbot.exec.txbuild import swap_size_to_target
    f, s, w = env
    monkeypatch.setattr(F, "price", lambda rpc, meta: (pool.sp, v3math.get_tick_at_sqrt_ratio(pool.sp)))
    monkeypatch.setattr(F, "swap_size_to_target", swap_size_to_target)
    monkeypatch.setattr(F, "quoter_out", lambda rpc, cfg, meta, zfo, amt: pool.quote(zfo, amt)[0])
    monkeypatch.setattr(F, "quoter_after", lambda rpc, cfg, meta, zfo, amt: pool.quote(zfo, amt))

    def fill(t_in, t_out, amount):
        w[t_in] -= amount
        out = pool.swap(t_in == X, amount)
        w[t_out] = w.get(t_out, 0) + out
        return out
    w.swap = fill
    w.update({U: 0, B: hb + WALLET_B, X: hx})
    bk = f.book()
    bk["loose"] = {B: hb, X: hx}
    f._write("live_book.json", bk)
    return f, s, w


def _left_usd(pool, lo, hi, mint):
    """USD of the mint's inputs the NPM would not take at the pool price the mint sees (stays loose)."""
    from lpbot import v3math
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    liq = v3math.get_liquidity_for_amounts(pool.sp, sa, sb, mint.a0, mint.a1)
    took = v3math.get_amounts_for_liquidity(pool.sp, sa, sb, liq)
    return ((mint.a0 - took[0]) * PX[X] + (mint.a1 - took[1]) * PX[B]) / E18


def _thin_pool():
    from lpbot import v3math
    tick = int(round(__import__("math").log(PX[X] / PX[B]) / __import__("math").log(1.0001)))   # ~ -28710
    return ThinPool(v3math.get_sqrt_ratio_at_tick(tick), 950 * E18), tick


def test_c58_ratio_swap_is_sized_at_the_price_after_its_own_impact(env, monkeypatch):
    """C57: the spot-sized ratio swap moved the thin pool and $1.45 of FXIon stayed loose. Sized at QuoterV2's price
    after the swap, the legs match the range at the price the mint sees: < $0.10 left instead of > $1."""
    pool, tick = _thin_pool()
    lo, hi = (tick - 200) // 50 * 50, (tick + 150) // 50 * 50
    f, s, w = _thin_env(env, monkeypatch, pool, hb=int(90 / PX[B] * E18))
    f.open_at(FXW, lo, hi)
    swap, mint = s.plans
    assert (swap.kind, swap.t_in, swap.t_out) == ("swap", B, X)
    assert _left_usd(pool, lo, hi, mint) < 0.10
    sized = [r for r in s.guard.records() if r.get("event") == "ratio_sized"]
    assert len(sized) == 1 and sized[0]["spot_miss_usd"] < -1.0 and sized[0]["miss_usd"] <= F.LiveFollower.RATIO_TOL_USD
    # overshot at spot: the swap pushes FXIon up, the range then needs less FXIon than the spot size bought
    assert sized[0]["amount"] < sized[0]["spot_amount"]


def test_c58_a_quoter_failure_falls_back_to_the_spot_size_and_still_swaps(env, monkeypatch):
    """Same pool, QuoterV2's price-after unavailable: today's spot sizing (the swap is never dropped, C54 review);
    the loose remainder is the C57 one (> $1)."""
    pool, tick = _thin_pool()
    lo, hi = (tick - 200) // 50 * 50, (tick + 150) // 50 * 50
    f, s, w = _thin_env(env, monkeypatch, pool, hb=int(90 / PX[B] * E18))

    def down(*a):
        raise RuntimeError("quoter down")
    monkeypatch.setattr(F, "quoter_after", down)
    sp0 = pool.sp
    f.open_at(FXW, lo, hi)
    swap, mint = s.plans
    from lpbot.exec.txbuild import swap_size_to_target
    assert (True if swap.t_in == X else False, swap.amount) == swap_size_to_target(FXW, sp0, lo, hi, 0,
                                                                                   int(90 / PX[B] * E18))
    assert _left_usd(pool, lo, hi, mint) > 1.0
    assert [r["event"] for r in s.guard.records() if r.get("event", "").startswith("ratio")] == ["ratio_impact_fallback"]


def test_c58_overshoot_side_and_near_range_end(env, monkeypatch):
    """FXIon -> WBNB near the lower end (the position is mostly FXIon, the needed WBNB leg is small): sizing at the
    moved price still leaves < $0.10, and a ratio swap that the mint depends on is still sent."""
    from lpbot import v3math
    pool, tick = _thin_pool()
    lo, hi = (tick - 20) // 50 * 50, (tick - 20) // 50 * 50 + 350
    hx = int(90 / PX[X] * E18)
    f, s, w = _thin_env(env, monkeypatch, pool, hx=hx)
    f.open_at(FXW, lo, hi)
    swap, mint = s.plans
    assert (swap.t_in, swap.t_out) == (X, B)
    assert _left_usd(pool, lo, hi, mint) < 0.10
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    liq = v3math.get_liquidity_for_amounts(pool.sp, sa, sb, mint.a0, mint.a1)
    took = v3math.get_amounts_for_liquidity(pool.sp, sa, sb, liq)
    assert (took[0] * PX[X] + took[1] * PX[B]) / E18 > 89.0


def test_c58_a_completed_open_clears_the_partial_note(env, monkeypatch):
    f, s, w = env
    _step_env(f, monkeypatch)
    bk = f.book()
    bk["partial"] = "open failed after 8 broadcast(s) at 1792408823: preflight failed"
    f._write("live_book.json", bk)
    out = f.step(armed=True)
    assert out["executed"], out
    assert "partial" not in f.book()


def _rebal_env(env, monkeypatch, pos_usd, loose_x, wallet_x=None, loose_b=0):
    """The live position token 100002 on FXW worth `pos_usd`, the slot's loose FXIon / WBNB in the book."""
    from lpbot import v3math
    from lpbot.types import Position
    f, s, w = env
    lo, hi = -30700, -30350
    sp = v3math.get_sqrt_ratio_at_tick(-30676)
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    a = v3math.get_amounts_for_liquidity(sp, sa, sb, E18)
    liq = int(E18 * pos_usd / ((a[0] * PX[X] + a[1] * PX[B]) / E18))
    pos = Position("live", "bsc:" + FXW.address, lo, hi, liq, 0, 0, 0, 0, 0, 0, is_virtual=False, token_id=100002)
    monkeypatch.setattr(F, "position", lambda rpc, cfg, meta, tid: pos)
    monkeypatch.setattr(F, "price", lambda rpc, meta: (sp, -30676))
    seen = {}

    def build_rebalance(meta, cfg, wallet, p, dec, sp_, slip, deadline, *, extra0=0, extra1=0, quote_out=None):
        seen.update(extra0=extra0, extra1=extra1, ticks=(dec.tick_lower, dec.tick_upper))
        return SimpleNamespace(kind="rebalance")
    monkeypatch.setattr(F, "build_rebalance", build_rebalance)
    s.execute = lambda plan: [{"kind": "mint", "tx_hash": "0xr", "receipt": {}}]
    w.update({U: WALLET_U, B: WALLET_B + loose_b, X: loose_x if wallet_x is None else wallet_x})
    bk = f.book()
    bk["loose"] = {U: 52_181_561_321_810_926, X: loose_x, B: loose_b}
    f._write("live_book.json", bk)
    return f, seen


def test_c58_rebalance_sweeps_the_slots_loose_legs_into_the_re_mint(env, monkeypatch):
    """C57 left $1.45 FXIon loose next to an $88.02 position; the next rebalance re-mints it (USDT is not a pool leg)."""
    f, seen = _rebal_env(env, monkeypatch, 88.0, 42_806_877_034_175_911)
    f.rebalance(FXW, 100002, -30750, -30400)
    assert seen == {"extra0": 42_806_877_034_175_911, "extra1": 0, "ticks": (-30750, -30400)}


def test_c58_sweep_is_capped_at_the_budget_less_the_position(env, monkeypatch):
    f, seen = _rebal_env(env, monkeypatch, 89.5, 42_806_877_034_175_911, loose_b=E18 // 1000)   # $1.46 + $0.60 loose
    f.rebalance(FXW, 100002, -30750, -30400)
    added = (seen["extra0"] * PX[X] + seen["extra1"] * PX[B]) / E18
    assert 0.49 < added <= 0.5 and seen["extra0"] * 1000 // E18 < 42_806_877 and seen["extra1"] < E18 // 1000
    f, seen = _rebal_env(env, monkeypatch, 90.2, 42_806_877_034_175_911)                     # worth > budget
    f.rebalance(FXW, 100002, -30750, -30400)
    assert (seen["extra0"], seen["extra1"]) == (0, 0)


def test_c58_sweep_takes_only_the_slots_share_of_the_wallet(env, monkeypatch):
    """The wallet's own WBNB dust (not in the book) and a balance below the book (spent elsewhere) cap the sweep."""
    f, seen = _rebal_env(env, monkeypatch, 80.0, 42_806_877_034_175_911, wallet_x=10 ** 16)
    f.rebalance(FXW, 100002, -30750, -30400)
    assert seen["extra0"] == 10 ** 16 and seen["extra1"] == 0          # WALLET_B (not the slot's) never swept


# ----------------------------------------------------------------------------- C58 review (Codex, fix-first)

def test_c58r_p1_no_book_or_a_broken_book_sweeps_nothing(env, monkeypatch):
    """P1: without a live book `_slot_holds` is the whole wallet; the sweep must not take the owner's tokens."""
    f, seen = _rebal_env(env, monkeypatch, 80.0, 42_806_877_034_175_911)
    bk = f.book()
    (f.dir / "live_book.json").unlink()
    f.rebalance(FXW, 100002, -30750, -30400)
    assert (seen["extra0"], seen["extra1"]) == (0, 0)
    f._write("live_book.json", bk)
    assert f._sweep(FXW, F.position(None, None, None, 0), F.price(None, FXW)[0])[0] > 0     # the control: swept
    f._write("live_book.json", {**bk, "broken": "rebalance at 1: boom"})
    f.rebalance(FXW, 100002, -30750, -30400)
    assert (seen["extra0"], seen["extra1"]) == (0, 0)


def test_c58r_p2_a_quote_failure_mid_search_falls_back_to_the_spot_size(env, monkeypatch):
    """P2: six good quotes then RPC timeouts -> the spot size (not a half-searched candidate), audited as a fallback."""
    from lpbot.exec.txbuild import swap_size_to_target
    pool, tick = _thin_pool()
    lo, hi = (tick - 200) // 50 * 50, (tick + 150) // 50 * 50
    hb = int(90 / PX[B] * E18)
    f, s, w = _thin_env(env, monkeypatch, pool, hb=hb)
    n = {"k": 0}

    def flaky(rpc, cfg, meta, zfo, amt):
        n["k"] += 1
        if n["k"] > 6:
            raise TimeoutError("rpc timeout")
        return pool.quote(zfo, amt)
    monkeypatch.setattr(F, "quoter_after", flaky)
    f.RATIO_TOL_USD = 1e-9                                               # keep searching past six quotes
    spot = swap_size_to_target(FXW, pool.sp, lo, hi, 0, hb)
    f.open_at(FXW, lo, hi)
    swap = s.plans[0]
    assert (swap.t_in == X, swap.amount) == spot and n["k"] == 7
    ev = [r for r in s.guard.records() if r.get("event", "").startswith("ratio")]
    assert [r["event"] for r in ev] == ["ratio_impact_fallback"] and ev[0]["amount"] == spot[1] and "at" in ev[0]


def test_c58r_p3_at_most_ratio_iter_impact_quotes_including_the_spot_one(env, monkeypatch):
    pool, tick = _thin_pool()
    lo, hi = (tick - 200) // 50 * 50, (tick + 150) // 50 * 50
    f, s, w = _thin_env(env, monkeypatch, pool, hb=int(90 / PX[B] * E18))
    n = {"k": 0}

    def counted(rpc, cfg, meta, zfo, amt):
        n["k"] += 1
        return pool.quote(zfo, amt)
    monkeypatch.setattr(F, "quoter_after", counted)
    f.RATIO_TOL_USD = -1.0                                               # never good enough: the cap must stop it
    f.open_at(FXW, lo, hi)
    assert n["k"] == F.LiveFollower.RATIO_ITER and s.plans[0].kind == "swap"


def test_c58r_owed_fees_count_against_the_budget_room(env, monkeypatch):
    """$88 principal + $1.50 owed fees leaves $0.50 of room: only $0.50 of the $1.46 loose FXIon is swept."""
    from dataclasses import replace
    f, seen = _rebal_env(env, monkeypatch, 88.0, 42_806_877_034_175_911)
    pos = F.position(None, None, None, 0)
    monkeypatch.setattr(F, "position", lambda rpc, cfg, meta, tid: replace(pos, fees1=int(1.5 / PX[B] * E18)))
    f.rebalance(FXW, 100002, -30750, -30400)
    assert seen["extra1"] == 0 and seen["extra0"] * PX[X] / E18 == pytest.approx(0.5, abs=0.01)


def test_c58r_an_unpriced_leg_is_not_swept_the_priced_one_is(env, monkeypatch):
    f, seen = _rebal_env(env, monkeypatch, 80.0, 42_806_877_034_175_911, loose_b=E18 // 1000)
    f.usd = lambda chain, t: None if t.lower() == X else usd(chain, t)
    f.rebalance(FXW, 100002, -30750, -30400)
    assert seen["extra0"] == 0 and seen["extra1"] == E18 // 1000


def test_c58r_a_swept_rebalance_debits_the_books_loose_legs(env, monkeypatch):
    """Book accounting through step(): the extras the re-mint consumed leave the slot's loose; nothing else moves."""
    f, seen = _rebal_env(env, monkeypatch, 88.0, 42_806_877_034_175_911, loose_b=E18 // 10000)
    s, w = env[1], env[2]

    def execute(plan):                                                   # the re-mint takes the extras from the wallet
        w[X] -= seen["extra0"]
        w[B] -= seen["extra1"]
        return [{"kind": "mint", "tx_hash": "0xr", "receipt": {}}]
    s.execute = execute
    _step_env(f, monkeypatch)
    f.target = lambda: {"id": "t2", "ts": NOW, "wall": NOW, "kind": "remint", "pool": "bsc:" + FXW.address,
                        "active": "bsc:" + FXW.address, "tick_lower": -30750, "tick_upper": -30400, "flat": False}
    f._save({"pool": "bsc:" + FXW.address, "token_id": 100002, "tick_lower": -30700, "tick_upper": -30350,
             "target_id": "t1", "ts": NOW - 3600})
    before = dict(f.book()["loose"])
    out = f.step(armed=True)
    assert out["executed"] and out["action"] == "rebalance", out
    assert (seen["extra0"], seen["extra1"]) == (42_806_877_034_175_911, E18 // 10000)
    bk = f.book()
    assert bk["loose"][X] == 0 and bk["loose"][B] == 0 and bk["loose"][U] == before[U]


# ----------------------------------------------------------------------------- C60: one deadline per plan

def test_c60_the_rebalance_deadline_outlasts_the_10_20_eight_call_plan(env, monkeypatch):
    """10-20 00:00Z: build 00:02:02Z, deadline +120 s; decrease .. approve mined, the mint's preflight at +161 s was
    "Transaction too old". The deadline must cover that plan with room (the old now + 120 fails here)."""
    f, _ = _rebal_env(env, monkeypatch, 88.0, 42_806_877_034_175_911)
    got = {}

    def build_rebalance(meta, cfg, wallet, p, dec, sp_, slip, deadline, **kw):
        got["deadline"] = deadline
        return SimpleNamespace(kind="rebalance")
    monkeypatch.setattr(F, "build_rebalance", build_rebalance)
    f.rebalance(FXW, 100002, -30750, -30400)
    assert got["deadline"] - NOW >= 2 * 161
    assert got["deadline"] - NOW == f.PLAN_SETUP_S + f.PLAN_CALL_S * 8 == 380


def test_c60_every_plan_deadline_covers_its_builders_most_calls():
    """PLAN_CALLS is the builders' worst case: re-mint with a ratio swap and both approvals; exit with its swap."""
    from lpbot import v3math
    from lpbot.exec.txbuild import build_exit, build_open, build_rebalance
    from lpbot.types import Action, Position, RangeDecision
    cfg = {"bsc": {**CFG["bsc"], "dex": "pcs_v3"}}
    sp = v3math.get_sqrt_ratio_at_tick(-30676)
    pos = Position("live", "bsc:" + FXW.address, -30700, -30350, 10 ** 21, 0, 0, 0, 0, 3, 5, is_virtual=False,
                   token_id=100002)
    rem = build_rebalance(FXW, cfg, W, pos, RangeDecision(Action.REMINT, -30900, -30650, None, None, "t"), sp, 50,
                          NOW, extra0=E18)
    ext = build_exit(FXU, cfg, W, Position("live", "bsc:" + FXU.address, -35400, -35150, 10 ** 21, 0, 0, 0, 0, 3, 5,
                                           is_virtual=False, token_id=1), v3math.get_sqrt_ratio_at_tick(-35300), 50, NOW)
    opn = build_open(FXW, cfg, W, RangeDecision(Action.OPEN, -30750, -30400, None, None, "t"), E18, E18 // 10, 50,
                     NOW, current_sqrt_price=sp)
    for plan, kind in ((rem, "rebalance"), (ext, "exit"), (opn, "open")):
        assert len(plan.calls) == LiveFollower.PLAN_CALLS[kind], (kind, plan.expected["kinds"])
    assert rem.expected["kinds"] == ["decrease", "collect", "burn", "approve", "swap", "approve", "approve", "mint"]
    f = LiveFollower("p", "s", None, {}, None, {}, 90.0, clock=lambda: NOW)
    assert [f._deadline(k) - NOW for k in ("open", "exit", "rebalance")] == [180, 260, 380]
