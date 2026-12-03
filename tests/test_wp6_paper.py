"""WP6 tests: paper engine, ledger, switching, weekly report, PA2 reconciliation. Offline (fixtures + synthetic pools)."""
from __future__ import annotations

import functools
import importlib.util
import math
import random
import shutil
from datetime import datetime, timezone

import numpy as np
import pytest
import yaml

from lpbot import config, fixtures_io
from lpbot.accounting import PoolReplayer, TickMap, decode_events
from lpbot.feeds import Store
from lpbot.paper import (BookKey, FixtureSource, Ledger, PaperEngine, StoreSource, pa2_verdict,
                         reconcile_pa2, render_markdown, simulate_schedule, switch_decision, week_start_of,
                         weekly_report)
from lpbot.paper import engine as engine_mod
from lpbot.paper.ledger import window_stats
from lpbot.strategy import snap_range
from lpbot.types import BurnEvent, FullSnapshot, MintEvent, PoolMeta, PoolState, SwapEvent, TickInfo, TokenMeta
from lpbot.v3math import get_sqrt_ratio_at_tick, simulate_swap

RUNS = fixtures_io.live_runs()
RUN_IDS = [r.name for r in RUNS]
CFG = config.CONFIG_DIR
DAY = 86400


# ============================================================================= helpers
@functools.lru_cache(maxsize=None)
def _source(run_name: str) -> FixtureSource:
    return FixtureSource(next(r for r in RUNS if r.name == run_name))


def _check_every(src: FixtureSource) -> int:
    lo, hi = src.span()
    return max(30, (hi - lo) // 12)


@functools.lru_cache(maxsize=None)
def _engine(run_name: str) -> PaperEngine:
    """Fully run engine on a recorded run (READ-ONLY use: lru_cached)."""
    src = _source(run_name)
    eng = PaperEngine(CFG, src, check_every=_check_every(src))
    eng.run_until(src.span()[1])
    return eng


def _fresh_engine(run_name: str, **kw) -> PaperEngine:
    src = _source(run_name)
    kw.setdefault("check_every", _check_every(src))
    return PaperEngine(CFG, src, **kw)


# ============================================================================= sources
@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_fixture_source_basics(run):
    src = _source(run.name)
    cfg = config.load("chains")
    assert set(src.pools()) >= {str(p) for p in config.all_pools()}
    for pk in src.pools():
        snap = src.initial_snapshot(pk)
        evs = list(src.events_until(pk, 2 ** 40))
        assert all(e.block > snap.state.block and e.ts is not None for e in evs)
        assert [e.ts for e in evs] == sorted(e.ts for e in evs)                   # monotone interpolation
        assert [(e.block, e.log_index) for e in evs] == sorted((e.block, e.log_index) for e in evs)
        # raw Flash logs are included (they move feeGrowth), nothing is dropped
        assert len(evs) == len([e for e in decode_events(fixtures_io.raw_logs(run, *pk.split(":"))) if e.block > snap.state.block])
        if evs:
            mid = evs[len(evs) // 2]
            part = list(src.events_until(pk, mid.ts))
            assert part and all(e.ts <= mid.ts for e in part)
            rest = list(src.events_until(pk, 2 ** 40, after=(part[-1].block, part[-1].log_index)))
            assert part + rest == evs                                             # `after` is an incremental cursor
    ts0 = src.span()[0]
    chain_stables = cfg["bsc"]["stables"][0]
    assert src.usd("bsc", chain_stables, ts0) == 1.0
    assert 50 < src.usd("bsc", cfg["bsc"]["wrapped_native"], ts0) < 5000          # WBNB via the USDT/WBNB reference pool
    assert 200 < src.usd("robinhood", cfg["robinhood"]["wrapped_native"], ts0) < 50000   # WETH via WETH/USDG
    risky = src.meta("bsc:0x8768c8969e177575e37435b8295afa2dfb231c86").token1.address    # FXIon: priced via its USDT pool
    assert src.usd("bsc", risky, ts0) > 0


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_store_source_matches_fixture_source(run):
    fsrc = _source(run.name)
    chains = config.load("chains")
    store = Store(":memory:")
    metas = fixtures_io.metas(run)
    for key, m in metas.items():
        store.insert_logs(m.chain, m.address, fixtures_io.raw_logs(run, m.chain, m.address))
        for snap in fixtures_io.full_snapshots(run, m.chain, m.address):
            store.insert_state(m.chain, m.address, snap.state)
        for st in fixtures_io.checkpoints(run, m.chain, m.address):
            store.insert_state(m.chain, m.address, st)
    snaps = {k: fixtures_io.full_snapshots(run, m.chain, m.address)[0] for k, m in metas.items()}
    ssrc = StoreSource(store, lambda k: snaps[k], chains, metas)
    assert set(ssrc.pools()) == set(fsrc.pools())
    for pk in fsrc.pools():
        assert ssrc.meta(pk) == fsrc.meta(pk) and ssrc.initial_snapshot(pk) == fsrc.initial_snapshot(pk)
        a, b = list(fsrc.events_until(pk, 2 ** 40)), list(ssrc.events_until(pk, 2 ** 40))
        assert [(e.block, e.log_index, e.ts) for e in a] == [(e.block, e.log_index, e.ts) for e in b]
        if a:
            cut = a[len(a) // 2]
            tail = list(ssrc.events_until(pk, 2 ** 40, after=(cut.block, cut.log_index)))
            assert tail == b[b.index(next(e for e in b if (e.block, e.log_index) == (cut.block, cut.log_index))) + 1:]
            # time-bounded reads give exactly the events with ts <= cut and only scan logs up to the bound (the
            # unbounded scan made engine rebuilds quadratic: 428 s vs 3.6 s on 7.6 h of live history)
            assert list(ssrc.events_until(pk, cut.ts)) == [e for e in b if e.ts <= cut.ts]
            seen = []
            orig = store.raw_logs
            store.raw_logs = lambda *a, **k: seen.append(a) or orig(*a, **k)
            list(ssrc.events_until(pk, cut.ts))
            store.raw_logs = orig
            bound = seen[-1][3] if len(seen[-1]) > 3 else None
            assert bound is None or bound >= max(e.block for e in b if e.ts <= cut.ts)
            assert bound is not None or cut.ts >= max(e.ts for e in b)
    ts = fsrc.span()[1]
    for ch in ("bsc", "robinhood"):
        for tok in (chains[ch]["stables"][0], chains[ch]["wrapped_native"]):
            assert ssrc.usd(ch, tok, ts) == pytest.approx(fsrc.usd(ch, tok, ts), rel=2e-3)
    # the engine runs unchanged on the store-backed source and takes the same decisions
    ce = _check_every(fsrc)
    ef = PaperEngine(CFG, fsrc, check_every=ce)
    es = PaperEngine(CFG, ssrc, check_every=ce)
    ef.run_until(ts)
    es.run_until(ts)
    for k, b in ef.ledger.books.items():
        assert es.ledger.books[k].range_history == b.range_history
        # position sizes differ slightly (USD of the wrapped native: checkpoint-step vs swap-step price) -> fees ~equal
        assert es.ledger.books[k].fees_raw0 == pytest.approx(b.fees_raw0, rel=2e-3, abs=1)
        assert es.ledger.books[k].fees_raw1 == pytest.approx(b.fees_raw1, rel=2e-3, abs=1)


# ============================================================================= ledger conservation
@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_ledger_open_close_conserves_capital_minus_costs(run):
    eng = _fresh_engine(run.name)
    checked = 0
    for pool in eng.slot_pools:
        ctx = eng.ctx[pool]
        u = eng.u_pair(pool, eng.start_ts)
        led = Ledger(gas_usd=0.10, kill_extra_bps=50.0)
        book = led.add_book(BookKey("s", pool, "a", "x"), 1000.0)
        tl, tu = snap_range(ctx.rp.tick, 0.02, ctx.meta.tick_spacing)
        led.open_initial(book, ctx, eng.start_ts, tl, tu, *u)
        m0 = led.valuation(book, ctx, eng.start_ts, *u)
        assert m0.equity == pytest.approx(1000.0, rel=1e-9) and m0.hodl == pytest.approx(1000.0, rel=1e-9)
        assert led.valuation(book, ctx, eng.start_ts, *u).equity - m0.hodl == pytest.approx(0.0, abs=1e-6)
        ex = led.exit(book, ctx, eng.start_ts, *u, trigger="test")
        m1 = led.valuation(book, ctx, eng.start_ts, *u)
        costs = book.swap_cost + book.gas + book.kill_cost
        assert m1.equity == pytest.approx(1000.0 - costs, rel=1e-9, abs=1e-9)    # capital - costs
        assert book.gas == pytest.approx(0.10) and book.kill_cost >= 0.0
        assert book.state == "idle" and ctx.rp._virtual.keys().isdisjoint({book.pos_id})
        # idle proceeds are valued at the quote token: all risky tokens that could be sold are gone
        ri = 1 - ctx.quote_idx
        # (a leg that cannot be fully filled is never half-sold: it is recorded as unsold and no swap cost is claimed)
        assert ((book.loose0, book.loose1)[ri] == 0 and ex.data["unsold"] is None) or (
            ex.data["swap"] is None and ex.data["unsold"]["amount"] == (book.loose0, book.loose1)[ri])
        checked += 1
    assert checked == len(eng.slot_pools)


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_remint_equity_change_is_swap_cost_plus_gas(run):
    eng = _fresh_engine(run.name)
    n = 0
    for pool in eng.slot_pools:
        ctx = eng.ctx[pool]
        u = eng.u_pair(pool, eng.start_ts)
        led = Ledger(gas_usd=0.10)
        led.slippage_cap_bps = 1e9
        book = led.add_book(BookKey("s", pool, "a", "x"), 1000.0)
        s = ctx.meta.tick_spacing
        tl, tu = snap_range(ctx.rp.tick, 0.02, s)
        led.open_initial(book, ctx, eng.start_ts, tl, tu, *u)
        before = led.valuation(book, ctx, eng.start_ts, *u).equity
        e = led.deploy(book, ctx, eng.start_ts, tl + 3 * s, tu + 7 * s, *u)       # shift the range -> a real swap leg
        assert e.kind == "remint"
        after = led.valuation(book, ctx, eng.start_ts, *u).equity
        assert before - after == pytest.approx(book.swap_cost + book.gas, rel=1e-6, abs=1e-6)
        assert book.n_remint == 1 and book.range_history[-1][1:] == (tl + 3 * s, tu + 7 * s)
        n += e.data["swap"] is not None
    assert n > 0
    # a swap leg above the slippage cap is REJECTED and leaves the book untouched
    pool = eng.slot_pools[0]
    ctx = eng.ctx[pool]
    u = eng.u_pair(pool, eng.start_ts)
    led = Ledger(gas_usd=0.10, slippage_cap_bps=1e-9)
    book = led.add_book(BookKey("s", pool, "a", "x"), 1000.0)
    tl, tu = snap_range(ctx.rp.tick, 0.02, ctx.meta.tick_spacing)
    led.open_initial(book, ctx, eng.start_ts, tl, tu, *u)
    pos_before = (book.position.tick_lower, book.position.tick_upper, book.position.liquidity)
    e = led.deploy(book, ctx, eng.start_ts, tl + 30 * ctx.meta.tick_spacing, tu + 70 * ctx.meta.tick_spacing, *u)
    assert e.kind == "remint_rejected" and book.n_rejected == 1 and book.gas == 0.0
    assert pos_before == (book.position.tick_lower, book.position.tick_upper, book.position.liquidity)
    ctx.rp.remove_virtual(book.pos_id)


def test_partial_fill_at_the_price_boundary_is_unquotable_in_both_directions():
    """External review of 5db1aca: an exit / rebalance quote that runs into the price boundary consumes only part of the
    input. It used to be booked as a full exit (cost of the filled part only, e.g. 1.8bp, the rest silently left over as
    'idle'). Now the leg must consume ALL of the amount; otherwise exit_cost_bps is the fail-safe UNQUOTABLE_EXIT_BPS,
    exit() swaps nothing and records the unsold amount, a remint is rejected and a switch into / out of it is blocked."""
    from lpbot.paper.ledger import UNQUOTABLE_EXIT_BPS, _quote_leg
    run = next(r for r in RUNS if r.name == "smoke_20261014_1650")
    eng = _fresh_engine(run.name)
    huge = 10 ** 45                                       # far beyond what any fixture pool can absorb
    seen, switch_checked = set(), 0
    for pool in eng.slot_pools:
        ctx = eng.ctx[pool]
        if ctx.quote_idx is None:
            continue
        ri = 1 - ctx.quote_idx
        z = ri == 0
        if z in seen:
            continue
        u = eng.u_pair(pool, eng.start_ts)
        led = Ledger(gas_usd=0.10, kill_extra_bps=50.0)
        book = led.add_book(BookKey("s", pool, "a", "x"), 1000.0)
        tl, tu = snap_range(ctx.rp.tick, 0.02, ctx.meta.tick_spacing)
        led.open_initial(book, ctx, eng.start_ts, tl, tu, *u)
        normal = led.exit_cost_bps(book, ctx, *u)
        assert normal is not None and 0 <= normal < 1000                     # a $1000 book fills completely
        a = list(ctx.rp.position_amounts(book.pos_id))
        if ri == 0:
            book.loose0 += huge
        else:
            book.loose1 += huge
        amount = a[ri] + (book.loose0, book.loose1)[ri]
        res = ctx.rp.quote(z, amount)                                        # the precondition: a real price-boundary fill
        consumed = res.amount0 if z else res.amount1
        assert 0 < consumed < amount
        assert _quote_leg(ctx, z, amount) is None
        assert _quote_leg(ctx, z, consumed) is not None                     # the part that fits is still quotable
        assert led.exit_cost_bps(book, ctx, *u) == UNQUOTABLE_EXIT_BPS
        # a remint of these holdings must sell ~half of them -> also a partial fill -> rejected, book untouched
        pos = (book.position.tick_lower, book.position.tick_upper, book.position.liquidity)
        e = led.deploy(book, ctx, eng.start_ts, tl, tu, *u)
        assert e.kind == "remint_rejected" and e.data["reason"] == "swap cannot be fully quoted"
        assert pos == (book.position.tick_lower, book.position.tick_upper, book.position.liquidity) and book.gas == 0
        # the switch cost of leaving this book is the whole holdings (+ gas), not the filled part
        other = next((p for p in eng.slot_pools if p != pool and eng.ctx[p].quote_idx is not None and
                     eng.ctx[p].meta.chain == ctx.meta.chain and
                     (eng.ctx[p].meta.token0, eng.ctx[p].meta.token1)[eng.ctx[p].quote_idx].address ==
                     (ctx.meta.token0, ctx.meta.token1)[ctx.quote_idx].address), None)
        if other is not None:
            value = led.holdings(book, ctx, *u)
            eng.ledger.books[book.key] = book
            bn = eng.ledger.add_book(BookKey("s", other, "a", "x"), 1000.0)
            assert eng._switch_cost(book, bn, u, eng.u_pair(other, eng.start_ts), eng.start_ts) >= value
            del eng.ledger.books[book.key], eng.ledger.books[bn.key]
            switch_checked += 1
        # exit: nothing swapped, no swap cost, the whole risky amount still in the book and reported as unsold
        ex = led.exit(book, ctx, eng.start_ts, *u, trigger="test")
        assert ex.data["swap"] is None and ex.data["swap_cost_usd"] == 0.0 and book.kill_cost == 0.0
        assert ex.data["unsold"] == {"token_idx": ri, "amount": amount, "reason": "risky leg cannot be fully quoted"}
        assert (book.loose0, book.loose1)[ri] == amount and book.state == "idle"
        seen.add(z)
    assert seen == {True, False} and switch_checked >= 1                    # both swap directions exercised


def test_entry_leg_that_cannot_be_fully_quoted_blocks_the_switch():
    """_switch_cost: an entry leg into the new pool that cannot be fully quoted costs the whole value (fail-safe), it no
    longer adds 0 (which made an unfillable pool look free to switch into)."""
    run = next(r for r in RUNS if r.name == "smoke_20261014_1650")
    eng = _fresh_engine(run.name)
    pools = [p for p in eng.slot_pools if eng.ctx[p].quote_idx == 1 and eng.ctx[p].meta.chain == "robinhood"]
    po, pn = pools[0], pools[1]
    co, cn = eng.ctx[po], eng.ctx[pn]
    uo, un = eng.u_pair(po, eng.start_ts), eng.u_pair(pn, eng.start_ts)
    bo = eng.ledger.add_book(BookKey("s", po, "a", "x"), 1000.0)
    bn = eng.ledger.add_book(BookKey("s", pn, "a", "x"), 1000.0)
    for b, c, u in ((bo, co, uo), (bn, cn, un)):
        tl, tu = snap_range(c.rp.tick, 0.02, c.meta.tick_spacing)
        eng.ledger.open_initial(b, c, eng.start_ts, tl, tu, *u)
    normal = eng._switch_cost(bo, bn, uo, un, eng.start_ts)
    assert 0 < normal < 0.1 * eng.ledger.holdings(bo, co, *uo)
    bo.loose1 += 10 ** 45                                 # quote-token holdings far beyond the new pool's depth
    value = eng.ledger.holdings(bo, co, *uo)
    assert eng._switch_cost(bo, bn, uo, un, eng.start_ts) >= value


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_equity_hodl_identities_at_every_mark(run):
    eng = _engine(run.name)
    n = 0
    for key, b in eng.ledger.books.items():
        if b.state == "pending":
            continue
        assert b.marks and b.marks[0].ts >= eng.start_ts
        assert b.marks[0].equity == pytest.approx(b.marks[0].hodl, rel=1e-9)         # open: equity == hodl == capital
        assert b.marks[0].equity == pytest.approx(b.capital, rel=1e-9)
        for m in b.marks:
            assert m.equity == pytest.approx(m.holdings + m.fees - m.gas, rel=1e-12, abs=1e-12)
            assert m.hodl == pytest.approx(b.deposit0 * m.u0 + b.deposit1 * m.u1, rel=1e-12, abs=1e-12)
            net = m.equity - m.hodl
            # net = fees - costs + (holdings + swap/kill costs - hodl): costs only ever reduce what the swaps left
            assert net == pytest.approx(m.fees - m.costs + (m.holdings + m.swap_cost + m.kill_cost - m.hodl),
                                        rel=1e-9, abs=1e-9)
            n += 1
        w = eng.window(key, eng.start_ts, eng.now)
        assert w["net"] == pytest.approx(w["total"] - w["hodl"], abs=1e-9)
        assert w["net_pct"] == pytest.approx(w["net"] / w["equity_a"] * 100)
    assert n > 0
    assert [t for t, _ in eng.equity_series(next(iter(eng.ledger.books)))] == sorted(
        t for t, _ in eng.equity_series(next(iter(eng.ledger.books))))


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_ledger_fees_equal_replayer_virtual_fees(run):
    eng = _engine(run.name)
    src = _source(run.name)
    saw_fee = False
    for key, b in eng.ledger.books.items():
        assert b.fee_mismatch == 0                                  # collected fees == accrued fees at every removal
        collected0 = sum(e.data.get("collected_fees0", 0) for e in eng.ledger.entries if e.key == key)
        collected1 = sum(e.data.get("collected_fees1", 0) for e in eng.ledger.entries if e.key == key)
        assert b.fees_raw0 == collected0 + b.pos_fee0 and b.fees_raw1 == collected1 + b.pos_fee1
        if b.pos_id is not None:                                    # live position: ledger == replayer, exactly
            assert (b.pos_fee0, b.pos_fee1) == eng.ctx[key.pool].rp.virtual_fees(b.pos_id)
        saw_fee |= b.fees_usd > 0
    assert saw_fee
    # independent replay: a fresh replayer with the same single position must accrue the same raw fees
    done = 0
    for key, b in eng.ledger.books.items():
        if b.n_open != 1 or b.n_remint or b.n_exit or b.state != "open":
            continue
        meta = src.meta(key.pool)
        rp = PoolReplayer(meta, src.initial_snapshot(key.pool))
        open_e = next(e for e in eng.ledger.entries if e.key == key and e.kind == "open")
        evs = list(src.events_until(key.pool, eng.now))
        for ev in (e for e in evs if e.ts <= open_e.ts):
            rp.apply(ev)
        rp.add_virtual("x", open_e.data["tick_lower"], open_e.data["tick_upper"], open_e.data["liquidity"])
        for ev in (e for e in evs if e.ts > open_e.ts):
            rp.apply(ev)
        assert rp.virtual_fees("x") == (b.fees_raw0, b.fees_raw1)
        done += 1
    assert done > 0


# ============================================================================= determinism / causality / sharing
class _Trunc:
    """Hides everything after T from the engine (events and nothing else)."""

    def __init__(self, src, T):
        self.src, self.T = src, T

    def pools(self):
        return self.src.pools()

    def meta(self, k):
        return self.src.meta(k)

    def initial_snapshot(self, k):
        return self.src.initial_snapshot(k)

    def events_until(self, k, ts, after=None):
        return self.src.events_until(k, min(ts, self.T), after)

    def usd(self, chain, token, ts):
        return self.src.usd(chain, token, min(ts, self.T))


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_no_lookahead_chunked_equals_single_and_future_is_invisible(run):
    src = _source(run.name)
    lo, hi = src.span()
    ce = _check_every(src)
    single = PaperEngine(CFG, src, check_every=ce)
    single.run_until(hi)
    chunked = PaperEngine(CFG, src, check_every=ce)
    rng = random.Random(7)
    t = single.start_ts
    while t < hi:
        t = min(hi, t + rng.randint(1, max(2, (hi - single.start_ts) // 5)))
        chunked.run_until(t)
    assert chunked.fingerprint() == single.fingerprint()
    # causality: cutting the future off the data changes nothing up to T
    T = single.start_ts + (hi - single.start_ts) // 2
    full = PaperEngine(CFG, src, check_every=ce)
    full.run_until(T)
    cut = PaperEngine(CFG, _Trunc(src, T), check_every=ce)
    cut.run_until(T)
    assert full.fingerprint() == cut.fingerprint()


def _twin_cfg(tmp_path):
    d = tmp_path / "cfg"
    shutil.copytree(CFG, d)
    st = yaml.safe_load(open(d / "strategy.yaml"))
    st["shadow"]["twin"] = {"k": st["primary"]["k"]}                    # identical to primary
    st.pop("slot_primary", None)            # per-slot primary overrides (C17) are primary-only by design: not a twin
    yaml.safe_dump(st, open(d / "strategy.yaml", "w"))
    return d


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_identical_arms_share_replayer_and_produce_identical_books(run, tmp_path):
    src = _source(run.name)
    eng = PaperEngine(_twin_cfg(tmp_path), src, arms=["primary", "twin", "strict"], check_every=_check_every(src))
    eng.run_until(src.span()[1])
    assert len(eng.ctx) == len(eng.tracked)                              # ONE replayer per pool
    killed = {e.slot for e in eng.kill_log if e.level.value == "exit_slot"}   # exited pools legitimately hold no position
    for pool in eng.slot_pools:
        open_books = [b for k, b in eng.ledger.books.items() if k.pool == pool and b.pos_id]
        assert len(eng.ctx[pool].rp._virtual) == len(open_books)          # all arms/scales are virtual positions of it
        assert (len(open_books) > 0) != (pool in killed)
    n = 0
    for k, b in eng.ledger.books.items():
        if k.arm != "primary":
            continue
        t = eng.ledger.books[BookKey(k.slot, k.pool, "twin", k.scale)]
        assert (t.marks, t.range_history, t.fees_raw0, t.fees_raw1, t.fees_usd, t.loose0, t.loose1, t.state) == \
               (b.marks, b.range_history, b.fees_raw0, b.fees_raw1, b.fees_usd, b.loose0, b.loose1, b.state)
        n += 1
    assert n > 0
    assert [(e.ts, e.kind, e.data) for e in eng.ledger.entries if e.key.arm == "primary"] == \
           [(e.ts, e.kind, e.data) for e in eng.ledger.entries if e.key.arm == "twin"]


def test_static_caps_and_dust_scale():
    eng = _fresh_engine(RUN_IDS[0])
    risk, targets = eng.risk_cfg["caps"], eng.targets_cfg
    for scale in ("k1000", "dust"):
        caps = {s: eng.capital.get((s, scale), 0.0) for s in eng.slot_by_name}
        port = sum(float((targets["dust_allocation_usd"] if scale == "dust" else {s: 1000 for s in caps})[s]) for s in caps)
        for s, c in caps.items():
            assert c <= min(risk["slot_share"][s], targets["slots"][s]["cap_share"]) * port + 1e-9
        rh = sum(c for s, c in caps.items() if eng.slot_by_name[s].active.chain == "robinhood")
        assert rh <= risk["chain_share"]["robinhood"] * port + 1e-9
    assert ("stock", "dust") not in eng.capital                          # dust_allocation_usd stock = 0 -> no dust book
    assert all(k.scale != "dust" or k.slot != "stock" for k in eng.ledger.books)


# ============================================================================= reference vs frozen possim
def _load_possim():
    spec = importlib.util.spec_from_file_location("possim_m1_frozen", config.FIXTURES_DIR / "m1" / "possim_m1_frozen.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _prep_m1(stem: str):
    """Rebuild possim's inputs like ../m1/lagsigma.py:prep() / lpscan.py (usd_converters, direction).

    USD conversion (documented): sp is float sqrtP of raw token1/token0, so P = sp**2. T1 = bsc FXIon/USDT is
    USDT(token0, 18 dec)/FXIon(token1): a stable on token0 -> u0 = 10**-dec0 USD per raw unit and u1 = u0 / P.
    (A stable on token1 would give u1 = 10**-dec1, u0 = u1 * P.) fee_usd = (in0*u0 + in1*u1) * fee_pips/1e6 where `fee`
    is the LP-side fee of the swap (pcs3: already net of the protocol share); in0/in1 are the positive swap inputs
    after fixing the sign convention (pool perspective if sign(a0) == -sign(dsp) for most moves)."""
    arrays, meta, _ = fixtures_io.m1_pool(stem)
    d = arrays
    stables = {"USDT", "USDC", "USDG"}
    P = d["sp"] ** 2
    s0, s1 = meta["token0"]["symbol"].upper(), meta["token1"]["symbol"].upper()
    if s0 in stables:
        u0 = np.full(len(P), 10.0 ** -meta["token0"]["decimals"])
        u1 = u0 / P
    else:
        assert s1 in stables
        u1 = np.full(len(P), 10.0 ** -meta["token1"]["decimals"])
        u0 = u1 * P
    a0, a1 = d["a0"], d["a1"]
    ds = np.diff(d["sp"], prepend=d["sp"][0])
    m = ds != 0
    corr = np.mean(np.sign(a0[m]) == -np.sign(ds[m])) if m.any() else 1.0
    if not corr > 0.5:
        a0, a1 = -a0, -a1
    in0, in1 = np.maximum(a0, 0), np.maximum(a1, 0)
    fee_usd = (in0 * u0 + in1 * u1) * d["fee"] / 1e6
    return d["ts"], d["sp"], fee_usd, d["liq"], u1, float(np.median(d["fee"])) / 1e6


def _possim_schedule(possim, ts, sp, width, period=86400.0, lazy_frac=None):
    """The ranges possim's own 'daily' mode would choose, as an explicit schedule (mirrors its trigger logic)."""
    w = (lambda i: width(i)) if callable(width) else (lambda i: width)
    lo, hi = possim._range(sp[0], w(0))
    sched = [(ts[0], lo, hi)]
    sa, sb, t_last = lo, hi, ts[0]
    for i in range(1, len(sp)):
        due = ts[i] - t_last >= period
        if due and lazy_frac is not None and sa <= sp[i] <= sb:
            centre = math.sqrt(sa * sb)
            if abs(math.log(sp[i] / centre)) <= lazy_frac * math.log(sb / centre):
                t_last, due = ts[i], False
        if due:
            sa, sb = possim._range(sp[i], w(i))
            sched.append((ts[i], sa, sb))
            t_last = ts[i]
    return sched


@pytest.mark.parametrize("variant", ["const", "callable", "lazy", "short_period"])
def test_reference_reproduces_frozen_possim(variant):
    possim = _load_possim()
    ts, sp, fee_usd, L, u1, tier = _prep_m1("bsc_0x8768c8969e")
    # possim only reads ts through comparisons; M1 timestamps repeat -> break ties identically for both simulators
    ts = ts + np.arange(len(ts)) * 1e-6
    kw = dict(width=0.011, period_s=86400.0, lazy_frac=None)
    if variant == "callable":
        kw["width"] = lambda i: 0.008 + 0.006 * math.sin(i / 3000.0)
    elif variant == "lazy":
        kw["lazy_frac"] = 0.5
    elif variant == "short_period":
        kw["period_s"] = 6 * 3600.0
    sched = _possim_schedule(possim, ts, sp, kw["width"], kw["period_s"], kw["lazy_frac"])
    assert len(sched) >= 4
    sim = possim.simulate(ts, sp, fee_usd, L, u1, 1000.0, kw["width"], "daily", tier, 0.10,
                          period_s=kw["period_s"], lazy_frac=kw["lazy_frac"])
    ref = simulate_schedule(ts, sp, fee_usd, L, u1, 1000.0, sched, tier, 0.10)
    assert sim["rebalances"] == ref["rebalances"] == len(sched) - 1
    for k in ("pnl", "fees", "costs", "in_range_share", "net_vs_hodl", "hodl_pnl", "divergence_ex_costs"):
        assert ref[k] == pytest.approx(sim[k], rel=1e-9, abs=1e-12), k
    assert sim["fees"] > 0 and sim["costs"] > 0


# ============================================================================= PA2 on recorded data
@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_pa2_engine_vs_reference_on_recorded_runs(run, capsys):
    eng = _engine(run.name)
    a, b = eng.start_ts, eng.now
    lines = []
    for arm in ("primary", "strict"):
        for scale in eng.scales:
            for slot in eng.slots:
                for pool in (slot.active, *slot.backups):
                    k = BookKey(slot.name, str(pool), arm, scale)
                    if k not in eng.ledger.books:
                        continue
                    r = reconcile_pa2(eng, [k], (a, b))
                    if not r["applicable"]:
                        continue
                    line = (f"PA2 {run.name} {arm:7} {scale:5} {slot.name:9} {str(pool)[:14]}..{str(pool)[-4:]} "
                            f"engine {r['engine_net']:+.5f} ref {r['reference_net']:+.5f} USD  ratio {r['ratio']:.3f} "
                            f"[{r['rule']}] {'PASS' if r['pass'] else 'FAIL'}")
                    if arm == "primary":
                        lines.append(line)
                    assert r["pass"], line
                    pb = r["per_book"][0]
                    # sanity only (PA2 is judged on net): exact tick-level fees vs the pro-rata approximation
                    assert pb["engine_fees"] == pytest.approx(pb["reference_fees"], rel=0.2, abs=0.01), line
                    assert pb["rebalances_engine"] == pb["rebalances_reference"]
    # portfolio level (the acceptance statement): every slot's active pool, per scale
    for scale in eng.scales:
        keys = [BookKey(s.name, str(s.active), "primary", scale) for s in eng.slots
                if BookKey(s.name, str(s.active), "primary", scale) in eng.ledger.books]
        r = reconcile_pa2(eng, keys, (a, b))
        if r["applicable"]:
            lines.append(f"PA2 {run.name} PORTFOLIO {scale:5} engine {r['engine_net']:+.5f} ref {r['reference_net']:+.5f} "
                         f"USD ratio {r['ratio']:.3f} [{r['rule']}] {'PASS' if r['pass'] else 'FAIL'}")
            assert r["pass"], lines[-1]
    assert lines
    with capsys.disabled():
        print("\n" + "\n".join(lines))


def test_pa2_verdict_rules():
    cap = 1000.0
    assert pa2_verdict(10.0, 7.0, cap)["pass"]                       # ratio 1.43
    assert not pa2_verdict(10.0, 6.0, cap)["pass"]                   # ratio 1.67
    assert not pa2_verdict(4.0, 10.0, cap)["pass"]                   # ratio 0.4
    assert pa2_verdict(7.0, 10.0, cap)["pass"]                       # ratio 0.7
    assert pa2_verdict(2.5, 5.0, cap)["rule"] == "absolute"          # |ref| = 0.5% < 0.6% -> absolute rule
    assert pa2_verdict(2.5, 5.0, cap)["pass"] is True                # |diff| = 0.25% <= 0.3%
    assert pa2_verdict(1.0, 5.0, cap)["pass"] is False               # |diff| = 0.4% > 0.3%
    assert pa2_verdict(-1.0, 1.0, cap)["pass"] is True               # sign flip, absolute 0.2%
    assert pa2_verdict(-10.0, 10.0, cap)["pass"] is False            # |ref| 1% -> ratio rule, negative ratio


# ============================================================================= switching rule
def test_switch_rule_hysteresis():
    S = switch_decision
    ok = {"B": True, "C": True}
    assert S([0.3, 0.2], {"B": [1.2, 1.5]}, ok) == "B"                         # both weeks >= 1, active < 0.5
    assert S([0.3, 0.2], {"B": [0.9, 2.0]}, ok) is None                        # one good week is not enough (hysteresis)
    assert S([0.3, 0.2], {"B": [2.0, 0.9]}, ok) is None
    assert S([0.3, 0.2], {"B": [None, 2.0]}, ok) is None                       # only one FULL week of history
    assert S([0.3, 0.2], {"B": [2.0]}, ok) is None
    assert S([0.3, 0.6], {"B": [3.0, 3.0]}, ok) is None                        # active's last week not < 0.5
    assert S([0.3, 0.5], {"B": [3.0, 3.0]}, ok) is None                        # boundary: 0.5 is not < 0.5
    assert S([0.8, 0.2], {"B": [1.5, 2.0]}, ok) is None                        # week1 must beat 2x active (1.6)
    assert S([0.8, 0.2], {"B": [1.7, 2.0]}, ok) == "B"
    assert S([-5.0, -2.0], {"B": [1.0, 1.0]}, ok) == "B"                       # negative active: floor of 1 %/wk
    assert S([0.3, 0.2], {"B": [1.0, 1.0]}, {"B": False}) is None              # (c) gates must pass
    assert S([0.3, 0.2], {"B": [1.0, 1.0], "C": [5.0, 5.0]}, ok) == "B"        # first qualifying backup in config order
    assert S([0.3, 0.2], {"B": [0.2, 1.0], "C": [5.0, 5.0]}, ok) == "C"
    assert S([0.3, None], {"B": [5.0, 5.0]}, ok) is None                       # active has no full last week
    assert S([None, 0.2], {"B": [5.0, 5.0]}, ok) == "B"                        # missing active week counts as 0


# ============================================================================= synthetic pools: kill / cooldown / re-entry
USDT = "0x55d398326f99059ff775485246999027b3197955"
T0 = int(datetime(2026, 10, 12, tzinfo=timezone.utc).timestamp())      # a Monday 00:00 UTC
STEP = 1800
PA, PB, PC = ("bsc:0x" + c * 40 for c in "abc")
SPACING, LO, HI, LIQ = 10, -60000, 60000, 2 * 10 ** 23       # ~$400k TVL: the 0.5 % in-range cap is >= $1000


def _synth_pool(addr_key: str, risky: str, seed: int, steps: int, crash_step: int | None, crash_amount: int = 0,
                liq0: int = LIQ, extras: tuple = (), pingpong: bool = False, t_start: int | None = None):
    chain, addr = addr_key.split(":")
    meta = PoolMeta("bsc", addr, "uni_v3", TokenMeta(USDT, "USDT", 18), TokenMeta(risky, "RSK", 18), 500, SPACING, 0)
    ticks = {LO: TickInfo(liq0, liq0, 0, 0, True), HI: TickInfo(liq0, -liq0, 0, 0, True)}
    bm: dict[int, int] = {}
    for t in ticks:
        c = t // SPACING
        bm[c >> 8] = bm.get(c >> 8, 0) | (1 << (c & 255))
    bm.setdefault(-1, 0)                                       # words around tick 0 are covered (extras mint there)
    bm.setdefault(0, 0)
    t0 = T0 if t_start is None else t_start
    st = PoolState(100, t0, get_sqrt_ratio_at_tick(0), 0, liq0, 0, 0, 0)
    snap = FullSnapshot(st, bm, ticks)
    tm = TickMap.from_snapshot(snap, SPACING)
    rng = random.Random(seed)
    sp, tick, liq, block = st.sqrt_price_x96, 0, liq0, 100
    events = []

    def do(z: bool, amt: int, ts: int):
        nonlocal sp, tick, liq, block
        r = simulate_swap(dex="uni_v3", sqrt_price_x96=sp, tick=tick, liquidity=liq, fee=500, fee_protocol=0,
                          tick_spacing=SPACING, bitmap=tm.bitmap, liquidity_net=tm.liquidity_net, zero_for_one=z,
                          amount_specified=amt)
        sp, tick, liq = r.sqrt_price_x96, r.tick, r.liquidity
        block += 1
        events.append(SwapEvent(block, 0, "0x00", r.amount0, r.amount1, sp, liq, tick, ts))
        return r

    def liq_event(kind: str, tl: int, tu: int, amount: int, ts: int):
        nonlocal liq, block
        block += 1
        if kind == "mint":
            ev = MintEvent(block, 0, "0x00", "0xlp", tl, tu, amount, 0, 0, ts)
            tm.apply_mint(ev, tick, 0, 0)
        else:
            ev = BurnEvent(block, 0, "0x00", "0xlp", tl, tu, amount, 0, 0, ts)
            tm.apply_burn(ev, tick, 0, 0)
        if tl <= tick < tu:
            liq += amount if kind == "mint" else -amount
        events.append(ev)

    ex = sorted(extras, key=lambda e: e[0])                     # (ts, kind, tick_lower, tick_upper, amount)
    for i in range(1, steps + 1):
        ts = t0 + i * STEP
        while ex and ex[0][0] <= ts:
            e = ex.pop(0)
            liq_event(e[1], e[2], e[3], e[4], e[0])
        z = rng.random() < 0.5
        r = do(z, int(rng.uniform(4e19, 1.6e20)), ts)
        if pingpong:                        # round trip: twice the fees, ~no price drift (no divergence)
            do(not z, -(r.amount1 if z else r.amount0), ts + 1)
        if crash_step is not None and i == crash_step:
            do(False, crash_amount, ts + 5)               # a big sell of the risky token: its USD price falls ~15 %
    return meta, snap, events


class SynthSource:
    def __init__(self, crash_step=3 * 48 + 10, steps=15 * 48, crash_amount=int(1.72e22), liq=LIQ, extras=None):
        self.p = {}
        for key, risky, seed, crash in ((PA, "0x" + "a1" * 20, 1, crash_step), (PB, "0x" + "b2" * 20, 2, None),
                                        (PC, "0x" + "c3" * 20, 3, None)):
            self.p[key] = _synth_pool(key, risky, seed, steps, crash, crash_amount, liq, tuple((extras or {}).get(key, ())))

    def pools(self):
        return list(self.p)

    def meta(self, k):
        return self.p[k][0]

    def initial_snapshot(self, k):
        return self.p[k][1]

    def events_until(self, k, ts, after=None):
        return iter([e for e in self.p[k][2] if e.ts <= ts and (after is None or (e.block, e.log_index) > after)])

    def usd(self, chain, token, ts):
        assert token.lower() == USDT
        return 1.0


def _synth_cfg(tmp_path, **targets_extra):
    d = tmp_path / "synth_cfg"
    shutil.copytree(CFG, d)
    yaml.safe_dump({"bsc": {"dex": "uni_v3", "wrapped_native": "0x" + "ee" * 20, "stables": [USDT]}},
                   open(d / "chains.yaml", "w"))
    yaml.safe_dump({"slots": {"main": {"cap_share": 0.6, "class": "stock", "active": PA, "backups": [PB]},
                              "stock": {"cap_share": 0.4, "class": "stock", "active": PC, "backups": []}},
                    "paper_notional_usd": 1000, "dust_allocation_usd": {"main": 100, "stock": 0}, **targets_extra},
                   open(d / "targets.yaml", "w"))
    return d


def _synth_engine(tmp_path, days=13, **kw):
    kw.setdefault("sigma_fallback", {PA: 0.007, PB: 0.007, PC: 0.007})
    eng = PaperEngine(_synth_cfg(tmp_path), SynthSource(), scales={"k1000": 1000}, arms=["primary", "k2"],
                      kill_every=3600, **kw)
    eng.run_until(T0 + days * DAY)
    return eng


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    return _synth_engine(tmp_path_factory.mktemp("synth"))


def test_synthetic_pools_replay_exactly(synth):
    for h in synth.replay_health().values():
        assert h["unmatched"] == 0 and h["matched"] > 600


def test_kill_exit_then_hold_proceeds_cooldown_and_reentry(synth):
    eng = synth
    ke = [e for e in eng.kill_log if e.level.value == "exit_slot"]
    assert {e.slot for e in ke} == {PA} and {e.trigger for e in ke} == {"drop_24h", "drop_from_7d_high"}   # crashed pool only
    ke.sort(key=lambda e: e.trigger)
    ke = [e for e in ke if e.trigger == "drop_24h"]
    crash_ts = T0 + (3 * 48 + 10) * STEP
    assert crash_ts <= ke[0].ts <= crash_ts + 3600                                  # detected at the next evaluation
    exits = [e for e in eng.ledger.entries if e.kind == "exit"]
    assert {e.key.pool for e in exits} == {PA} and {e.key.arm for e in exits} == {"primary", "k2"}
    ex = next(e for e in exits if e.key.arm == "primary")
    assert ex.data["trigger"] == "drop_24h" and ex.data["kill_extra_usd"] > 0     # +50 bp slippage accounted
    kp = BookKey("main", PA, "primary", "k1000")
    bk = eng.ledger.books[kp]
    # proceeds are held in the stable (token0 = USDT) between the exit and the re-entry
    re = [e for e in eng.ledger.entries if e.key == kp and e.kind == "reenter"]
    assert len(re) == 1
    held = [m for m in bk.marks if ex.ts < m.ts < re[0].ts]
    assert held and all(m.holdings > 0 and m.hodl > 0 for m in held)
    flat = {round(m.holdings, 6) for m in held}
    assert len(flat) == 1                                                           # idle stable: value does not move
    # cooldown (72 h) and the 7d-high trigger: no re-entry before both clear; decisions in between are "blocked"
    cooldown = eng.risk_cfg["cooldown_after_exit_s"]
    assert re[0].ts >= ex.ts + cooldown and re[0].ts >= crash_ts + 7 * DAY - 2 * 3600
    blocked = [d for d in eng.decisions if d["key"] == tuple(kp) and d["action"] == "blocked"]
    assert blocked and all(ex.ts <= d["ts"] < re[0].ts for d in blocked)
    assert bk.state == "open" and bk.n_exit == 1 and bk.n_open == 2
    assert re[0].data["swap_cost_usd"] > 0 and re[0].data["gas_usd"] == eng.ledger.gas_usd
    # costs of the whole episode are in the books: kill extra slippage and gas
    assert bk.kill_cost > 0 and bk.gas >= 2 * eng.ledger.gas_usd
    assert any(m.kill_cost > 0 for m in bk.marks)
    # the untouched pools never exited
    assert all(b.n_exit == 0 for k, b in eng.ledger.books.items() if k.pool != PA)


def test_immediate_slot_switch_after_kill_and_portfolio_counts_active_only(synth):
    eng = synth
    hist = [h for h in eng.slot_active_history if h["slot"] == "main"]
    assert [(h["pool"], h["reason"]) for h in hist] == [(PA, "T0"), (PB, "kill_exit")]
    sw = hist[1]
    ke = next(e for e in eng.kill_log if e.level.value == "exit_slot")
    assert sw["ts"] == ke.ts and sw["prev"] == PA and sw["costs"]["k1000"] > 0
    assert eng.active_pool("main") == PB and eng.active_pool("stock") == PC
    # slot window = A until the switch, then B, minus the switch cost; the portfolio is the sum over slots
    a, b = eng.start_ts, eng.now
    segs = eng.slot_segments("main", a, b)
    assert [p for _, _, p in segs] == [PA, PB] and segs[0][1] == segs[1][0] == sw["ts"]
    sl = eng.slot_window("main", "primary", "k1000", a, b)
    wa = eng.window(BookKey("main", PA, "primary", "k1000"), a, sw["ts"])
    wb = eng.window(BookKey("main", PB, "primary", "k1000"), sw["ts"], b)
    cost = sum(c for ts, c in eng.switch_costs[("main", "primary", "k1000")])
    assert sl["net"] == pytest.approx(wa["net"] + wb["net"] - cost, abs=1e-9)
    assert sl["pools"] == [PA, PB]
    pf = eng.portfolio_window("primary", "k1000", a, b)
    st = eng.slot_window("stock", "primary", "k1000", a, b)
    assert pf["net"] == pytest.approx(sl["net"] + st["net"], abs=1e-9)
    # a backup (shadow) is NOT part of the portfolio: A after the switch does not change the slot number
    wa_after = eng.window(BookKey("main", PA, "primary", "k1000"), sw["ts"], b)
    assert wa_after["net"] != 0.0 and sl["net"] == pytest.approx(wa["net"] + wb["net"] - cost, abs=1e-9)


def test_strategy_checks_run_at_00_utc_and_hourly_history_is_causal(synth):
    eng = synth
    assert {d["ts"] % DAY for d in eng.decisions} == {0}                   # default schedule: 00:00 UTC only (T0 is a midnight)
    assert sorted({d["ts"] for d in eng.decisions}) == [T0 + i * DAY for i in range(14)]
    # hourly pool-price history = last swap with ts <= the hour (never a later one), recomputed independently
    from lpbot.feeds.pricing import log_price
    src = SynthSource()
    evs = list(src.events_until(PB, 2 ** 40))
    assert eng.hourly[PB] and eng.hourly[PB][0][0] == T0
    for h, lp in eng.hourly[PB]:
        last = [e for e in evs if e.ts <= h]
        assert lp == log_price(last[-1].sqrt_price_x96 if last else src.initial_snapshot(PB).state.sqrt_price_x96)


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_check_every_override_spaces_checks(run):
    eng = _engine(run.name)
    ts = sorted({d["ts"] for d in eng.decisions})
    ce = _check_every(_source(run.name))
    assert ts[0] == eng.start_ts and all(b - a == ce for a, b in zip(ts, ts[1:]))


def test_dynamic_liquidity_cap_limits_position_size(tmp_path):
    # 0.5 % of the in-range liquidity value (2 x L x sqrtP x u1 = $40k here) = $200 < the $1000 notional
    eng = PaperEngine(_synth_cfg(tmp_path), SynthSource(liq=2 * 10 ** 22), scales={"k1000": 1000}, arms=["primary"],
                      kill_every=3600, sigma_fallback={PA: 0.007, PB: 0.007, PC: 0.007})
    eng.run_until(T0 + 3600)
    b = eng.ledger.books[BookKey("main", PA, "primary", "k1000")]
    assert b.capital == 1000.0 and b.marks[0].equity == pytest.approx(0.005 * 2 * 2e22 * 1e-18, rel=1e-6)


def test_weekly_report_complete_and_partial_weeks(synth):
    eng = synth
    rep1 = weekly_report(eng, T0)
    assert not rep1["partial"] and rep1["duration_h"] == pytest.approx(168.0)
    md = render_markdown(rep1)
    for needle in ("Complete week", "PA1", "PA2", "Kill events", "drop_24h", "Slot switches", "kill_exit", "cost %", "hodl %",
                   "total %", "primary", "k2", "k1000", "Footnote (annualized"):
        assert needle in md, needle
    assert "PARTIAL" not in md
    rep3 = weekly_report(eng, T0 + 14 * DAY)                       # engine ran 13 days: this week has not started
    assert rep3["partial"] and rep3["duration_h"] == 0.0 and "PARTIAL (0.0 h of 168 h)" in render_markdown(rep3)
    rep2 = weekly_report(eng, T0 + 7 * DAY)                        # days 7-13 of a 14-day week -> partial
    assert rep2["partial"] and "PARTIAL (144.0 h of 168 h)" in render_markdown(rep2)
    # week-1 numbers: slot main is A->B, k1000, percentages consistent with USD
    s = rep1["slots"]["main"]["scales"]["k1000"]
    assert s["pools"] == [PA, PB] and s["net_pct"] == pytest.approx(s["net"] / s["equity_a"] * 100)
    assert s["total_pct"] == pytest.approx(s["net_pct"] + s["hodl_pct"], abs=1e-9)          # total = net + hodl
    assert rep1["kill_exits"] and rep1["slot_switches"][0]["pool"] == PB
    assert "dust" not in rep1["portfolio"]                           # this synthetic config only has the k1000 scale
    p1 = rep1["pa1"]
    assert p1["scales"]["k1000"]["pass"] in (True, False) and p1["gate_scale"] == "k1000"


def test_pa2_on_synthetic_week_with_active_b(synth):
    eng = synth
    rep = weekly_report(eng, T0 + 7 * DAY)
    p2 = rep["pa2"]["scales"]["k1000"]
    assert p2["applicable"] and p2["pass"], p2
    keys = [BookKey("main", PB, "primary", "k1000"), BookKey("stock", PC, "primary", "k1000")]
    r = reconcile_pa2(eng, keys, T0 + 7 * DAY)
    assert r["applicable"] and r["pass"] and abs(r["engine_net"]) > 0.0
    # week 1 contains the exit -> the crashed book is reported as not modelled instead of silently compared
    r1 = reconcile_pa2(eng, [BookKey("main", PA, "primary", "k1000")], T0)
    assert not r1["applicable"] and "exit" in r1["per_book"][0]["why"]
    # a re-minting arm (k2 has real swap legs) still reconciles
    k2 = reconcile_pa2(eng, [BookKey("main", PB, "k2", "k1000")], T0 + 7 * DAY)
    assert k2["applicable"] and k2["pass"], k2


def test_synthetic_run_is_deterministic_and_chunk_invariant(tmp_path):
    a = _synth_engine(tmp_path / "a", days=9)
    cfg = _synth_cfg(tmp_path / "b")
    b = PaperEngine(cfg, SynthSource(), scales={"k1000": 1000}, arms=["primary", "k2"], kill_every=3600,
                    sigma_fallback={PA: 0.007, PB: 0.007, PC: 0.007})
    for d in (1.3, 2.7, 3.4, 3.41, 6.0, 9.0):
        b.run_until(T0 + int(d * DAY))
    assert a.fingerprint() == b.fingerprint()


def test_weekly_switch_plumbing_with_two_full_weeks(tmp_path, monkeypatch):
    calls = []

    def fake(active_nets, backup_nets, gates_ok, rule=None):
        calls.append((list(active_nets), {k: list(v) for k, v in backup_nets.items()}, dict(gates_ok)))
        return PA if len(calls) >= 2 and gates_ok.get(PA) else None

    monkeypatch.setattr(engine_mod, "switch_decision", fake)
    eng = _synth_engine(tmp_path, days=15)
    assert len(calls) == 2                                         # Mondays at day 7 and 14
    first, second = calls
    assert first[0][0] is None and first[0][1] is not None        # only the second week is fully observed on day 7
    assert all(v is not None for v in second[0]) and all(v is not None for v in second[1][PA])
    assert second[2][PA] is True                                  # A re-entered after its kill -> gates pass
    hist = [(h["pool"], h["reason"]) for h in eng.slot_active_history if h["slot"] == "main"]
    assert hist[-1] == (PA, "weekly") and eng.active_pool("main") == PA
    assert eng.switch_costs[("main", "primary", "k1000")][-1][1] > 0       # exit + entry legs + gas are charged


def test_halt_on_portfolio_drawdown_exits_everything(tmp_path):
    src = SynthSource(crash_step=2 * 48, crash_amount=int(1.72e22))
    # a single crashed slot: portfolio drawdown > 12 % -> HALT_ALL, no switch, nothing re-enters
    cfg = _synth_cfg(tmp_path)
    t = yaml.safe_load(open(cfg / "targets.yaml"))
    t["slots"] = {"main": t["slots"]["main"]}
    t["slots"]["main"]["backups"] = []
    yaml.safe_dump(t, open(cfg / "targets.yaml", "w"))
    eng = PaperEngine(cfg, src, scales={"k1000": 1000}, arms=["primary"], kill_every=3600,
                      sigma_fallback={PA: 0.007, PB: 0.007, PC: 0.007})
    eng.run_until(T0 + 10 * DAY)
    assert eng.ks.halted and any(e.trigger == "portfolio_drawdown_halt" for e in eng.kill_log)
    assert all(b.state == "idle" for b in eng.ledger.books.values())
    assert not any(e.kind in ("reenter", "open") and e.ts > eng.kill_log[0].ts for e in eng.ledger.entries)
    eng.reset_halt()
    assert not eng.ks.halted


# ============================================================================= recorded runs: report
@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_weekly_report_on_recorded_run_has_partial_label_pa1_pa2(run):
    eng = _engine(run.name)
    rep = weekly_report(eng, eng.start_ts)
    assert rep["partial"] and rep["duration_h"] < 168
    md = render_markdown(rep)
    assert "PARTIAL" in md and "NOT rescaled" in md
    assert "PA1" in md and "PA2" in md and "annualized" in md.split("Footnote")[-1]
    assert rep["pa2"]["pass"] in (True, None) and rep["pa1"]["pass"] in (True, False, None)
    assert set(rep["arms"]) == {"primary", "k0.5", "k2", "strict"}
    for sc in ("k1000", "dust"):
        pf = rep["portfolio"][sc]
        assert pf["net_pct"] == pytest.approx(pf["total_pct"] - pf["hodl_pct"], abs=1e-9)
        assert pf["fee_pct"] >= 0 and pf["cost_pct"] >= -1e-12


def test_week_start_is_monday_utc():
    from lpbot.risk import week_start_utc
    for ts in (T0, T0 + 3 * DAY + 12345, T0 + 7 * DAY - 1, 1792011296):
        ws = week_start_of(ts)
        assert ws == week_start_utc(ts)                                  # same convention as the kill switch
        assert datetime.fromtimestamp(ws, timezone.utc).weekday() == 0 and ws % DAY == 0 and ws <= ts < ws + 7 * DAY


def test_persist_writes_store_tables(tmp_path):
    eng = _engine(RUN_IDS[0])
    store = Store(":memory:")
    eng.persist(store)
    n = store.db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
    assert n == len(eng.ledger.entries) and store.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == len(eng.decisions)


def test_window_stats_units():
    from lpbot.paper.ledger import Mark
    a = Mark(0, 1000.0, 1000.0, 1000.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1)
    b = Mark(1, 1010.0, 990.0, 1000.0, 15.0, 3.0, 2.0, 0.0, 1.0, 1.0, 1.0, 1)
    s = window_stats(a, b)
    assert s["net"] == pytest.approx(20.0) and s["net_pct"] == pytest.approx(2.0) and s["hodl_pct"] == pytest.approx(-1.0)
    assert s["total_pct"] == pytest.approx(1.0) and s["fee_pct"] == pytest.approx(1.5) and s["cost_pct"] == pytest.approx(0.5)


# ============================================================================= owner consent + external observations
def _kw():
    return dict(scales={"k1000": 1000}, arms=["primary"], kill_every=3600,
                sigma_fallback={PA: 0.007, PB: 0.007, PC: 0.007})


@pytest.mark.parametrize("consented", [False, True])
def test_owner_consent_required_pool_is_never_chosen_unless_consented(tmp_path, consented):
    extra = {"owner_consent_required": [PB.upper().replace("0X", "0x")]}
    if consented:
        extra["owner_consented"] = [PB]
    eng = PaperEngine(_synth_cfg(tmp_path, **extra), SynthSource(), **_kw())
    eng.run_until(T0 + 13 * DAY)
    assert eng.can_be_active(PB) is consented and eng.can_be_active(PA) and eng.can_be_active(PC)
    # shadow tracking continues either way
    assert eng.ledger.books[BookKey("main", PB, "primary", "k1000")].state == "open"
    hist = [(h["pool"], h["reason"]) for h in eng.slot_active_history if h["slot"] == "main"]
    if consented:
        assert hist == [(PA, "T0"), (PB, "kill_exit")]            # immediate switch after the crash exit
    else:
        assert hist == [(PA, "T0")] and eng.active_pool("main") == PA   # PA stays active (exited, idle) -> no switch to PB


def test_owner_consent_blocks_weekly_switch_too(tmp_path, monkeypatch):
    seen = []

    def fake(active_nets, backup_nets, gates_ok, rule=None):
        seen.append(dict(gates_ok))
        return next((p for p, ok in gates_ok.items() if ok), None)

    monkeypatch.setattr(engine_mod, "switch_decision", fake)
    eng = PaperEngine(_synth_cfg(tmp_path, owner_consent_required=[PA]), SynthSource(crash_step=None), **_kw())
    # make PB the configured active so that PA (consent required) is the backup the weekly rule would like
    t = yaml.safe_load(open(eng.cfg_dir / "targets.yaml"))
    t["slots"]["main"].update(active=PB, backups=[PA])
    yaml.safe_dump(t, open(eng.cfg_dir / "targets.yaml", "w"))
    eng = PaperEngine(eng.cfg_dir, SynthSource(crash_step=None), **_kw())
    eng.run_until(T0 + 15 * DAY)
    assert seen and all(g[PA] is False for g in seen)
    assert eng.active_pool("main") == PB and len(eng.slot_active_history) == 2   # no switch happened (2 T0 rows)


def test_external_observations_paused_token_exits_slot_and_holds_until_owner_resume(tmp_path):
    eng = PaperEngine(_synth_cfg(tmp_path), SynthSource(crash_step=None), **_kw())
    eng.run_until(T0 + 2 * DAY)
    assert not [e for e in eng.kill_log if e.level.value == "exit_slot"]
    with pytest.raises(TypeError):
        eng.set_external_observations(PA, T0, bogus=1)
    eng.set_external_observations(PA, eng.now, paused=False, sell_tax=0.0, tvl=1e6, top10_pct=40.0,
                                  stable_prices={"usdt": 1.0}, gas_ratio=1.0)
    eng.run_until(T0 + 2 * DAY + 7200)
    assert not [e for e in eng.kill_log if e.level.value == "exit_slot"]      # healthy inputs change nothing
    eng.set_external_observations(PA, eng.now, paused=True)                   # persists until overwritten
    eng.run_until(eng.now + 3600)
    ev = [e for e in eng.kill_log if e.level.value == "exit_slot"]
    assert [(e.slot, e.trigger) for e in ev] == [(PA, "token_paused")]
    bk = eng.ledger.books[BookKey("main", PA, "primary", "k1000")]
    assert bk.state == "idle" and bk.n_exit == 1
    # the active pool exited -> immediate switch to the backup
    assert eng.active_pool("main") == PB
    # un-pausing alone does not release the slot: it is held until the owner resumes it (and the 72 h cooldown ends)
    eng.set_external_observations(PA, eng.now, paused=False)
    eng.run_until(T0 + 8 * DAY)
    assert eng.ks.level(PA, eng.now).value == "exit_slot" and bk.state == "idle" and bk.n_open == 1
    eng.resume_slot(PA)
    eng.run_until(T0 + 10 * DAY)
    assert bk.state == "open" and bk.n_open == 2
    # slot-level and chain-level series are accepted and used
    eng.set_external_observations(PB, eng.now, exit_cost_bps=900.0, rpc_price_disagreement=0.02)
    eng.run_until(eng.now + 3600)
    assert any(e.trigger == "exit_quote_bps_no_remint" for e in eng.kill_log)
    assert any(e.trigger == "rpc_price_disagreement" and e.level.value == "freeze" for e in eng.kill_log)
    eng.set_external_observations(PB, eng.now, feed_last_update=eng.now - 3600)          # stale feed -> freeze
    eng.run_until(eng.now + 3600)
    assert any(e.trigger == "feed_stale_s" and e.level.value == "freeze" for e in eng.kill_log)


# ============================================================================= liquidity_drop (replaces the single-burn rule)
LD = config.load("risk")["kill"]["liquidity_drop"]


def _liq_engine(tmp_path, extras, days, kill_every=300):
    kw = _kw()
    kw["kill_every"] = kill_every
    eng = PaperEngine(_synth_cfg(tmp_path), SynthSource(crash_step=None, extras={PA: extras}), **kw)
    eng.run_until(T0 + days * DAY)
    return eng


def _ld_events(eng):
    return [e for e in eng.kill_log if e.trigger == "liquidity_drop" and e.level.value == "exit_slot"]


def test_engine_liquidity_churn_and_jit_never_fire(tmp_path):
    ex = []
    for k in range(6, 6 * 24 * 6):                              # every 10 min from hour 1 to day 6
        t = T0 + k * 600
        ex += [(t, "mint", -50, 50, 2 * 10 ** 24), (t + 50, "burn", -50, 50, 2 * 10 ** 24)]      # 91 % of in-range L, 50 s
        if k % 5 == 0:                                          # same-tx JIT: mint+burn with the same timestamp
            ex += [(t + 300, "mint", -50, 50, 4 * 10 ** 24), (t + 300, "burn", -50, 50, 4 * 10 ** 24)]
    eng = _liq_engine(tmp_path, ex, days=7)
    assert not _ld_events(eng)
    assert not [e for e in eng.kill_log if e.level.value == "exit_slot"]
    assert eng.ledger.books[BookKey("main", PA, "primary", "k1000")].n_exit == 0
    # same-tx pairs collapsed (no sample), 50 s orders do appear as samples
    assert len(eng._liq[PA]) < 200 and all(b > 0 for _, b in eng._liq[PA])


def test_engine_real_pull_fires_after_hold_not_before(tmp_path):
    pull = T0 + 2 * DAY + 100
    eng = _liq_engine(tmp_path, [(pull, "burn", LO, HI, int(1.4e23))], days=3)      # 70 % of the liquidity, for good
    ev = _ld_events(eng)
    assert len(ev) == 1 and ev[0].level.value == "exit_slot" and ev[0].slot == PA
    assert pull + LD["hold_s"] <= ev[0].ts <= pull + LD["hold_s"] + 300           # not before hold_s, at the next evaluation
    assert ev[0].value == pytest.approx(0.7, abs=0.01)
    assert eng.ledger.books[BookKey("main", PA, "primary", "k1000")].state == "idle"
    assert eng.active_pool("main") == PB                                           # immediate switch to the backup


def test_engine_liquidity_recovery_within_hold_does_not_fire(tmp_path):
    pull = T0 + 2 * DAY + 100
    ex = [(pull, "burn", LO, HI, int(1.4e23)), (pull + LD["hold_s"] - 200, "mint", LO, HI, int(1.4e23))]
    eng = _liq_engine(tmp_path, ex, days=3)
    assert not _ld_events(eng) and eng.ledger.books[BookKey("main", PA, "primary", "k1000")].n_exit == 0


# Real liquidity-drop events in the recordings (verified on-chain): during a ~2 % BNB move
# (02:15-02:25 UTC 2026-10-15) the 50-tick market-maker walls of FXIon/WBNB were pulled and re-posted smaller; in-range L fell
# from 1.89e23 to 0.6-6e22 for > 15 min while TVL stayed ~$230k. The live runner fired the same kill at engine ts 1792031536.
# C4 (band depth +-2 %): the FXIon/WBNB thinning in rec_20261014_2059 (E1, single-tick L -55.8 %) was the market maker's
# wall migrating with a 2.2 % BNB move; depth within +-2 % of the price never halved, so it no longer fires. The positive
# control for a real pull lives in test_band_depth.py (engine-level, synthetic withdrawal of long-standing depth).
EXPECTED_LD_KILLS: dict[str, dict] = {}


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_recorded_runs_liquidity_drop_kills_match_onchain_truth(run):
    """Regression: SPCX range-order churn (39 % of in-range L, ~50 s), NVDA same-tx JIT (99 %) and the FXIon/WBNB wall
    migration (E1) are not liquidity pulls under the band-depth rule (C4)."""
    eng = _engine(run.name)
    exp = EXPECTED_LD_KILLS.get(run.name, {})
    ld = [e for e in eng.kill_log if e.trigger == "liquidity_drop"]
    assert sorted(e.slot for e in ld) == sorted(exp)
    for e in ld:
        lo, hi = exp[e.slot]
        assert lo <= e.ts <= hi and e.level.value == "exit_slot" and e.value > 0.5
    assert {e.slot for e in eng.kill_log if e.level.value == "exit_slot"} == set(exp)
    assert all(b.n_exit == 0 for k, b in eng.ledger.books.items() if k.pool not in exp)
    assert all(len(v) >= 1 for v in eng._liq.values())
