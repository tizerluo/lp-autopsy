"""WP2: tick map + event replay + virtual-position fees, checked against every finished live-recorded run (offline)."""
from __future__ import annotations

import functools
from collections import Counter
from dataclasses import dataclass, field

import pytest

from lpbot import fixtures_io
from lpbot.accounting import PoolReplayer, TickMap, decode_events
from lpbot.types import BurnEvent, FullSnapshot, MintEvent, PoolState, SwapEvent, TickInfo
from lpbot.v3math import (MAX_TICK, MIN_TICK, Q128, get_amounts_for_liquidity, get_sqrt_ratio_at_tick, simulate_swap)

M256 = (1 << 256) - 1


# ----------------------------------------------------------------------------- one replay pass per (run, pool)
@dataclass
class PoolPass:
    name: str
    meta: object
    snap: FullSnapshot
    replayer: PoolReplayer
    events: list
    n_swaps: int = 0
    n_matched: int = 0
    modes: Counter = field(default_factory=Counter)
    cp_checked: int = 0
    cp_skipped: int = 0
    cp_bad: list = field(default_factory=list)
    snap_checked: int = 0
    snap_skipped: int = 0
    snap_bad: list = field(default_factory=list)
    quote_checked: int = 0
    quote_bad: list = field(default_factory=list)
    sum_growth: list = field(default_factory=lambda: [0, 0])      # swap-only fee growth (excl. flash) per token
    n_steps: int = 0
    min_step_liq: int | None = None
    virt: dict = field(default_factory=dict)                      # pos_id -> (tl, tu, L)
    bound_violations: list = field(default_factory=list)
    n_flash: int = 0


def _compare_tickmaps(rep: PoolReplayer, later: FullSnapshot) -> list[str]:
    diffs = []
    tm = rep.ticks
    words = set(tm.covered_words) & set(later.bitmap)
    for w in sorted(words):
        if tm.bitmap.get(w, 0) != later.bitmap[w]:
            diffs.append(f"bitmap word {w}: {tm.bitmap.get(w, 0):#x} != {later.bitmap[w]:#x}")
    ts = rep.meta.tick_spacing
    inw = lambda t: ((t // ts) >> 8) in words  # noqa: E731
    later_ticks = {t: i for t, i in later.ticks.items() if i.initialized and i.liquidity_gross > 0 and inw(t)}
    mine = {t for t in tm.liquidity_gross if inw(t)}
    if mine != set(later_ticks):
        diffs.append(f"tick sets differ: only replay {sorted(mine - set(later_ticks))[:5]} only snap {sorted(set(later_ticks) - mine)[:5]}")
    for t, i in later_ticks.items():
        if t not in mine:
            continue
        got = (tm.liquidity_gross[t], tm.liquidity_net[t], *tm.fee_growth_outside(t))
        exp = (i.liquidity_gross, i.liquidity_net, i.fee_growth_outside0_x128, i.fee_growth_outside1_x128)
        if got != exp:
            diffs.append(f"tick {t}: replay {got} != snapshot {exp}")
    return diffs


def _virtual_ranges(meta, snap, events) -> dict[str, tuple[int, int, int]]:
    ts = meta.tick_spacing
    ticks = [snap.state.tick] + [e.tick for e in events if isinstance(e, SwapEvent)]
    lo, hi = min(ticks), max(ticks)
    liqs = [snap.state.liquidity] + [e.liquidity for e in events if isinstance(e, SwapEvent)]
    pos = [x for x in liqs if x > 0] or [10**6]
    lv = max(1, min(pos) // 10**4)
    a, b = (lo // ts - 2) * ts, (hi // ts + 2) * ts
    s = ((lo + hi) // 2 // ts) * ts
    if not a < s < b:
        s = (a + b) // 2 // ts * ts
    t_lo = -((-MIN_TICK) // ts) * ts
    t_hi = (MAX_TICK // ts) * ts
    far = (hi // ts + 3) * ts
    return {"full": (t_lo, t_hi, lv), "untouched": (far, far + 10 * ts, lv), "A_S": (a, s, lv), "S_B": (s, b, lv),
            "A_B": (a, b, lv)}


def _run_pass(run, key, meta) -> PoolPass | None:
    snaps = fixtures_io.full_snapshots(run, meta.chain, meta.address)
    if not snaps:
        return None
    snap = snaps[0]
    st0 = snap.state
    events = [e for e in decode_events(fixtures_io.raw_logs(run, meta.chain, meta.address)) if e.block > st0.block]
    cps = fixtures_io.checkpoints(run, meta.chain, meta.address)
    cover_end = cps[-1].block if cps else st0.block
    rep = PoolReplayer(meta, snap)
    pp = PoolPass(f"{run.name}/{key}", meta, snap, rep, events)
    pp.virt = _virtual_ranges(meta, snap, events)
    for pid, (tl, tu, lv) in pp.virt.items():
        rep.add_virtual(pid, tl, tu, lv)
    milestones = sorted([("cp", c.block, c) for c in cps if st0.block < c.block <= cover_end] +
                        [("snap", s.state.block, s) for s in snaps[1:] if s.state.block <= cover_end],
                        key=lambda m: (m[1], m[0]))
    all_matched = True

    def flush(upto: int | None):
        nonlocal milestones
        while milestones and (upto is None or milestones[0][1] < upto):
            kind, blk, obj = milestones.pop(0)
            if kind == "cp":
                if not all_matched:
                    pp.cp_skipped += 1
                    continue
                pp.cp_checked += 1
                got = (rep.fee_growth_global0_x128, rep.fee_growth_global1_x128, rep.liquidity, rep.sqrt_price_x96)
                exp = (obj.fee_growth_global0_x128, obj.fee_growth_global1_x128, obj.liquidity, obj.sqrt_price_x96)
                if got != exp:
                    pp.cp_bad.append((blk, got, exp))
            else:
                if not all_matched:
                    pp.snap_skipped += 1
                    continue
                pp.snap_checked += 1
                diffs = _compare_tickmaps(rep, obj)
                if (rep.sqrt_price_x96, rep.tick, rep.liquidity) != (obj.state.sqrt_price_x96, obj.state.tick, obj.state.liquidity):
                    diffs.append("pool state differs")
                if (rep.fee_growth_global0_x128, rep.fee_growth_global1_x128) != (obj.state.fee_growth_global0_x128, obj.state.fee_growth_global1_x128):
                    diffs.append("fee growth global differs")
                if diffs:
                    pp.snap_bad.append((blk, diffs[:5]))
                # QuoterV2 cross-check of the replayed tick map (only quotes fully inside the common recorded words)
                words = set(rep.ticks.covered_words) & set(obj.bitmap)
                for q in obj.quotes:
                    if q.amount_out is None:
                        continue
                    res = rep.quote(q.zero_for_one, q.amount_in)
                    if not all((s.tick_next // meta.tick_spacing) >> 8 in words for s in res.steps if s.liquidity > 0):
                        continue
                    pp.quote_checked += 1
                    out = -(res.amount1 if q.zero_for_one else res.amount0)
                    if (out, res.sqrt_price_x96) != (q.amount_out, q.sqrt_price_after):
                        pp.quote_bad.append((blk, q))

    for ev in events:
        flush(ev.block)
        rec = rep.apply(ev)
        if rec.kind == "flash":
            pp.n_flash += 1
        if rec.kind != "swap":
            continue
        pp.n_swaps += 1
        pp.n_matched += rec.matched
        pp.modes[rec.mode] += 1
        all_matched &= rec.matched
        for s in rec.steps:
            pp.sum_growth[0 if rec.zero_for_one else 1] += s.fee_growth_delta_x128
            pp.n_steps += 1
            if s.liquidity > 0 and (pp.min_step_liq is None or s.liquidity < pp.min_step_liq):
                pp.min_step_liq = s.liquidity
        # invariant 3 (per swap): fee <= sum over steps of lp_fee * Lv / (Ls + Lv)
        for pid, (tl, tu, lv) in pp.virt.items():
            ub = sum((s.fee_amount - s.protocol_fee) * lv // (s.liquidity + lv) for s in rec.steps if s.liquidity > 0)
            f0, f1 = rec.virtual_fees[pid]
            if f0 + f1 > ub or f0 < 0 or f1 < 0 or (f0 if not rec.zero_for_one else f1):
                pp.bound_violations.append((pid, ev.block, f0, f1, ub))
    flush(None)
    return pp


@functools.lru_cache(maxsize=None)
def _all_passes() -> tuple[PoolPass, ...]:
    out = []
    for run in fixtures_io.live_runs():
        for key, meta in fixtures_io.metas(run).items():
            pp = _run_pass(run, key, meta)
            if pp is not None:
                out.append(pp)
    return tuple(out)


@pytest.fixture(scope="module")
def passes():
    ps = _all_passes()
    assert ps, "no finished live runs with full snapshots"
    return ps


# ----------------------------------------------------------------------------- invariant 1
def test_invariant1_swap_replay_matches_events(passes):
    tot = Counter()
    for p in passes:
        print(f"{p.name}: swaps={p.n_swaps} matched={p.n_matched} unmatched={p.n_swaps - p.n_matched} "
              f"modes={dict(p.modes)} mint/burn={len(p.events) - p.n_swaps - p.n_flash} flash={p.n_flash}")
        for d in p.replayer.discrepancies:
            print("  UNMATCHED:", d)
        tot["swaps"] += p.n_swaps
        tot["matched"] += p.n_matched
        assert p.replayer.n_matched == p.n_matched
        assert p.n_swaps - p.n_matched == 0, p.replayer.discrepancies[:3]
        # the replayer's own state equals the last swap event of the pool
        sw = [e for e in p.events if isinstance(e, SwapEvent)]
        if sw and p.events[-1] is sw[-1]:
            assert (p.replayer.sqrt_price_x96, p.replayer.tick, p.replayer.liquidity) == \
                   (sw[-1].sqrt_price_x96, sw[-1].tick, sw[-1].liquidity)
    print(f"TOTAL swaps={tot['swaps']} matched={tot['matched']}")
    assert tot["swaps"] >= 100


# ----------------------------------------------------------------------------- invariant 2
def test_invariant2_checkpoints_exact(passes):
    checked = skipped = 0
    for p in passes:
        assert not p.cp_bad, f"{p.name}: {p.cp_bad[:2]}"
        checked += p.cp_checked
        skipped += p.cp_skipped
        assert p.cp_skipped == 0 or p.n_swaps > p.n_matched      # skipping is only allowed after an unmatched swap
    print(f"checkpoints exact: checked={checked} skipped={skipped}")
    assert checked >= 3 * len(passes)


def test_invariant2b_later_snapshot_tickmap_exact(passes):
    checked = 0
    for p in passes:
        assert not p.snap_bad, f"{p.name}: {p.snap_bad[:2]}"
        assert not p.quote_bad, f"{p.name}: replayed tick map disagrees with QuoterV2: {p.quote_bad[:2]}"
        checked += p.snap_checked
        print(f"{p.name}: later snapshots checked={p.snap_checked} skipped={p.snap_skipped} quotes={p.quote_checked}")
    assert checked >= 12                                         # at least one later snapshot per pool in every run


def test_quoter_cross_check_on_replayed_tickmap(passes):
    assert sum(p.quote_checked for p in passes) >= 50


# ----------------------------------------------------------------------------- invariant 3
def test_invariant3_virtual_fee_upper_bound(passes):
    for p in passes:
        assert not p.bound_violations, f"{p.name}: {p.bound_violations[:3]}"


def test_full_range_virtual_fee_equals_liquidity_times_growth(passes):
    nonzero = 0
    for p in passes:
        tl, tu, lv = p.virt["full"]
        f = p.replayer.virtual_fees("full")
        for i in (0, 1):
            expected = lv * p.sum_growth[i] // Q128
            tol_abs = p.n_steps + 2
            lmin = p.min_step_liq or 1
            assert f[i] <= expected + tol_abs, (p.name, i, f[i], expected)
            assert f[i] >= expected - expected * lv // lmin - tol_abs - 1, (p.name, i, f[i], expected)
            nonzero += f[i] > 0
    assert nonzero >= 6


def test_untouched_range_earns_nothing(passes):
    for p in passes:
        assert p.replayer.virtual_fees("untouched") == (0, 0), p.name
        a0, a1 = p.replayer.position_amounts("untouched")
        assert (a0 > 0) != (a1 > 0)                              # entirely above the price: token0 only


def test_virtual_fees_additive_over_adjacent_ranges(passes):
    for p in passes:
        f_ab, f_as, f_sb = (p.replayer.virtual_fees(k) for k in ("A_B", "A_S", "S_B"))
        for i in (0, 1):
            assert abs(f_as[i] + f_sb[i] - f_ab[i]) <= 4 * p.n_steps + 2, (p.name, f_as, f_sb, f_ab)
            assert f_as[i] <= f_ab[i] + 2 * p.n_steps and f_sb[i] <= f_ab[i] + 2 * p.n_steps
        # a range that contains the whole price path earns at least as much as the full range minus nothing: same fees
        full = p.replayer.virtual_fees("full")
        assert all(f_ab[i] <= full[i] + 2 * p.n_steps + 2 for i in (0, 1))


def test_virtual_position_lifecycle_and_amounts():
    p = _all_passes()[0]
    rep = p.replayer
    tl, tu, lv = p.virt["A_B"]
    exp = get_amounts_for_liquidity(rep.sqrt_price_x96, get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu), lv)
    assert rep.position_amounts("A_B") == exp
    fees = rep.virtual_fees("A_B")
    assert rep.remove_virtual("A_B") == fees
    with pytest.raises(KeyError):
        rep.virtual_fees("A_B")
    rep.add_virtual("A_B", tl, tu, lv)                           # re-adding starts from zero
    assert rep.virtual_fees("A_B") == (0, 0)
    with pytest.raises(ValueError):
        rep.add_virtual("A_B", tl, tu, lv)


def test_quote_does_not_mutate_and_matches_simulate_swap():
    p = _all_passes()[0]
    rep, m = p.replayer, p.meta
    before = (rep.sqrt_price_x96, rep.tick, rep.liquidity, rep.fee_growth_global0_x128, dict(rep.ticks.bitmap),
              dict(rep.ticks.liquidity_net), dict(rep.ticks.liquidity_gross))
    for z in (True, False):
        amt = max(10, rep.liquidity // 10**6)
        res = rep.quote(z, amt)
        ref = simulate_swap(dex=m.dex, sqrt_price_x96=rep.sqrt_price_x96, tick=rep.tick, liquidity=rep.liquidity,
                            fee=m.fee, fee_protocol=rep.fee_protocol, tick_spacing=m.tick_spacing,
                            bitmap=rep.ticks.bitmap, liquidity_net=rep.ticks.liquidity_net, zero_for_one=z,
                            amount_specified=amt)
        assert res == ref
        rep.quote(z, amt, sqrt_price_limit_x96=rep.sqrt_price_x96 + (-1 if z else 1))
    assert before == (rep.sqrt_price_x96, rep.tick, rep.liquidity, rep.fee_growth_global0_x128, rep.ticks.bitmap,
                      rep.ticks.liquidity_net, rep.ticks.liquidity_gross)


# ----------------------------------------------------------------------------- error handling
def _fresh():
    run = fixtures_io.live_runs()[0]
    key, meta = next(iter(fixtures_io.metas(run).items()))
    snap = fixtures_io.full_snapshots(run, meta.chain, meta.address)[0]
    return meta, snap


def _swap(block, li, snap):
    return SwapEvent(block, li, "0x00", 0, 0, snap.state.sqrt_price_x96, snap.state.liquidity, snap.state.tick)


def test_rejects_pre_snapshot_and_out_of_order_events():
    meta, snap = _fresh()
    rep = PoolReplayer(meta, snap)
    b = snap.state.block
    for blk in (b - 5, b):
        with pytest.raises(ValueError):
            rep.apply(_swap(blk, 0, snap))
    # a zero-liquidity mint is a state no-op but advances the cursor
    mint = MintEvent(b + 5, 3, "0x00", "0x", snap.state.tick - 100, snap.state.tick + 100, 0, 0, 0)
    rec = rep.apply(mint)
    assert rec.kind == "mint" and rep.last_key == (b + 5, 3)
    for blk, li in ((b + 5, 3), (b + 5, 2), (b + 4, 9)):          # duplicate / earlier log index / earlier block
        with pytest.raises(ValueError):
            rep.apply(BurnEvent(blk, li, "0x00", "0x", mint.tick_lower, mint.tick_upper, 0, 0, 0))
    rep.apply(BurnEvent(b + 5, 4, "0x00", "0x", mint.tick_lower, mint.tick_upper, 0, 0, 0))   # in order again: fine


# ----------------------------------------------------------------------------- TickMap unit tests
def _toy_snapshot(ts=10, cur_tick=0):
    # one position [-20, 30) with L=100 and one [10, 50) with L=40
    ticks = {-20: TickInfo(100, 100, 7, 8, True), 30: TickInfo(140, -100 + 40 * 0 - 40 + 40 * 0, 1, 2, True),
             10: TickInfo(40, 40, 0, 0, True), 50: TickInfo(40, -40, 0, 0, True)}
    ticks[30] = TickInfo(100, -100, 0, 0, True)
    bm = {}
    for t in ticks:
        c = t // ts
        bm[c >> 8] = bm.get(c >> 8, 0) | (1 << (c & 255))
    bm.setdefault(0, 0)
    bm.setdefault(-1, 0)
    st = PoolState(100, 0, get_sqrt_ratio_at_tick(cur_tick), cur_tick, 100, 1000, 2000, 0)
    return FullSnapshot(st, bm, ticks)


def test_tickmap_from_snapshot_and_mint_burn_semantics():
    ts = 10
    snap = _toy_snapshot()
    tm = TickMap.from_snapshot(snap, ts)
    assert tm.liquidity_gross == {-20: 100, 30: 100, 10: 40, 50: 40}
    assert tm.liquidity_net[30] == -100 and tm.fee_growth_outside(-20) == (7, 8)
    # mint a fresh range [-40, 60) while current tick = 0: lower (<= tick) takes the global, upper starts at 0
    ev = MintEvent(101, 0, "0x", "0x", -40, 60, 25, 0, 0)
    tm.apply_mint(ev, 0, 1111, 2222)
    assert tm.fee_growth_outside(-40) == (1111, 2222) and tm.fee_growth_outside(60) == (0, 0)
    assert tm.liquidity_net[-40] == 25 and tm.liquidity_net[60] == -25
    for t in (-40, 60):
        c = t // ts
        assert tm.bitmap[c >> 8] >> (c & 255) & 1
    # overlapping on an existing tick: gross/net add up, fee growth outside untouched
    tm.apply_mint(MintEvent(101, 1, "0x", "0x", -20, 60, 5, 0, 0), 0, 5555, 6666)
    assert tm.liquidity_gross[-20] == 105 and tm.liquidity_net[-20] == 105 and tm.fee_growth_outside(-20) == (7, 8)
    assert tm.liquidity_gross[60] == 30 and tm.liquidity_net[60] == -30 and tm.fee_growth_outside(60) == (0, 0)
    # burn everything again -> ticks cleared, bits flipped off
    tm.apply_burn(BurnEvent(102, 0, "0x", "0x", -20, 60, 5, 0, 0), 0, 5555, 6666)
    tm.apply_burn(BurnEvent(102, 1, "0x", "0x", -40, 60, 25, 0, 0), 0, 5555, 6666)
    assert -40 not in tm.liquidity_gross and 60 not in tm.liquidity_net
    assert tm.bitmap == TickMap.from_snapshot(snap, ts).bitmap
    assert tm.liquidity_gross == {-20: 100, 30: 100, 10: 40, 50: 40}
    with pytest.raises(ValueError):                              # more than exists
        tm.apply_burn(BurnEvent(103, 0, "0x", "0x", 10, 50, 41, 0, 0), 0, 0, 0)


def test_tickmap_cross_wraps_uint256():
    tm = TickMap.from_snapshot(_toy_snapshot(), 10)
    assert tm.cross(-20, 10, 20) == 100
    assert tm.fee_growth_outside(-20) == (3, 12)
    assert tm.cross(-20, 2, 2) == 100                            # global < outside -> wraps modulo 2**256
    assert tm.fee_growth_outside(-20) == ((2 - 3) & M256, (2 - 12) & M256)
    tm.cross(-20, 2, 2)
    assert tm.fee_growth_outside(-20) == (3, 12)
