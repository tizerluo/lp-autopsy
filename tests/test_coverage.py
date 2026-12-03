"""M4a C18: tick-map coverage extension. A pool registered with a +-9200-tick snapshot that pumps past the window replays
swaps through uncovered (unknown) ticks unmatched (C17: AGT +97%, 25 unmatched). The runner reads the missing words at
one block, journals them (kind=extend_cov) and the replayer merges them before the first event after that block."""
from __future__ import annotations

import json

import pytest

from lpbot.accounting import PoolReplayer, TickMap
from lpbot.paper.engine import PaperEngine
from lpbot.types import FullSnapshot, MintEvent, PoolMeta, PoolState, SwapEvent, TickInfo, TokenMeta
from lpbot.v3math import get_sqrt_ratio_at_tick

from test_wp8_ops import STEP_TIMES, BASE, Clock, alerts, make_runner  # noqa: F401 - shared offline fakes

SP = 10                              # tick spacing: one bitmap word = 2560 ticks
L0, L1 = 10 ** 18, 5 * 10 ** 17
META = PoolMeta("bsc", "0x" + "11" * 20, "pcs_v3", TokenMeta("0x" + "22" * 20, "A", 18),
                TokenMeta("0x" + "33" * 20, "B", 18), 500, SP, 0)


def _bits(ticks) -> dict[int, int]:
    bm: dict[int, int] = {}
    for t in ticks:
        c = t // SP
        bm[c >> 8] = bm.get(c >> 8, 0) | (1 << (c & 255))
    return bm


def _snap(words) -> FullSnapshot:
    """[-200, 200) with L0 around tick 0; `words` = the covered bitmap words."""
    ticks = {-200: TickInfo(L0, L0, 0, 0, True), 200: TickInfo(L0, -L0, 0, 0, True)}
    bm = {w: 0 for w in words} | _bits(ticks)
    st = PoolState(100, 0, get_sqrt_ratio_at_tick(0), 0, L0, 0, 0, 0)
    return FullSnapshot(st, bm, ticks)


@pytest.fixture(scope="module")
def run(smoke_run):
    return smoke_run


MINT = MintEvent(101, 0, "0x", "0x", 2600, 3000, L1, 0, 0)          # after the snapshot, in word 1


def _truth_swap() -> tuple[PoolReplayer, SwapEvent]:
    truth = PoolReplayer(META, _snap([-1, 0, 1]))
    truth.apply(MINT)
    r = truth.quote(False, 12 * 10 ** 15)                            # token1 in: tick 0 -> inside [2600, 3000)
    assert 2600 <= r.tick < 3000
    return truth, SwapEvent(102, 0, "0x", r.amount0, r.amount1, r.sqrt_price_x96, r.liquidity, r.tick)


def _word1(truth: PoolReplayer) -> tuple[dict, dict]:
    tm = truth.ticks
    ticks = {t: TickInfo(tm.liquidity_gross[t], tm.liquidity_net[t], *tm.fee_growth_outside(t), True)
             for t in (2600, 3000)}
    return {1: tm.bitmap[1]}, ticks


def test_edge_distance_and_extend_keep_replayed_words():
    tm = TickMap.from_snapshot(_snap([-1, 0]), SP)
    assert tm.edge_distance(0) == 2560 and tm.edge_distance(2000) == 560 and tm.edge_distance(-2000) == 560
    assert tm.edge_distance(2600) == 0                               # own word uncovered
    tm.liquidity_gross[-200] += 1                                    # replayed state of a covered word
    added = tm.extend({0: 0, 1: _bits([2600])[1]}, {2600: TickInfo(7, 7, 1, 2, True), 200: TickInfo(9, 9, 0, 0, True)})
    assert added == [1] and tm.covers(2600) and tm.edge_distance(2600) == 2560 + 2560 - 2600
    assert tm.liquidity_gross[2600] == 7 and tm.fee_growth_outside(2600) == (1, 2)
    assert tm.liquidity_gross[200] == L0 and tm.liquidity_gross[-200] == L0 + 1   # covered words untouched


def test_pump_past_the_window_is_unmatched_without_extension_and_exact_with_it():
    truth, swap = _truth_swap()
    truth.add_virtual("v", 2600, 2800, 10 ** 15)
    truth.apply(swap)

    narrow = PoolReplayer(META, _snap([-1, 0]))
    narrow.add_virtual("v", 2600, 2800, 10 ** 15)
    narrow.apply(MINT)
    narrow.apply(swap)
    assert narrow.n_unmatched == 1 and narrow.ticks.untracked_updates == 2
    assert narrow.virtual_fees("v") != truth.virtual_fees("v")

    ext = PoolReplayer(META, _snap([-1, 0]))
    ext.add_virtual("v", 2600, 2800, 10 ** 15)
    bm, tk = _word1(truth)
    assert ext.schedule_coverage(101, bm, tk)                        # read at the END of block 101 (after the mint)
    assert ext.coverage_pending
    ext.apply(MINT)                                                  # block 101 <= read block: still untracked ...
    assert ext.ticks.untracked_updates == 2 and not ext.ticks.covers(2600)
    ext.apply(swap)                                                  # ... merged before block 102: exact
    assert ext.n_unmatched == 0 and ext.coverage_log == [(101, [1])] and not ext.coverage_pending
    assert ext.virtual_fees("v") == truth.virtual_fees("v") and ext.virtual_fees("v")[1] > 0


def test_schedule_refuses_a_read_the_replay_already_passed():
    truth, swap = _truth_swap()
    rp = PoolReplayer(META, _snap([-1, 0]))
    rp.apply(MINT)
    rp.apply(swap)
    bm, tk = _word1(truth)
    assert not rp.schedule_coverage(101, bm, tk)                     # events after 101 were already applied
    assert rp.schedule_coverage(102, bm, tk) and not rp.schedule_coverage(102, bm, tk)   # one pending read at a time


def test_runner_journals_extension_alerts_and_rebuild_is_identical(run, tmp_path, monkeypatch):
    calls = []

    def needs(self, margin, *a):
        k = self.slot_pools[0]
        if self.ctx[k].rp.coverage_log or self.ctx[k].rp.coverage_pending:
            return {}
        return {k: [max(self.ctx[k].rp.ticks.covered_words) + 5]}

    monkeypatch.setattr(PaperEngine, "coverage_needs", needs)
    clock = Clock(BASE + 1290)
    rpcs: dict = {}
    r = make_runner(run, tmp_path, clock, rpcs=rpcs)

    def read(rpc, meta, words):
        calls.append((meta.address, words))
        head = rpc.head()
        st = PoolState(head, 0, 0, 0, 0, 0, 0, 0)
        return st, {w: 0 for w in words}, {}

    r.snapshotter.coverage_snapshot = read
    r.init()
    for t in STEP_TIMES:
        clock.t = t
        r.step()
    assert len(calls) == 1
    k = r.engine.slot_pools[0]
    j = [x for x in map(json.loads, (tmp_path / "journal.jsonl").read_text().splitlines()) if x.get("kind") == "extend_cov"]
    assert len(j) == 1 and j[0]["pool"] == k
    assert [a["pool"] for a in alerts(tmp_path) if a["kind"] == "coverage_extended"] == [k]
    rp = r.engine.ctx[k].rp
    assert rp.coverage_pending and not rp.coverage_log               # read at head: merged before the next event
    assert all(v["unmatched"] == 0 for v in r.engine.replay_health().values())
    assert not [a for a in alerts(tmp_path) if a["kind"] == "replay_unmatched"]
    fp = r.engine.fingerprint()
    r.close()
    r2 = make_runner(run, tmp_path, Clock(0))
    r2._open()
    eng = r2.build_engine()
    assert eng.fingerprint() == fp and eng.ctx[k].rp._pending_cov == rp._pending_cov
    r2.close()
