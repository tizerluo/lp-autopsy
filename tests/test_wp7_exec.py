"""WP7 tests: calldata, allowlist, tx construction (offline) + read-only eth_call preflight (online)."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from fractions import Fraction
from math import isqrt

from lpbot import config, fixtures_io, v3math
from lpbot.chain import abi
from lpbot.exec import (UnavailableSigner, build_exit, build_open, build_rebalance, check_plan, encode,
                        funded_overrides, preflight, whitelist_tokens)
from lpbot.types import Action, Call, Position, RangeDecision, TxPlan

CHAINS = config.load("chains")
TARGETS = config.load("targets")
T1 = "bsc:0x8768c8969e177575e37435b8295afa2dfb231c86"
T3 = "robinhood:0xc3c9f0171490ef0f4536fe493f3b0ebb5ee0cb5e"
WALLET = "0x" + "ab" * 20
OTHER = "0x" + "cd" * 20
DEADLINE = 2_000_000_000


@pytest.fixture(scope="module")
def metas():
    run = next(p for p in fixtures_io.live_runs() if p.name.startswith("smoke_"))
    return fixtures_io.metas(run)


def _decision(meta, lo, hi, action=Action.REMINT):
    return RangeDecision(action, lo, hi, 0.05, 0.1, "test")


def _position(meta, lo, hi, liq=10**21, token_id=777, fees=(5, 7)):
    return Position("main", meta.address, lo, hi, liq, 1, 1, 0, 0, fees0=fees[0], fees1=fees[1],
                    is_virtual=False, token_id=token_id)


def _tokens(metas):
    return whitelist_tokens(metas.values())


# ----------------------------------------------------------------------------- encode
def test_selectors_match_known_values():
    known = {"approve": "0x095ea7b3", "mint": "0x88316456", "decrease": "0x0c49ccbe", "collect": "0xfc6f7865",
             "burn": "0x42966c68", "swap": "0x04e45aaf", "multicall": "0xac9650d8", "router_multicall": "0x5ae401dc"}
    for k, v in known.items():
        assert encode.SEL[k] == v
    assert abi.selector("positions(uint256)") == encode.SEL["positions"]


def test_encode_decode_roundtrips():
    d = encode.decode_calldata(encode.enc_mint(WALLET, OTHER, 2500, -100, 150, 1, 2, 3, 4, WALLET, 99))
    assert d.kind == "mint" and d.args == dict(token0=WALLET, token1=OTHER, fee=2500, tick_lower=-100, tick_upper=150,
                                               amount0_desired=1, amount1_desired=2, amount0_min=3, amount1_min=4,
                                               recipient=WALLET, deadline=99)
    d = encode.decode_calldata(encode.enc_decrease(5, 6, 7, 8, 9))
    assert d.kind == "decrease" and d.args == dict(token_id=5, liquidity=6, amount0_min=7, amount1_min=8, deadline=9)
    d = encode.decode_calldata(encode.enc_collect(5, WALLET))
    assert d.args == dict(token_id=5, recipient=WALLET, amount0_max=encode.UINT128_MAX, amount1_max=encode.UINT128_MAX)
    assert encode.decode_calldata(encode.enc_burn(5)).args == {"token_id": 5}
    d = encode.decode_calldata(encode.enc_exact_input_single(WALLET, OTHER, 500, WALLET, 10, 9))
    assert d.kind == "swap" and d.args["amount_in"] == 10 and d.args["sqrt_price_limit"] == 0
    assert encode.decode_calldata(encode.enc_approve(OTHER, 42)).args == {"spender": OTHER, "amount": 42}
    inner = [encode.enc_burn(1), encode.enc_burn(2)]
    assert encode.decode_calldata(encode.enc_npm_multicall(inner)).args["data"] == inner
    d = encode.decode_calldata(encode.enc_router_multicall(7, inner))
    assert d.kind == "router_multicall" and d.args["deadline"] == 7 and d.args["data"] == inner
    with pytest.raises(ValueError):
        encode.decode_calldata("0xdeadbeef")


def test_return_decoders():
    from eth_abi import encode as enc
    assert encode.dec_mint_return("0x" + enc(["uint256"] * 4, [1, 2, 3, 4]).hex()) == (1, 2, 3, 4)
    assert encode.dec_pair_return("0x" + enc(["uint256"] * 2, [8, 9]).hex()) == (8, 9)
    assert encode.dec_swap_return("0x" + enc(["uint256"], [5]).hex()) == 5


# ----------------------------------------------------------------------------- allowlist
def _plan(calls, chain="bsc", **exp):
    return TxPlan(chain, tuple(calls), "t", {"wallet": WALLET, **exp})


def test_allowlist_accepts_built_plans(metas):
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(100)
    pos = _position(m, -500, 500)
    plan = build_rebalance(m, CHAINS, WALLET, pos, _decision(m, 300, 1000), sp, 50, DEADLINE)
    assert check_plan(plan, CHAINS, TARGETS, _tokens(metas)) == []
    assert check_plan(build_exit(m, CHAINS, WALLET, pos, sp, 50, DEADLINE), CHAINS, TARGETS, _tokens(metas)) == []
    assert check_plan(build_open(m, CHAINS, WALLET, _decision(m, 0, 100, Action.OPEN), 10**18, 10**18, 50, DEADLINE),
                      CHAINS, TARGETS, _tokens(metas)) == []


def test_allowlist_rejects(metas):
    m = metas[T1]
    toks = _tokens(metas)
    npm, router = CHAINS["bsc"]["npm"], CHAINS["bsc"]["router"]
    t0 = m.token0.address
    bad_to = _plan([Call(OTHER, encode.enc_burn(1))])
    assert any("not in allowlist" in r for r in check_plan(bad_to, CHAINS, TARGETS, toks))
    inf = _plan([Call(t0, encode.enc_approve(npm, 2**256 - 1))])
    assert any("unlimited" in r for r in check_plan(inf, CHAINS, TARGETS, toks))
    bad_spender = _plan([Call(t0, encode.enc_approve(OTHER, 10))])
    assert any("spender" in r for r in check_plan(bad_spender, CHAINS, TARGETS, toks))
    foreign_collect = _plan([Call(npm, encode.enc_collect(1, OTHER))])
    assert any("collect recipient" in r for r in check_plan(foreign_collect, CHAINS, TARGETS, toks))
    # the cold wallet is allowed only when named explicitly
    assert check_plan(foreign_collect, CHAINS, TARGETS, toks, extra_recipients=[OTHER]) == []
    foreign_mint = _plan([Call(npm, encode.enc_mint(t0, m.token1.address, 2500, 0, 50, 1, 1, 0, 0, OTHER, 1))])
    assert any("mint recipient" in r for r in check_plan(foreign_mint, CHAINS, TARGETS, toks))
    foreign_swap = _plan([Call(router, encode.enc_exact_input_single(t0, m.token1.address, 2500, OTHER, 1, 0))])
    assert any("swap recipient" in r for r in check_plan(foreign_swap, CHAINS, TARGETS, toks))
    bad_tok = _plan([Call(router, encode.enc_exact_input_single(t0, OTHER, 2500, WALLET, 1, 0))])
    assert any("not whitelisted" in r for r in check_plan(bad_tok, CHAINS, TARGETS, toks))
    transfer_on_token = _plan([Call(t0, "0xa9059cbb" + "00" * 64)])
    assert check_plan(transfer_on_token, CHAINS, TARGETS, toks)       # unknown selector rejected
    nested = _plan([Call(npm, encode.enc_npm_multicall([encode.enc_collect(1, OTHER)]))])
    assert any("collect recipient" in r for r in check_plan(nested, CHAINS, TARGETS, toks))
    with_value = _plan([Call(npm, encode.enc_burn(1), value=1)])
    assert any("value" in r for r in check_plan(with_value, CHAINS, TARGETS, toks))
    no_wallet = TxPlan("bsc", (Call(npm, encode.enc_burn(1)),), "t", {})
    assert any("no wallet" in r for r in check_plan(no_wallet, CHAINS, TARGETS, toks))
    unknown_pool = _plan([Call(npm, encode.enc_burn(1))], pool="bsc:0x" + "11" * 20)
    assert any("pool" in r for r in check_plan(unknown_pool, CHAINS, TARGETS, toks))
    # tampered approvals vs expected
    plan = build_open(m, CHAINS, WALLET, _decision(m, 0, 100, Action.OPEN), 10**18, 10**18, 50, DEADLINE)
    tampered = TxPlan(plan.chain, plan.calls, plan.description,
                      {**plan.expected, "approvals": [{**plan.expected["approvals"][0], "amount": 1}]})
    assert any("approvals" in r for r in check_plan(tampered, CHAINS, TARGETS, toks))


# ----------------------------------------------------------------------------- txbuild
def test_rebalance_sequence_and_amounts(metas):
    m = metas[T1]
    tick = 100
    sp = v3math.get_sqrt_ratio_at_tick(tick)
    pos = _position(m, -500, 500)
    dec = _decision(m, 300, 1000)            # new range entirely above the price -> only token0 needed -> sell all token1
    plan = build_rebalance(m, CHAINS, WALLET, pos, dec, sp, 50, DEADLINE)
    npm, router = CHAINS["bsc"]["npm"], CHAINS["bsc"]["router"]
    kinds = plan.expected["kinds"]
    assert kinds == ["decrease", "collect", "burn", "approve", "swap", "approve", "mint"]
    assert [c.to for c in plan.calls] == [npm, npm, npm, m.token1.address, router, m.token0.address, npm]
    dcd = [encode.decode_calldata(c.data) for c in plan.calls]
    assert dcd[0].args["liquidity"] == pos.liquidity and dcd[0].args["token_id"] == 777
    assert dcd[1].args["recipient"] == WALLET and dcd[1].args["amount0_max"] == encode.UINT128_MAX
    # decrease mins = principal at the price less 50 bp
    sa, sb = v3math.get_sqrt_ratio_at_tick(-500), v3math.get_sqrt_ratio_at_tick(500)
    p0, p1 = v3math.get_amounts_for_liquidity(sp, sa, sb, pos.liquidity)
    assert dcd[0].args["amount0_min"] == p0 * 9950 // 10000 and dcd[0].args["amount1_min"] == p1 * 9950 // 10000
    assert 0 < dcd[0].args["amount0_min"] < p0
    # swap: sells (min principal1 + fees1) of token1 for token0, recipient wallet, floor = quote less 50bp
    sw = dcd[4].args
    assert sw["token_in"] == m.token1.address and sw["token_out"] == m.token0.address and sw["recipient"] == WALLET
    assert sw["amount_in"] == p1 * 9950 // 10000 + 7
    quote = int(sw["amount_in"] * (1 << 192) // (sp * sp) * (1 - 2500 / 1e6))
    assert abs(plan.expected["swap"]["quote_out"] - quote) <= quote // 10**6 + 2
    assert sw["amount_out_min"] == plan.expected["swap"]["quote_out"] * 9950 // 10000
    # approvals exact and consistent
    assert dcd[3].args == {"spender": router, "amount": sw["amount_in"]}
    mint = dcd[6].args
    assert dcd[5].args == {"spender": npm, "amount": mint["amount0_desired"]}
    assert mint["amount1_desired"] == 0 and mint["recipient"] == WALLET
    assert (mint["tick_lower"], mint["tick_upper"]) == (300, 1000)
    assert mint["amount0_desired"] <= p0 * 9950 // 10000 + 5 + sw["amount_out_min"]
    ex = plan.expected["mint"]
    # C52: minimums are the least the mint takes over the price band +-50 bp (one-sided range: the liquidity a fixed
    # amount0 buys barely depends on the price, so the band minimum sits just under the expected liquidity)
    assert 0 < ex["liquidity_expected"] * 9950 // 10000 <= ex["liquidity_min"] < ex["liquidity_expected"]
    assert mint["amount0_min"] == ex["amount0_min"] > 0
    assert all(a["amount"] < 2**128 for a in plan.expected["approvals"])


# ----------------------------------------------------------------------------- C52: mint minimums as a price tolerance
FX_D0, FX_D1 = 1_642_964_080_295_354_677, 46_694_081_176_801_548        # the 10-19 11:19Z live mint (FXIon / WBNB)
FX_SP_BUILD, FX_SP_PREFLIGHT = 17_183_969_036_504_295_307_161_524_104, 17_185_282_483_619_559_801_092_153_466


def _pool_takes(sp, lo, hi, d0, d1):
    """What the NPM takes for desired (d0, d1) at sqrt price sp (same liquidity math)."""
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    liq = v3math.get_liquidity_for_amounts(sp, sa, sb, d0, d1)
    return (*v3math.get_amounts_for_liquidity(sp, sa, sb, liq), liq)


def test_the_1019_live_mint_passes_at_the_preflight_price_and_still_guards_the_price():
    """Built at FX_SP_BUILD, simulated 50 s later at a sqrt price +0.0076 % higher (tick -30569 -> -30568). The NPM
    then takes 98.47 % of token0; flat per-amount minimums (99.5 %) revert ('Price slippage check'), while band
    minimums accept it and still refuse a price move beyond the 50 bp tolerance."""
    from lpbot.exec.txbuild import _band_mins
    lo, hi = -30700, -30350
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    m0, m1, lmin, _ = _band_mins(FX_SP_BUILD, sa, sb, FX_D0, FX_D1, 50)
    a0, a1, liq = _pool_takes(FX_SP_PREFLIGHT, lo, hi, FX_D0, FX_D1)
    assert a0 / FX_D0 < 0.995                                            # the old rule's failure
    assert a0 >= m0 and a1 >= m1 and liq >= lmin                         # passes now
    for f in (0.9976, 1.0024):                                           # just inside the sqrt band ends (price -+ 0.5 %)
        b0, b1, bl = _pool_takes(FX_SP_BUILD * int(f * 10 ** 6) // 10 ** 6, lo, hi, FX_D0, FX_D1)
        assert b0 >= m0 and b1 >= m1 and bl >= lmin
    for f in (0.9955, 1.0045):                                           # price -+ ~0.9 %: outside the tolerance
        b0, b1, bl = _pool_takes(FX_SP_BUILD * int(f * 10 ** 6) // 10 ** 6, lo, hi, FX_D0, FX_D1)
        assert b0 < m0 or b1 < m1
    # what the band costs in a 350-tick range: each leg's minimum falls to ~50-56 % of desired; the loss is still
    # bounded by the 0.5 % price tolerance (what the mint does not take stays in the wallet)
    assert 0.45 < m0 / FX_D0 < 0.6 and 0.45 < m1 / FX_D1 < 0.6


def test_build_open_carries_the_band_minimums_into_the_mint_call(metas):
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(100)
    plan = build_open(m, CHAINS, WALLET, _decision(m, -200, 400), 10 ** 18, 10 ** 18, 50, DEADLINE, current_sqrt_price=sp)
    ex = plan.expected["mint"]
    from lpbot.exec.txbuild import _band_mins
    want = _band_mins(sp, v3math.get_sqrt_ratio_at_tick(-200), v3math.get_sqrt_ratio_at_tick(400), 10 ** 18, 10 ** 18, 50)
    assert (ex["amount0_min"], ex["amount1_min"], ex["liquidity_min"]) == want[:3]
    assert (ex["sqrt_price_min"], ex["sqrt_price_build"], ex["sqrt_price_max"]) == (want[3][0], sp, want[3][1])
    assert ex["amount0_min"] < ex["amount0_expected"] and ex["amount1_min"] < ex["amount1_expected"]


def _npm_takes(sp, lo, hi, d0, d1):
    """What the NPM + pool take for desired (d0, d1) at slot0 sqrt price sp: liquidity from the amounts (NPM, rounded
    down), amounts owed from that liquidity (pool, rounded UP; in / below / above range by the slot0 tick)."""
    from lpbot.v3math.sqrtprice import get_amount0_delta, get_amount1_delta
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    liq = v3math.get_liquidity_for_amounts(sp, sa, sb, d0, d1)
    t = v3math.get_tick_at_sqrt_ratio(sp)
    if t < lo:
        return get_amount0_delta(sa, sb, liq, True), 0, liq
    if t < hi:
        return get_amount0_delta(sp, sb, liq, True), get_amount1_delta(sa, sp, liq, True), liq
    return 0, get_amount1_delta(sa, sb, liq, True), liq


def _passes(sp, lo, hi, d0, d1, mins):
    a0, a1, liq = _npm_takes(sp, lo, hi, d0, d1)
    return a0 >= mins[0] and a1 >= mins[1] and liq >= mins[2]


def test_review_p3_band_ends_round_outward_so_a_legal_endpoint_is_not_rejected():
    """C52 review P3: the band ends came from an 18-digit decimal sqrt truncated inward, so a price exactly at the
    band's top could be cut off: with the top at the range's upper end sb, amount0_min was 10 wei instead of 0 and a
    legal mint at sb reverted. Now the ends are exact integer square roots of the Q96 squares, rounded outward."""
    from lpbot.exec.txbuild import _band, _band_mins
    lo_t, hi_t = -30700, -30350
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo_t), v3math.get_sqrt_ratio_at_tick(hi_t)
    # outward rounding holds exactly for any price
    for sp in (FX_SP_BUILD, sa + 12345, sb - 1, 2 ** 96, 3 * 2 ** 96 + 7):
        b0, b1 = _band(sp, 50)
        assert b0 * b0 * 10_000 <= sp * sp * 9_950 and b1 * b1 * 10_000 >= sp * sp * 10_050
        assert (b0 + 1) ** 2 * 10_000 > sp * sp * 9_950 and (b1 - 1) ** 2 * 10_000 < sp * sp * 10_050   # tight
    # top endpoint: the least price whose band reaches sb exactly
    n = -(-sb * sb * 10_000 // 10_050)
    sp = isqrt(n) + (isqrt(n) ** 2 < n)
    assert sp * sp * 10_050 >= sb * sb * 10_000
    old_top = sp * isqrt(int(Fraction(10_050, 10_000) * 10 ** 36)) // 10 ** 18          # the inward-rounded C52 end
    assert old_top < sb
    m0, m1, lmin, band = _band_mins(sp, sa, sb, FX_D0, FX_D1, 50)
    assert band[1] >= sb and m0 == 0 and m1 > 0
    assert _passes(sb, lo_t, hi_t, FX_D0, FX_D1, (m0, m1, lmin))                       # the legal endpoint mints
    # bottom endpoint: the greatest price whose band reaches sa exactly
    sp = isqrt(sa * sa * 10_000 // 9_950)
    assert sp * sp * 9_950 <= sa * sa * 10_000
    m0, m1, lmin, band = _band_mins(sp, sa, sb, FX_D0, FX_D1, 50)
    assert band[0] <= sa and m1 == 0 and m0 > 0
    assert _passes(sa, lo_t, hi_t, FX_D0, FX_D1, (m0, m1, lmin))
    # and every price in the band passes, every price clearly beyond it on a bounded side does not
    sp = FX_SP_BUILD
    m0, m1, lmin, (b0, b1) = _band_mins(sp, sa, sb, FX_D0, FX_D1, 50)
    for k in range(0, 101):
        assert _passes(b0 + (b1 - b0) * k // 100, lo_t, hi_t, FX_D0, FX_D1, (m0, m1, lmin))
    assert not _passes(b1 * 1_001 // 1_000, lo_t, hi_t, FX_D0, FX_D1, (m0, m1, lmin))
    assert not _passes(b0 * 999 // 1_000, lo_t, hi_t, FX_D0, FX_D1, (m0, m1, lmin))


def test_review_p2_a_band_covering_both_range_ends_is_narrowed_and_bounds_the_price():
    """C52 review P2: range [-10, 10], equal legs at tick 0, 50 bp. The +-50 bp band covers both range ends, so both
    minimums were 0 and a 171.8 % move passed every check. Now the band is narrowed to half way to each range end:
    both minimums are positive, the move reverts, prices inside the narrowed band still mint."""
    from lpbot.exec.txbuild import _band, _band_mins
    lo_t, hi_t = -10, 10
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo_t), v3math.get_sqrt_ratio_at_tick(hi_t)
    sp, d = v3math.get_sqrt_ratio_at_tick(0), 10 ** 18
    r0, r1 = _band(sp, 50)
    assert r0 < sa and r1 > sb                                            # the requested band covers the whole range
    m0, m1, lmin, (b0, b1) = _band_mins(sp, sa, sb, d, d, 50)
    assert m0 > 0 and m1 > 0 and sa < b0 < sp < b1 < sb and r0 <= b0 and b1 <= r1
    move = isqrt(sp * sp * 27_183 // 10_000)                              # price x 2.7183 (+171.8 %)
    assert not _passes(move, lo_t, hi_t, d, d, (m0, m1, lmin))
    assert not _passes(isqrt(sp * sp * 10_000 // 27_183), lo_t, hi_t, d, d, (m0, m1, lmin))
    for k in range(0, 101):
        assert _passes(b0 + (b1 - b0) * k // 100, lo_t, hi_t, d, d, (m0, m1, lmin))
    for t in (-8, 8):                                                     # beyond the narrowed band, inside the range
        assert not _passes(v3math.get_sqrt_ratio_at_tick(t), lo_t, hi_t, d, d, (m0, m1, lmin))


def test_review_p2_degenerate_minimums_that_cannot_be_narrowed_are_refused(metas):
    from lpbot.exec.txbuild import _band_mins
    sa, sb = v3math.get_sqrt_ratio_at_tick(-10), v3math.get_sqrt_ratio_at_tick(10)
    with pytest.raises(ValueError, match="degenerate"):
        _band_mins(v3math.get_sqrt_ratio_at_tick(0), sa, sb, 3, 3, 50)
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(100)
    with pytest.raises(ValueError, match="degenerate"):
        build_open(m, CHAINS, WALLET, _decision(m, -200, 400), 2, 2, 50, DEADLINE, current_sqrt_price=sp)


class _PriceRpc:
    """eth_call fake: slot0 of the pool returns `sp`; the mint simulates as taking its desired amounts."""

    def __init__(self, sp, mint_ret):
        self.sp, self.mint_ret, self.calls = sp, mint_ret, []

    def head(self):
        return 1

    def eth_call(self, to, data, block="latest", **kw):
        from eth_abi import encode as e
        self.calls.append((to, data[:10]))
        if data == abi.enc_call("slot0"):
            t = v3math.get_tick_at_sqrt_ratio(self.sp)
            return "0x" + e(["uint160", "int24", "uint16", "uint16", "uint16", "uint32", "bool"],
                            [self.sp, t, 0, 1, 1, 0, True]).hex()
        return self.mint_ret


def test_review_p2_preflight_guards_the_mint_price_explicitly(metas):
    """Explicit price guard: the mint plan carries its tolerance band; preflight reads slot0 and refuses the mint when
    the price left the band, even where the amount minimums would not catch it (a band end outside the range)."""
    from eth_abi import encode as e
    from lpbot.exec.preflight import preflight
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(380)                     # 20 ticks under the top of [-200, 400): band top above it
    plan = build_open(m, CHAINS, WALLET, _decision(m, -200, 400), 10 ** 18, 10 ** 18, 50, DEADLINE,
                      current_sqrt_price=sp)
    ex = plan.expected["mint"]
    assert ex["sqrt_price_max"] > v3math.get_sqrt_ratio_at_tick(400) and ex["amount0_min"] == 0
    mint_call = next(c for c in plan.calls if encode.kind_of(c.data) == "mint")
    sub = TxPlan(plan.chain, (mint_call,), plan.description, plan.expected)
    ret = "0x" + e(["uint256", "uint128", "uint256", "uint256"],
                   [1, ex["liquidity_expected"], 0, ex["amount1_desired"]]).hex()
    ok = preflight(_PriceRpc(sp, ret), sub, WALLET)
    assert ok.ok, ok.reasons
    # +171.8 %: above the range, the mint would take token1 only and pass its minimums; the guard refuses it
    far = isqrt(sp * sp * 27_183 // 10_000)
    bad = preflight(_PriceRpc(far, ret), sub, WALLET)
    assert not bad.ok and any("mint price guard" in r for r in bad.reasons)
    # just outside the band on the other side
    below = ex["sqrt_price_min"] - 1
    bad2 = preflight(_PriceRpc(below, ret), sub, WALLET)
    assert not bad2.ok and any("outside the tolerance band" in r for r in bad2.reasons)
    # an approval step of the same plan is not price-gated (only the mint is)
    appr = TxPlan(plan.chain, (plan.calls[0],), plan.description, plan.expected)
    assert not any("price guard" in r for r in preflight(_PriceRpc(far, "0x" + "00" * 32), appr, WALLET).reasons)


def test_rebalance_in_range_split(metas):
    """Range straddling the price: after the swap the holdings must match the range's token ratio."""
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(100)
    pos = _position(m, -500, 500, fees=(0, 0))
    plan = build_rebalance(m, CHAINS, WALLET, pos, _decision(m, -200, 400), sp, 50, DEADLINE)
    mint = plan.expected["mint"]
    sa, sb = v3math.get_sqrt_ratio_at_tick(-200), v3math.get_sqrt_ratio_at_tick(400)
    # liquidity from the two desired amounts: neither side is badly wasted (<2% of the binding side)
    liq = v3math.get_liquidity_for_amounts(sp, sa, sb, mint["amount0_desired"], mint["amount1_desired"])
    u0, u1 = v3math.get_amounts_for_liquidity(sp, sa, sb, liq)
    assert u0 >= mint["amount0_desired"] * 0.98 and u1 >= mint["amount1_desired"] * 0.98
    assert plan.expected["kinds"].count("mint") == 1


def test_rebalance_no_swap_when_balanced(metas):
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(100)
    pos = _position(m, -500, 500, fees=(0, 0))
    plan = build_rebalance(m, CHAINS, WALLET, pos, _decision(m, -500, 500), sp, 50, DEADLINE)
    assert "swap" not in plan.expected["kinds"] or plan.expected["swap"]["amount_in"] < pos.liquidity // 100
    assert plan.expected["kinds"][-1] == "mint"


def test_exit_swaps_risky_leg(metas):
    m = metas[T1]                              # USDT / FXIon -> risky = FXIon (token1) -> sell for USDT
    sp = v3math.get_sqrt_ratio_at_tick(100)
    pos = _position(m, -500, 500)
    plan = build_exit(m, CHAINS, WALLET, pos, sp, 50, DEADLINE)
    assert plan.expected["kinds"] == ["decrease", "collect", "burn", "approve", "swap"]
    sw = plan.expected["swap"]
    assert sw["token_in"] == m.token1.address and sw["token_out"] == m.token0.address and not sw["zero_for_one"]
    assert plan.expected["approvals"] == [{"token": m.token1.address, "spender": CHAINS["bsc"]["router"],
                                           "amount": sw["amount_in"]}]
    nosw = build_exit(m, CHAINS, WALLET, pos, sp, 50, DEADLINE, swap_to_target=False)
    assert nosw.expected["kinds"] == ["decrease", "collect", "burn"]
    # SPCX/WETH on robinhood: target is the wrapped native, risky is SPCX
    m3 = metas[T3]
    p3 = build_exit(m3, CHAINS, WALLET, _position(m3, -500, 500), v3math.get_sqrt_ratio_at_tick(0), 50, DEADLINE)
    assert p3.expected["swap"]["token_out"] == CHAINS["robinhood"]["wrapped_native"]
    assert check_plan(p3, CHAINS, TARGETS, _tokens(metas)) == []


def test_build_validation(metas):
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(0)
    with pytest.raises(ValueError):
        build_rebalance(m, CHAINS, WALLET, _position(m, -500, 500), _decision(m, 10, 100), sp, 50, DEADLINE)  # unaligned
    with pytest.raises(ValueError):
        build_rebalance(m, CHAINS, WALLET, _position(m, -500, 500), _decision(m, 100, 100), sp, 50, DEADLINE)
    with pytest.raises(ValueError):
        build_rebalance(m, CHAINS, WALLET, _position(m, -500, 500), _decision(m, 0, 100, Action.HOLD), sp, 50, DEADLINE)
    with pytest.raises(ValueError):
        build_exit(m, CHAINS, WALLET, Position("main", m.address, 0, 50, 1, 1, 1, 0, 0), sp, 50, DEADLINE)  # virtual
    with pytest.raises(ValueError):
        build_open(m, CHAINS, WALLET, _decision(m, 0, 100, Action.OPEN), 1, 1, 10_000, DEADLINE)


def test_local_quote_and_swap_sizing(metas):
    m = metas[T1]
    sp = v3math.get_sqrt_ratio_at_tick(0)                      # price 1
    from lpbot.exec import local_quote, swap_size_to_target
    assert local_quote(m, sp, True, 10**18) == 10**18 * (1_000_000 - 2500) // 1_000_000
    # all-token0 range above price: sell everything of token1
    z, amt = swap_size_to_target(m, sp, 100, 500, 0, 10**18)
    assert (z, amt) == (False, 10**18)
    # symmetric range at price 1 with holdings already 50/50 in value -> tiny swap
    z, amt = swap_size_to_target(m, sp, -500, 500, 10**18, 10**18)
    assert amt <= 10**15


# ----------------------------------------------------------------------------- no send / sign path
def test_signer_raises():
    with pytest.raises(NotImplementedError, match="OQ-9 pending"):
        UnavailableSigner().sign(TxPlan("bsc", (), "x"))


FORBIDDEN = ["sendRawTransaction", "sendTransaction", "private_key", "privateKey", "sign_transaction", "eth_account"]


# Custody amendment A3 (owner clarification 2026-10-16): the agent signs and sends dust-stage transactions. Signing /
# sending code is confined to these exec/ modules; everything else (in particular the paper path) stays free of it.
SEND_MODULES = {"txsign.py", "keystore.py", "sender.py"}
GUARDED_MODULES = {"roundtrip.py", "wallet_cli.py", "pricing.py"}     # no signing code, but drive the send path
PAPER_PKGS = ("paper", "ops", "rotation", "feeds", "risk", "strategy", "accounting", "v3math")


def test_send_or_sign_strings_only_in_the_send_modules():
    src = Path(__file__).resolve().parents[1] / "src"
    hits = []
    for f in src.rglob("*"):
        if f.suffix in (".pyc", ".so") or not f.is_file():
            continue
        if f.parent.name == "exec" and f.name in SEND_MODULES:
            continue
        for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
            if any(s in line for s in FORBIDDEN):
                if f.name == "signer.py" and "NotImplementedError" in line:
                    continue
                hits.append(f"{f.relative_to(src)}:{n}: {line.strip()}")
    assert not hits, hits


def test_paper_path_never_imports_the_send_modules():
    src = Path(__file__).resolve().parents[1] / "src" / "lpbot"
    bad = []
    for pkg in PAPER_PKGS:
        for f in (src / pkg).rglob("*.py"):
            t = f.read_text()
            for m in SEND_MODULES | GUARDED_MODULES:
                if re.search(rf"(exec\.|exec import .*){m[:-3]}\b", t):
                    bad.append(f"{f.relative_to(src)} imports exec.{m[:-3]}")
    assert not bad, bad
    assert "txsign" not in (src / "exec" / "__init__.py").read_text()      # importing exec/ does not load them


def test_exec_only_uses_readonly_rpc_methods():
    """exec/ outside the send modules only calls rpc.eth_call / rpc.head; inside them, generic rpc.call is allowed but
    the only state-changing JSON-RPC method anywhere is eth_sendRawTransaction, and only in sender.py (A3)."""
    d = Path(__file__).resolve().parents[1] / "src" / "lpbot" / "exec"
    methods = set()
    for f in d.glob("*.py"):
        if f.name in SEND_MODULES | GUARDED_MODULES:
            continue
        methods |= set(re.findall(r"rpc\.(\w+)\(", f.read_text()))
    assert methods <= {"eth_call", "head"}, methods
    writers = {f.name for f in d.glob("*.py") if re.search(r"eth_send(Raw)?Transaction", f.read_text())}
    assert writers == {"sender.py"}, writers


# ----------------------------------------------------------------------------- online (read-only)
def _pool_price(rpc, pool):
    sp, tick, _ = abi.dec_slot0(rpc.eth_call(pool, abi.enc_call("slot0")))
    return sp, tick


def _fresh_wallet():
    return "0x" + os.urandom(20).hex()


@pytest.mark.online
def test_online_t1_swap_and_mint(metas):
    from lpbot.chain.rpc import Rpc
    rpc = Rpc("bsc", use_hyperrpc=False)
    m = metas[T1]
    cfg = CHAINS["bsc"]
    wallet = _fresh_wallet()
    sp, tick = _pool_price(rpc, m.address)

    # (a) swap 1 USDT -> FXIon through the SmartRouter, quote from the local spot price
    amt = 10**18
    out_min = 0
    ov = funded_overrides(rpc, {m.token0.address: amt}, wallet, [cfg["router"]])
    swap_plan = TxPlan("bsc", (Call(cfg["router"], encode.enc_exact_input_single(
        m.token0.address, m.token1.address, m.fee, wallet, amt, out_min)),), "swap",
        {"wallet": wallet, "swap": {"amount_out_min": 0, "quote_out": None}})
    r = preflight(rpc, swap_plan, wallet, ov)
    print("T1 swap preflight:", r.ok, r.outputs["swap"], r.reasons)
    assert r.ok, r.reasons
    out = r.outputs["swap"]["amount_out"]
    assert out > 0

    # (b) mint a tiny in-range position
    sp_spacing = m.tick_spacing
    lo = (tick // sp_spacing) * sp_spacing
    hi = lo + 2 * sp_spacing
    sa, sb = v3math.get_sqrt_ratio_at_tick(lo), v3math.get_sqrt_ratio_at_tick(hi)
    liq = 10**20
    u0, u1 = v3math.get_amounts_for_liquidity(sp, sa, sb, liq)
    d0, d1 = u0 + 1, u1 + 1
    plan = build_open(m, CHAINS, wallet, _decision(m, lo, hi, Action.OPEN), d0, d1, 100, int(1e10),
                      current_sqrt_price=sp)
    assert check_plan(plan, CHAINS, TARGETS, _tokens(metas)) == []
    ov2 = funded_overrides(rpc, {m.token0.address: d0 * 2, m.token1.address: d1 * 2}, wallet, [cfg["npm"]])
    r2 = preflight(rpc, plan, wallet, ov2)
    print("T1 mint preflight:", r2.ok, r2.outputs.get("mint"), r2.reasons)
    assert r2.ok, r2.reasons
    mint = r2.outputs["mint"]
    assert mint["liquidity"] > 0 and mint["amount0"] <= d0 and mint["amount1"] <= d1

    # unfunded wallet -> structured failure with a revert reason
    bad = preflight(rpc, swap_plan, wallet)
    print("T1 unfunded:", bad.ok, bad.reasons)
    assert not bad.ok and bad.reasons and "reverted" in bad.reasons[0]
    assert bad.outputs["steps"][0]["ok"] is False and bad.outputs["steps"][0]["error"]
    bad2 = preflight(rpc, plan, wallet)
    assert not bad2.ok and any("reverted" in x for x in bad2.reasons)
    print("T1 unfunded mint:", bad2.reasons)


@pytest.mark.online
def test_online_t3_robinhood_swap(metas):
    from lpbot.chain.rpc import Rpc
    rpc = Rpc("robinhood", use_hyperrpc=False)
    m = metas[T3]
    cfg = CHAINS["robinhood"]
    assert m.token0.address == cfg["wrapped_native"]
    wallet = _fresh_wallet()
    amt = 10**15
    ov = funded_overrides(rpc, {m.token0.address: amt}, wallet, [cfg["router"]])
    plan = TxPlan("robinhood", (Call(cfg["router"], encode.enc_exact_input_single(
        m.token0.address, m.token1.address, m.fee, wallet, amt, 0)),), "swap", {"wallet": wallet})
    r = preflight(rpc, plan, wallet, ov)
    print("T3 swap preflight:", r.ok, r.outputs.get("swap"), r.reasons)
    assert r.ok, r.reasons
    assert r.outputs["swap"]["amount_out"] > 0
    bad = preflight(rpc, plan, wallet)
    print("T3 unfunded:", bad.reasons)
    assert not bad.ok and bad.reasons


def test_revert_reason_parsing():
    from lpbot.exec import revert_reason
    err = ("eth_call: {'code': 3, 'message': 'execution reverted: STF', 'data': '0x08c379a0" + "00" * 31 + "20" + "00" * 31
           + "03" + "535446" + "00" * 29 + "'}")
    assert revert_reason(err) == "execution reverted: STF [Error: STF]"
    assert "Panic 0x11" in revert_reason("{'message': 'execution reverted', 'data': '0x4e487b71" + "00" * 31 + "11'}")
