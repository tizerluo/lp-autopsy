"""WP1: exact v3 math + swap loop. The key tests replay recorded on-chain QuoterV2 results and Swap events to the wei."""
import math
import random
import time

import pytest

from lpbot import fixtures_io
from lpbot import v3math as v3
from lpbot.v3math import (MAX_SQRT_RATIO, MAX_TICK, MIN_SQRT_RATIO, MIN_TICK, Q96, Q128, compute_swap_step,
                          get_amount0_delta, get_amount1_delta, get_amounts_for_liquidity, get_liquidity_for_amounts,
                          get_next_sqrt_price_from_input, get_next_sqrt_price_from_output, get_sqrt_ratio_at_tick,
                          get_tick_at_sqrt_ratio, mul_div, mul_div_rounding_up,
                          next_initialized_tick_within_one_word, protocol_fee_cut, simulate_swap)


# ----------------------------------------------------------------------------- TickMath
def test_constants():
    assert (MIN_TICK, MAX_TICK) == (-887272, 887272)
    assert MIN_SQRT_RATIO == 4295128739
    assert MAX_SQRT_RATIO == 1461446703485210103287273052203988822378723970342
    assert Q96 == 2**96 and Q128 == 2**128


def test_sqrt_ratio_known_values():
    assert get_sqrt_ratio_at_tick(0) == 2**96
    assert get_sqrt_ratio_at_tick(MIN_TICK) == MIN_SQRT_RATIO
    assert get_sqrt_ratio_at_tick(MAX_TICK) == MAX_SQRT_RATIO
    # values from the Uniswap v3-core TickMath test-suite
    assert get_sqrt_ratio_at_tick(1) == 79232123823359799118286999568
    assert get_sqrt_ratio_at_tick(-1) == 79224201403219477170569942574
    assert get_sqrt_ratio_at_tick(50) == 79426470787362580746886972461
    assert get_sqrt_ratio_at_tick(-50) == 79030349367926598376800521322
    assert get_sqrt_ratio_at_tick(100) == 79625275426524748796330556128
    assert get_sqrt_ratio_at_tick(-100) == 78833030112140176575862854579


def test_sqrt_ratio_out_of_range():
    for t in (MIN_TICK - 1, MAX_TICK + 1):
        with pytest.raises(ValueError):
            get_sqrt_ratio_at_tick(t)
    for p in (MIN_SQRT_RATIO - 1, MAX_SQRT_RATIO):
        with pytest.raises(ValueError):
            get_tick_at_sqrt_ratio(p)


def test_sqrt_ratio_matches_float():
    for t in range(-887000, 887001, 7919):
        exp = 1.0001 ** (t / 2) * 2**96
        assert get_sqrt_ratio_at_tick(t) == pytest.approx(exp, rel=1e-9)


def test_tick_roundtrip_and_monotonic():
    rng = random.Random(1)
    ticks = [MIN_TICK, MIN_TICK + 1, -887271, -500000, -65914, -1, 0, 1, 6, 12345, 500000, MAX_TICK - 1, MAX_TICK]
    ticks += [rng.randint(MIN_TICK, MAX_TICK) for _ in range(3000)]
    for t in ticks:
        r = get_sqrt_ratio_at_tick(t)
        if t < MAX_TICK:     # getTickAtSqrtRatio requires price < MAX_SQRT_RATIO (== ratio of MAX_TICK)
            assert get_tick_at_sqrt_ratio(r) == t
            # the price just below the next tick's ratio still maps to this tick
            assert get_tick_at_sqrt_ratio(get_sqrt_ratio_at_tick(t + 1) - 1) == t
    ts = list(range(-3000, 3000))
    rs = [get_sqrt_ratio_at_tick(t) for t in ts]
    assert all(a < b for a, b in zip(rs, rs[1:]))
    assert get_tick_at_sqrt_ratio(MIN_SQRT_RATIO) == MIN_TICK
    assert get_tick_at_sqrt_ratio(MAX_SQRT_RATIO - 1) == MAX_TICK - 1


def test_tick_at_sqrt_ratio_floor_property():
    rng = random.Random(2)
    for _ in range(2000):
        p = rng.randint(MIN_SQRT_RATIO, MAX_SQRT_RATIO - 1)
        t = get_tick_at_sqrt_ratio(p)
        assert get_sqrt_ratio_at_tick(t) <= p
        assert t == MAX_TICK or p < get_sqrt_ratio_at_tick(t + 1)


# ----------------------------------------------------------------------------- FullMath
def test_mul_div():
    assert mul_div(5, 7, 3) == 11 and mul_div_rounding_up(5, 7, 3) == 12
    assert mul_div(6, 7, 3) == mul_div_rounding_up(6, 7, 3) == 14
    assert mul_div(2**255, 2**255, 2**255) == 2**255      # 512-bit intermediate is fine
    with pytest.raises(ValueError):
        mul_div(1, 1, 0)
    with pytest.raises(ValueError):
        mul_div_rounding_up(2**255, 4, 1)
    with pytest.raises(ValueError):
        mul_div(2**255, 4, 1)
    rng = random.Random(3)
    for _ in range(500):
        a, b, d = rng.getrandbits(160), rng.getrandbits(160), rng.getrandbits(100) + 1
        lo, hi = mul_div(a, b, d), mul_div_rounding_up(a, b, d)
        assert lo <= hi <= lo + 1 and (hi == lo) == (a * b % d == 0)


# ----------------------------------------------------------------------------- SqrtPriceMath
def test_amount_deltas_rounding():
    rng = random.Random(4)
    for _ in range(500):
        t = rng.randint(-200000, 200000)
        sa, sb = get_sqrt_ratio_at_tick(t), get_sqrt_ratio_at_tick(t + rng.randint(1, 5000))
        liq = rng.getrandbits(rng.randint(10, 100)) + 1
        for fn in (get_amount0_delta, get_amount1_delta):
            up, down = fn(sa, sb, liq, True), fn(sa, sb, liq, False)
            assert down <= up <= down + 1
            assert fn(sb, sa, liq, True) == up        # argument order irrelevant
        assert get_amount1_delta(sa, sb, liq, False) == liq * (sb - sa) // Q96
    assert get_amount0_delta(Q96, 2 * Q96, 0, True) == 0
    with pytest.raises(ValueError):
        get_amount0_delta(0, Q96, 1, True)
    # signed variants
    assert v3.get_amount0_delta_signed(Q96, 2 * Q96, -10**18) == -get_amount0_delta(Q96, 2 * Q96, 10**18, False)
    assert v3.get_amount1_delta_signed(Q96, 2 * Q96, 10**18) == get_amount1_delta(Q96, 2 * Q96, 10**18, True)


def test_next_sqrt_price_directions_and_rounding():
    rng = random.Random(5)
    for _ in range(500):
        sp = get_sqrt_ratio_at_tick(rng.randint(-100000, 100000))
        liq = rng.getrandbits(rng.randint(30, 100)) + 1
        amt = rng.getrandbits(rng.randint(5, 90)) + 1
        for z in (True, False):
            pin = get_next_sqrt_price_from_input(sp, liq, amt, z)
            assert (pin <= sp) if z else (pin >= sp)
            # price moves by at most what the (rounded up) delta requires: the amount actually consumed <= amt
            used = get_amount0_delta(pin, sp, liq, True) if z else get_amount1_delta(sp, pin, liq, True)
            assert used <= amt + 1 or pin == sp
            try:
                pout = get_next_sqrt_price_from_output(sp, liq, amt, z)
            except ValueError:
                continue                                  # output larger than reserves
            assert (pout <= sp) if z else (pout >= sp)
            got = get_amount1_delta(pout, sp, liq, False) if z else get_amount0_delta(sp, pout, liq, False)
            assert got >= amt - 1                         # exact-output never under-delivers (up to delta rounding)
    assert get_next_sqrt_price_from_input(Q96, 10**18, 0, True) == Q96
    with pytest.raises(ValueError):
        get_next_sqrt_price_from_input(Q96, 0, 1, True)
    with pytest.raises(ValueError):
        get_next_sqrt_price_from_output(Q96, 10**18, 10**30, False)   # drains token0 -> revert


def test_next_sqrt_price_hand_values():
    # token1 in: sp += amount*Q96/L
    assert get_next_sqrt_price_from_input(Q96, 10**18, 10**17, False) == Q96 + Q96 // 10
    # token0 in: sp = L*sp/(L + amount*sp/Q96)
    assert get_next_sqrt_price_from_input(Q96, 10**18, 10**17, True) == mul_div_rounding_up(10**18 << 96, Q96, (10**18 << 96) + 10**17 * Q96)
    # uniswap core test vector: getNextSqrtPriceFromInput(1<<96, 1e18, 0.1e18, false) = 87150978765690771352898345369
    assert get_next_sqrt_price_from_input(Q96, 10**18, 10**17, False) == 87150978765690771352898345369
    # ... and zeroForOne: 72025602285694852357767227579
    assert get_next_sqrt_price_from_input(Q96, 10**18, 10**17, True) == 72025602285694852357767227579
    assert get_next_sqrt_price_from_output(Q96, 10**18, 10**17, False) == 88031291682515930659493278152
    assert get_next_sqrt_price_from_output(Q96, 10**18, 10**17, True) == 71305346262837903834189555302


# ----------------------------------------------------------------------------- SwapMath
def test_compute_swap_step_properties():
    rng = random.Random(6)
    for _ in range(2000):
        t = rng.randint(-100000, 100000)
        cur = get_sqrt_ratio_at_tick(t)
        tgt = get_sqrt_ratio_at_tick(t + rng.choice([-1, 1]) * rng.randint(1, 3000))
        liq = rng.getrandbits(rng.randint(30, 100)) + 1
        fee = rng.choice([100, 500, 2500, 3000, 10000])
        z = cur >= tgt
        # exact input
        rem = rng.getrandbits(rng.randint(5, 100)) + 1
        nxt, ain, aout, f = compute_swap_step(cur, tgt, liq, rem, fee)
        assert f >= 0 and ain >= 0 and aout >= 0
        assert ain + f <= rem or nxt == tgt               # exact input never overspends unless the target is reached...
        if nxt != tgt:
            assert ain + f == rem                         # ...and a partial step spends everything
        assert (cur >= nxt >= tgt) if z else (cur <= nxt <= tgt)
        # exact output
        rem = -(rng.getrandbits(rng.randint(5, 100)) + 1)
        nxt, ain, aout, f = compute_swap_step(cur, tgt, liq, rem, fee)
        assert aout <= -rem and f >= 0
        assert (cur >= nxt >= tgt) if z else (cur <= nxt <= tgt)
        if nxt != tgt:
            assert aout == -rem or aout >= -rem - 1       # delivered fully (clamped) when the target is not reached
        assert f == mul_div_rounding_up(ain, fee, 1_000_000 - fee) or nxt != tgt


def test_compute_swap_step_hand():
    # uniswap core vector: exact in, target reached: price 1 -> 101/100, L=2e18, 1e18 remaining, fee 600
    cur = Q96
    tgt = 79623317895830914510639640423      # encodePriceSqrt(101, 100)
    nxt, ain, aout, f = compute_swap_step(cur, tgt, 2 * 10**18, 10**18, 600)
    assert nxt == tgt and ain == 9975124224178055 and f == 5988667735148 and aout == 9925619580021728
    # zero liquidity: just jump to target, nothing exchanged
    assert compute_swap_step(cur, tgt, 0, 10**18, 3000) == (tgt, 0, 0, 0)


# ----------------------------------------------------------------------------- TickBitmap
def test_bitmap_search():
    bm = {0: (1 << 3) | (1 << 200), -1: 1 << 255}
    ts = 10
    assert next_initialized_tick_within_one_word(bm, 30, ts, True) == (30, True)            # exactly on it
    assert next_initialized_tick_within_one_word(bm, 35, ts, True) == (30, True)
    assert next_initialized_tick_within_one_word(bm, 20, ts, True) == (0, False)            # word start
    assert next_initialized_tick_within_one_word(bm, 30, ts, False) == (2000, True)          # strictly greater
    assert next_initialized_tick_within_one_word(bm, 2000, ts, False) == (2550, False)       # end of word 0
    assert next_initialized_tick_within_one_word(bm, -1, ts, False) == (30, True)             # compressed -1 + 1 = 0
    # negative ticks: compressed uses floor division
    assert next_initialized_tick_within_one_word(bm, -5, ts, True) == (-10, True)            # compressed -1 -> bit 255 of word -1
    assert next_initialized_tick_within_one_word(bm, -11, ts, True) == (-2560, False)
    assert next_initialized_tick_within_one_word(bm, -15, ts, False) == (-10, True)
    assert next_initialized_tick_within_one_word({}, 0, ts, True) == (0, False)
    assert next_initialized_tick_within_one_word({}, 0, ts, False) == (2550, False)


# ----------------------------------------------------------------------------- protocol fee
def test_protocol_fee_cut_examples():
    # uni: low nibble = zeroForOne denominator, high nibble = oneForZero denominator
    fp = 4 + (6 << 4)
    assert protocol_fee_cut("uni_v3", 1000, fp, True) == 250
    assert protocol_fee_cut("uni_v3", 1000, fp, False) == 166
    assert protocol_fee_cut("uni_v3", 1000, 6 << 4, True) == 0
    assert protocol_fee_cut("uni_v3", 1000, 0, False) == 0
    # pcs: two 16-bit shares in 1e-4
    fp = 3200 + (1500 << 16)
    assert protocol_fee_cut("pcs_v3", 1000, fp, True) == 320
    assert protocol_fee_cut("pcs_v3", 1001, fp, False) == 150
    assert protocol_fee_cut("pcs_v3", 999, 0, True) == 0
    assert protocol_fee_cut("pcs_v3", 10**18, 209718400, True) == 32 * 10**16
    with pytest.raises(ValueError):
        protocol_fee_cut("foo", 1, 1, True)


# ----------------------------------------------------------------------------- LiquidityAmounts
def test_liquidity_amounts_roundtrip():
    rng = random.Random(7)
    for _ in range(500):
        lo = rng.randint(-100000, 100000)
        hi = lo + rng.randint(1, 20000)
        sa, sb = get_sqrt_ratio_at_tick(lo), get_sqrt_ratio_at_tick(hi)
        sp = get_sqrt_ratio_at_tick(rng.randint(lo - 3000, hi + 3000))
        a0, a1 = rng.getrandbits(rng.randint(30, 90)), rng.getrandbits(rng.randint(30, 90))
        liq = get_liquidity_for_amounts(sp, sa, sb, a0, a1)
        r0, r1 = get_amounts_for_liquidity(sp, sa, sb, liq)
        assert r0 <= a0 and r1 <= a1
        # swapped bounds are accepted
        assert get_liquidity_for_amounts(sp, sb, sa, a0, a1) == liq
        assert get_amounts_for_liquidity(sp, sb, sa, liq) == (r0, r1)
        if sp <= sa:
            assert r1 == 0
        elif sp >= sb:
            assert r0 == 0
    # at the lower bound only token0 is needed
    sa, sb = get_sqrt_ratio_at_tick(-100), get_sqrt_ratio_at_tick(100)
    assert get_amounts_for_liquidity(sa, sa, sb, 10**18)[1] == 0


# ----------------------------------------------------------------------------- simulate_swap: on-chain replay
def _quote_cases():
    """Yield (id, meta, snapshot, quote) for every finished run."""
    for run in fixtures_io.live_runs():
        for key, m in fixtures_io.metas(run).items():
            for i, snap in enumerate(fixtures_io.full_snapshots(run, m.chain, m.address)):
                for q in snap.quotes:
                    if q.amount_out is not None:
                        yield f"{run.name}/{key}#{i}", m, snap, q


def _run_quote(m, snap, q):
    st = snap.state
    return simulate_swap(dex=m.dex, sqrt_price_x96=st.sqrt_price_x96, tick=st.tick, liquidity=st.liquidity, fee=m.fee,
                         fee_protocol=st.fee_protocol, tick_spacing=m.tick_spacing, bitmap=snap.bitmap,
                         liquidity_net={t: i.liquidity_net for t, i in snap.ticks.items()},
                         zero_for_one=q.zero_for_one, amount_specified=q.amount_in)


def _covered(m, snap, res):
    """True if every step with active liquidity stays inside the bitmap words recorded in the snapshot."""
    lo, hi = min(snap.bitmap), max(snap.bitmap)
    return all(lo <= (s.tick_next // m.tick_spacing) >> 8 <= hi for s in res.steps if s.liquidity > 0)


def test_quoter_exact_match():
    """simulate_swap == QuoterV2 to the wei (amount_out and sqrt_price_after), all finished runs.

    A few huge quotes (up to ~250 ticks crossed) run off the recorded bitmap window (-60%..+150% of price) where the
    snapshot has no data (words are missing, liquidity from positions closing outside the window is unknown): those
    are reported separately and only required to NOT be in-window mismatches.
    """
    checked = matched = covered = covered_matched = 0
    bad = []
    for cid, m, snap, q in _quote_cases():
        res = _run_quote(m, snap, q)
        out = -(res.amount1 if q.zero_for_one else res.amount0)
        ok = out == q.amount_out and res.sqrt_price_x96 == q.sqrt_price_after
        in_window = _covered(m, snap, res)
        checked += 1
        matched += ok
        covered += in_window
        covered_matched += ok and in_window
        if in_window and not ok:
            bad.append((cid, q))
        # the swap direction/amounts are always consistent with the pool convention
        assert (res.amount0 if q.zero_for_one else res.amount1) <= q.amount_in
    print(f"quote cases: checked={checked} matched={matched} in-window={covered} in-window matched={covered_matched}")
    assert not bad, f"in-window mismatches: {bad[:3]}"
    assert checked >= 150
    assert covered >= 150
    assert covered_matched == covered


def test_quote_ticks_crossed_consistent():
    """QuoterV2's ticks_crossed (PoolTicksCounter, inclusive at the ends) is within 1 of our initialized crossings."""
    n = 0
    for cid, m, snap, q in _quote_cases():
        res = _run_quote(m, snap, q)
        if not _covered(m, snap, res) or q.ticks_crossed is None:
            continue
        assert abs(sum(s.crossed and s.initialized for s in res.steps) - q.ticks_crossed) <= 1, cid
        n += 1
    assert n >= 150


def test_replay_swap_events():
    """Replay every recorded Swap event after the first snapshot, chained from the snapshot state (stop at Mint/Burn).

    Amounts, final sqrt price, tick, liquidity and (pcs) protocol fee must equal the event. Routers sometimes pass a
    price limit; if the plain swap does not reproduce the event we retry with limit = event price.
    """
    n = n_limit = n_pcs = 0
    for run in fixtures_io.live_runs():
        for m in fixtures_io.metas(run).values():
            snaps = fixtures_io.full_snapshots(run, m.chain, m.address)
            if not snaps:
                continue
            snap = snaps[0]
            st = snap.state
            sp, tick, liq = st.sqrt_price_x96, st.tick, st.liquidity
            ln = {t: i.liquidity_net for t, i in snap.ticks.items()}
            for e in fixtures_io.events(run, m.chain, m.address):
                if e.block <= st.block:
                    continue
                if type(e).__name__ != "SwapEvent":
                    break
                z = e.amount0 > 0
                exp = (e.amount0, e.amount1, e.sqrt_price_x96, e.tick, e.liquidity)
                for limit in (None, e.sqrt_price_x96):
                    res = simulate_swap(dex=m.dex, sqrt_price_x96=sp, tick=tick, liquidity=liq, fee=m.fee,
                                        fee_protocol=st.fee_protocol, tick_spacing=m.tick_spacing, bitmap=snap.bitmap,
                                        liquidity_net=ln, zero_for_one=z,
                                        amount_specified=e.amount0 if z else e.amount1, sqrt_price_limit_x96=limit)
                    if (res.amount0, res.amount1, res.sqrt_price_x96, res.tick, res.liquidity) == exp:
                        break
                else:
                    pytest.fail(f"swap replay mismatch {m.chain}:{m.address} block {e.block}")
                n += 1
                n_limit += limit is not None
                if m.dex == "pcs_v3":
                    assert sum(s.protocol_fee for s in res.steps) == (e.protocol_fees0 if z else e.protocol_fees1)
                    n_pcs += 1
                sp, tick, liq = e.sqrt_price_x96, e.tick, e.liquidity
    print(f"swap events replayed={n} (with price limit={n_limit}, pcs protocol-fee checked={n_pcs})")
    assert n >= 80 and n_pcs >= 20


# ----------------------------------------------------------------------------- simulate_swap: properties
def _toy_pool(dex="uni_v3", fee=3000, ts=60, fee_protocol=0):
    """A pool with three overlapping positions around tick 0 (liquidity_net set consistently)."""
    pos = [(-600, 600, 10**21), (-1200, 120, 5 * 10**20), (-60, 1800, 3 * 10**20)]
    ln: dict[int, int] = {}
    bm: dict[int, int] = {}
    for lo, hi, L in pos:
        ln[lo] = ln.get(lo, 0) + L
        ln[hi] = ln.get(hi, 0) - L
    for t in ln:
        c = t // ts
        bm[c >> 8] = bm.get(c >> 8, 0) | (1 << (c & 255))
    liq = sum(L for lo, hi, L in pos if lo <= 0 < hi)
    return dict(dex=dex, sqrt_price_x96=get_sqrt_ratio_at_tick(0), tick=0, liquidity=liq, fee=fee, fee_protocol=fee_protocol,
                tick_spacing=ts, bitmap=bm, liquidity_net=ln)


@pytest.mark.parametrize("dex,fp", [("uni_v3", 0), ("uni_v3", 4 + (5 << 4)), ("pcs_v3", 3200 + (3200 << 16))])
@pytest.mark.parametrize("z", [True, False])
def test_exact_in_out_consistency(dex, fp, z):
    pool = _toy_pool(dex=dex, fee_protocol=fp)
    for amt in (10**12, 10**15, 3 * 10**16, 2 * 10**17, 10**18):
        rin = simulate_swap(**pool, zero_for_one=z, amount_specified=amt)
        out = -(rin.amount1 if z else rin.amount0)
        assert (rin.amount0 if z else rin.amount1) == amt                   # all input consumed (pool deep enough)
        assert out > 0
        # exact output of the same output needs <= the input (rounding favours the pool by a few wei at most)
        rout = simulate_swap(**pool, zero_for_one=z, amount_specified=-out)
        need = rout.amount0 if z else rout.amount1
        assert -(rout.amount1 if z else rout.amount0) == out
        assert amt - 3 * (len(rin.steps) + len(rout.steps)) <= need <= amt + 1
        assert rout.sqrt_price_x96 in (rin.sqrt_price_x96,) or abs(rout.sqrt_price_x96 - rin.sqrt_price_x96) <= 2**96 // 10**12 * 10
        # pool is never short-changed: re-running exact-in with `need` gives at least `out`
        again = simulate_swap(**pool, zero_for_one=z, amount_specified=need)
        assert -(again.amount1 if z else again.amount0) >= out


@pytest.mark.parametrize("dex,fp", [("uni_v3", 0), ("uni_v3", 3 + (3 << 4)), ("pcs_v3", 3200 + (3200 << 16))])
@pytest.mark.parametrize("z", [True, False])
def test_fee_growth_equals_sum_of_steps(dex, fp, z):
    pool = _toy_pool(dex=dex, fee_protocol=fp)
    for amt in (10**15, 4 * 10**17, 10**18):
        res = simulate_swap(**pool, zero_for_one=z, amount_specified=amt)
        assert res.fee_growth_global_delta_x128 == sum(s.fee_growth_delta_x128 for s in res.steps)
        for s in res.steps:
            assert s.fee_amount >= 0 and 0 <= s.protocol_fee <= s.fee_amount
            assert s.protocol_fee == protocol_fee_cut(dex, s.fee_amount, fp, z)
            exp = mul_div(s.fee_amount - s.protocol_fee, Q128, s.liquidity) if s.liquidity else 0
            assert s.fee_growth_delta_x128 == exp
            assert s.sqrt_price_start != s.sqrt_price_end or s.amount_in == 0
        # all input accounted: sum of (amount_in + fee) == amount specified
        assert sum(s.amount_in + s.fee_amount for s in res.steps) == amt
        if fp:
            assert sum(s.protocol_fee for s in res.steps) > 0
        if len(res.steps) > 1:                                   # crossed ticks: steps chain together
            assert all(a.sqrt_price_end == b.sqrt_price_start for a, b in zip(res.steps, res.steps[1:]))


def test_swap_crosses_ticks_and_liquidity():
    pool = _toy_pool()
    res = simulate_swap(**pool, zero_for_one=True, amount_specified=3 * 10**20)
    crossed = [s.tick_next for s in res.steps if s.crossed and s.initialized]
    assert crossed and crossed == sorted(crossed, reverse=True)
    assert {t for t in crossed} <= set(pool["liquidity_net"])
    assert res.tick < crossed[-1]                    # zeroForOne: tick = tickNext - 1 after the last crossing
    # price limit stops the swap; inputs are not mutated
    bm_before = dict(pool["bitmap"])
    lim = get_sqrt_ratio_at_tick(-100)
    r2 = simulate_swap(**pool, zero_for_one=True, amount_specified=3 * 10**20, sqrt_price_limit_x96=lim)
    assert r2.sqrt_price_x96 == lim and r2.amount0 < 3 * 10**20
    assert pool["bitmap"] == bm_before
    # exhausting all liquidity ends at the limit with partial fill
    big = simulate_swap(**pool, zero_for_one=False, amount_specified=10**30)
    assert big.sqrt_price_x96 == MAX_SQRT_RATIO - 1 and big.liquidity == 0 and big.amount1 < 10**30


def test_invalid_args():
    pool = _toy_pool()
    with pytest.raises(ValueError):
        simulate_swap(**pool, zero_for_one=True, amount_specified=0)
    with pytest.raises(ValueError):
        simulate_swap(**pool, zero_for_one=True, amount_specified=1, sqrt_price_limit_x96=pool["sqrt_price_x96"] + 1)
    with pytest.raises(ValueError):
        simulate_swap(**pool, zero_for_one=False, amount_specified=1, sqrt_price_limit_x96=pool["sqrt_price_x96"])
    with pytest.raises(ValueError):
        simulate_swap(**pool, zero_for_one=True, amount_specified=1, sqrt_price_limit_x96=MIN_SQRT_RATIO)


def test_simulate_swap_performance():
    cases = list(_quote_cases())[:40]
    t0 = time.perf_counter()
    n = 0
    for _ in range(5):
        for _cid, m, snap, q in cases:
            _run_quote(m, snap, q)
            n += 1
    rate = n / (time.perf_counter() - t0)
    print(f"simulate_swap: {rate:.0f} swaps/s (incl. dict building)")
    assert rate > 1000
