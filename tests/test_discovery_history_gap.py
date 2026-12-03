"""Scanner history gaps must not become successful-scan absence evidence."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
from types import ModuleType

import pytest

from lpbot.observe.config import load
from lpbot.observe.process import ObservationProcess
from lpbot.observe.selection import Selection
from lpbot.observe.state import append, read_lines
from lpbot.rotation import discovery as D
from lpbot.rotation.discovery_history import record_scan
from observation_fakes import make_cfg, scan
from test_discovery_features import NOW, POOL, OTHER_POOL, history, registry, row, samples

BASELINE = "0d9b662"
KEY = f"bsc:{POOL}"


def legacy_module(stem):
    try:
        source = subprocess.run(
            ["git", "show", f"{BASELINE}:src/lpbot/rotation/{stem}.py"],
            cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, text=True,
        ).stdout
    except subprocess.CalledProcessError:
        pytest.skip(f"historical git baseline {BASELINE} not present in clean open-source history")
    module = ModuleType(f"_histgap_baseline_{stem}")
    exec(compile(source, f"{BASELINE}/{stem}.py", "exec"), module.__dict__)
    return module


def gap_history():
    # One missed scan plus one minute of scheduling delay: 4h01m, not 4h.
    return [{**h, "ts": h["ts"] + (60 if h["ts"] == NOW - 7200 else 0)}
            for h in history() if h["ts"] != NOW - 14400]


def payload(histories, chain="bsc"):
    pools = list(histories)
    return D.build_discovery(chain, [row(p) for p in pools], histories,
                             [s for p in pools for s in samples(p)],
                             {p: registry(p)[p] for p in pools}, NOW)


def publish(out, data, chain="bsc", ts=NOW):
    out.mkdir(parents=True, exist_ok=True)
    (out / f"discovery_{chain}.json").write_text(json.dumps({**data, "scan_ts": ts}))
    return {"ts": ts, "chains": {chain: {}}}


def test_gap_record_preserves_all_existing_membership_state(tmp_path):
    cfg = make_cfg(tmp_path / "cfg")
    data = payload({POOL: gap_history()})
    assert data["history_complete"] is False
    assert data["history_coverage"]["history_max_gap_h"] == pytest.approx(4 + 1 / 60)
    assert data["top_steady"] == data["top_wash"] == []
    record, = record_scan(tmp_path, publish(tmp_path, data), cfg)
    assert record == {"schema": 1, "chain": "bsc", "scan_ts": NOW, "success": False,
                      "reason": "history_incomplete", "steady": [], "wash": []}
    selector = Selection(load(cfg))
    keys = (KEY, f"bsc:{OTHER_POOL}")
    selector.scan(scan(NOW - 21600, keys))
    selector.scan(scan(NOW - 14400, keys))
    selector.scan(scan(NOW - 7200, (KEY,)))
    before = deepcopy(selector.pools)
    assert before[KEY]["streak"] == 3 and before[keys[1]]["missing"] == 1
    assert selector.scan(record)
    assert selector.pools == before  # Includes missing, streak, and drop_qualified_ts.
    assert selector.failed_scans == {"bsc": 1}


def test_complete_chain_does_not_hide_new_pool_history_shortage(tmp_path):
    cfg = make_cfg(tmp_path / "cfg")
    data = payload({POOL: history(), OTHER_POOL: history()[-3:]})
    assert data["history_complete"] is True
    assert {r["key"] for r in data["top_steady"]} == {KEY}
    young = next(r for r in data["rows"] if r["pool"] == OTHER_POOL)
    assert "price_history_24h_incomplete" in young["reasons"]
    record, = record_scan(tmp_path, publish(tmp_path, data), cfg)
    assert record["success"] is True and record["reason"] is None
    assert {r["key"] for r in record["steady"]} == {KEY}


@pytest.mark.parametrize("histories,complete", [
    ({}, False),
    ({POOL: []}, False),
    ({POOL: history()[-3:]}, False),
    ({POOL: gap_history()}, False),
    ({POOL: [{**h, "ts": NOW - (22 * 3600 - 1) + i * (22 * 3600 - 1) / 12}
             for i, h in enumerate(history())]}, False),
    ({POOL: history()[::2]}, False),  # Seven points, even though the 4h gap is allowed.
    ({POOL: [h for h in history() if h["ts"] <= NOW - 4 * 3600]}, False),
    ({POOL: [h for h in history() if h["ts"] != NOW - 14400]}, True),  # Exactly 4h.
    ({POOL: history()}, True),
])
def test_scan_timeline_uses_existing_history_thresholds(tmp_path, histories, complete):
    cfg = make_cfg(tmp_path / "cfg")
    data = payload(histories)
    assert data["history_complete"] is complete
    record, = record_scan(tmp_path, publish(tmp_path, data), cfg)
    assert record["success"] is complete
    assert record["reason"] == (None if complete else "history_incomplete")
    if not histories:
        assert data["history_coverage"] == {"history_points_24h": 0, "history_span_h": None,
                                            "history_max_gap_h": None, "history_latest_age_h": None,
                                            "pool_count": 0, "complete_pool_count": 0}


def test_incomplete_pool_histories_cannot_be_stitched_into_complete_sampling():
    points = history()
    data = payload({POOL: points[::2], OTHER_POOL: points[1::2]})
    assert data["history_complete"] is False
    assert data["history_coverage"]["complete_pool_count"] == 0
    assert data["top_steady"] == data["top_wash"] == []
    stale = [h for h in points if h["ts"] <= NOW - 4 * 3600]
    stale += [{"ts": NOW - 86401, "sp": 1}]
    data = payload({POOL: stale})
    assert data["history_complete"] is False
    assert data["history_coverage"]["history_latest_age_h"] == 4


@pytest.mark.parametrize("histories", [{POOL: history()}, {POOL: history(), OTHER_POOL: history()[-3:]}])
def test_complete_scan_preserves_baseline_features_and_history_bytes(tmp_path, histories):
    old_d, old_h = legacy_module("discovery"), legacy_module("discovery_history")
    cfg = make_cfg(tmp_path / "cfg")
    data = payload(histories)
    baseline = old_d.build_discovery("bsc", [row(p) for p in histories], histories,
                                    [s for p in histories for s in samples(p)],
                                    {p: registry(p)[p] for p in histories}, NOW)
    assert {k: v for k, v in data.items() if k not in ("history_complete", "history_coverage")} == baseline
    old_out, new_out = tmp_path / "old", tmp_path / "new"
    old_h.record_scan(old_out, publish(old_out, baseline), cfg)
    record_scan(new_out, publish(new_out, data), cfg)
    assert (new_out / "discovery_history.jsonl").read_bytes() == (old_out / "discovery_history.jsonl").read_bytes()


def test_old_record_bytes_and_identity_survive_new_history_classification(tmp_path):
    cfg = make_cfg(tmp_path / "cfg")
    data = payload({POOL: gap_history()})
    result = publish(tmp_path, data)
    # The old writer counted this empty gap scan as successful.
    legacy_module("discovery_history").record_scan(tmp_path, result, cfg)
    path = tmp_path / "discovery_history.jsonl"
    original = path.read_bytes()
    assert read_lines(path)[0]["success"] is True
    assert record_scan(tmp_path, result, cfg) == []
    assert path.read_bytes() == original
    result = publish(tmp_path, data, ts=NOW + 7200)
    record, = record_scan(tmp_path, result, cfg)
    assert record["reason"] == "history_incomplete"
    assert path.read_bytes().startswith(original)
    current = path.read_bytes()
    # The identity stays immutable even if a rerun has since acquired more history.
    publish(tmp_path, payload({POOL: history()}), ts=NOW + 7200)
    assert record_scan(tmp_path, result, cfg) == []
    assert path.read_bytes() == current


def test_history_failure_is_per_chain(tmp_path):
    cfg = make_cfg(tmp_path / "cfg")
    publish(tmp_path, payload({POOL: gap_history()}))
    publish(tmp_path, payload({POOL: history()}, "robinhood"), "robinhood")
    result = {"ts": NOW, "chains": {"bsc": {}, "robinhood": {}}}
    records = record_scan(tmp_path, result, cfg)
    assert [(r["chain"], r["success"]) for r in records] == [("bsc", False), ("robinhood", True)]


def test_existing_process_journal_replay_keeps_selection_state(tmp_path):
    cfg_dir = make_cfg(tmp_path / "cfg")
    cfg = load(cfg_dir)
    selector = Selection(cfg)
    scans = [scan(NOW - 14400, (KEY,)), scan(NOW - 7200, (KEY,)), scan(NOW, ())]
    for record in scans:
        selector.scan(record)
    admitted = {"kind": "admit", "id": "existing", "pool": KEY, "retired_ts": None}
    selector.episodes["existing"] = dict(admitted)
    journal = tmp_path / "journal.jsonl"
    append(journal, {"kind": "settings", "config": cfg})
    for record in scans:
        append(journal, {"kind": "scan", "scan": record})
    append(journal, admitted)
    original = journal.read_bytes()
    process = ObservationProcess(tmp_path / "state", cfg_dir)
    for value in read_lines(journal):
        process._apply_selection(value)
    assert process.selection.__dict__ == selector.__dict__
    assert journal.read_bytes() == original
    assert not process.dir.exists()  # No process lock, store, or RPC is opened.


@pytest.mark.parametrize("chain", ["bsc", "robinhood"])
@pytest.mark.parametrize("missed_scan", [False, True])
def test_publish_checks_real_pool_histories_despite_batch_skew(tmp_path, monkeypatch, chain, missed_scan):
    from lpbot.rotation import onchain_scan as OS, onchain_universe as OU

    cfg_dir = make_cfg(tmp_path / "cfg")
    starts = [h["ts"] for h in (gap_history() if missed_scan else history())]
    # Three-minute batch skew would shrink a 4h01m gap to 3h58m in a raw union.
    histories = {p: [{"ts": ts + offset, "sp": 1 << 96} for ts in starts]
                 for p, offset in ((POOL, 0), (OTHER_POOL, 180))}
    for ts in starts[:-1]:
        append(tmp_path / "history.jsonl", {"ts": ts, "chains": {chain: {"snapshotted": 2}}})
    raw = D.build_discovery(chain, [], histories, [], {}, NOW + 180)
    assert raw["history_complete"] is (not missed_scan)
    monkeypatch.setattr(OU, "onchain_rows", lambda *args, **kwargs: [])
    OS._publish_discovery(chain, tmp_path, [], {p: {"hist": h} for p, h in histories.items()},
                          {}, {}, [], {}, OU.DEFAULTS, NOW, {}, None, {}, 1, None, {})
    data = json.loads((tmp_path / f"discovery_{chain}.json").read_text())
    assert "error_class" not in data
    assert data["history_complete"] is (not missed_scan)
    assert data["history_coverage"]["complete_pool_count"] == (0 if missed_scan else 2)
    if missed_scan:
        assert data["history_coverage"]["history_max_gap_h"] == pytest.approx(4 + 1 / 60)
    record, = record_scan(tmp_path, {"ts": NOW, "chains": {chain: {}}}, cfg_dir)
    assert record["success"] is (not missed_scan)


def test_one_complete_pool_proves_scan_usable_without_scan_metadata():
    data = D.build_discovery("bsc", [row()], {POOL: history()}, samples(), registry(), NOW)
    assert data["history_complete"] is True
    assert data["top_steady"][0]["key"] == KEY
    assert data["history_coverage"]["history_points_24h"] == 13
    assert data["history_coverage"]["complete_pool_count"] == 1


@pytest.mark.parametrize("chain", ["bsc", "robinhood"])
def test_r2_astra_changing_batch_composition_cannot_hide_gap(tmp_path, monkeypatch, chain):
    from lpbot.rotation import onchain_scan as OS, onchain_universe as OU

    cfg = make_cfg(tmp_path / "cfg")
    third = "0x" + "13" * 20
    a = gap_history()
    histories = {POOL: a, OTHER_POOL: [{**h, "ts": h["ts"] + 180} for h in a],
                 third: [{**h, "ts": h["ts"] + 30} for h in a[-2:]]}
    for h in a[:-1]:
        append(tmp_path / "history.jsonl", {"ts": h["ts"], "chains": {chain: {}}})
    for pool, h in histories.items():
        _, _, coverage, reasons = D._history_features(h, NOW + 180)
        assert reasons == ["price_history_24h_incomplete"]
        if pool != third:
            assert coverage["history_max_gap_h"] == pytest.approx(4 + 1 / 60)
        else:
            assert coverage["history_points_24h"] == 2
    monkeypatch.setattr(OU, "onchain_rows", lambda *args, **kwargs: [])
    OS._publish_discovery(chain, tmp_path, [], {p: {"hist": h} for p, h in histories.items()},
                          {}, {}, [], {}, OU.DEFAULTS, NOW, {}, None, {}, 1, None, {})
    data = json.loads((tmp_path / f"discovery_{chain}.json").read_text())
    assert data["history_complete"] is False
    record, = record_scan(tmp_path, {"ts": NOW, "chains": {chain: {}}}, cfg)
    assert record["success"] is False and record["reason"] == "history_incomplete"
    assert record["steady"] == record["wash"] == []
    key = f"{chain}:{POOL}"
    selector = Selection(load(cfg))
    for n in (3, 2, 1):
        selector.scan(scan(NOW - n * 7200, (key,), chain=chain))
    before = deepcopy(selector.pools)
    assert before[key]["missing"] == 0 and before[key]["streak"] == 3
    selector.scan(record)
    assert selector.pools == before


@pytest.mark.parametrize("primary_complete", [False, True])
def test_r2_extra_history_cannot_certify_main_sampling(tmp_path, monkeypatch, primary_complete):
    from lpbot.rotation import onchain_scan as OS, onchain_universe as OU

    cfg = make_cfg(tmp_path / "cfg")
    main = history() if primary_complete else gap_history()
    extra = OTHER_POOL
    extra_registry = registry(extra)
    (tmp_path / 'discovery_registry_bsc.json').write_text(json.dumps(extra_registry))
    (tmp_path / 'discovery_snapshots_bsc.json').write_text(json.dumps({
        extra: {'last_active': NOW, 'hist': history()}}))
    monkeypatch.setattr(OS, '_snapshot', lambda *args: {})
    monkeypatch.setattr(OU, 'onchain_rows', lambda *args, **kwargs: [row(extra)])
    OS._publish_discovery('bsc', tmp_path, [], {POOL: {'hist': main}}, {}, {}, samples(extra), {},
                          OU.DEFAULTS, NOW, {}, None, {}, 1, None, registry())
    data = json.loads((tmp_path / 'discovery_bsc.json').read_text())
    assert 'error_class' not in data
    assert data['top_steady'][0]['pool'] == extra  # The valid extra pool is still ranked.
    assert data['history_complete'] is primary_complete
    assert data['history_coverage']['pool_count'] == 1
    assert data['history_coverage']['complete_pool_count'] == int(primary_complete)
    record, = record_scan(tmp_path, {'ts': NOW, 'chains': {'bsc': {}}}, cfg)
    assert record['success'] is primary_complete
    if not primary_complete:
        assert record['reason'] == 'history_incomplete'
        assert record['steady'] == record['wash'] == []


def test_r2_primary_collection_cannot_be_replaced_by_extra_for_same_pool():
    data = D.build_discovery('bsc', [row()], {POOL: history()}, samples(), registry(), NOW,
                             primary_histories={POOL: gap_history()})
    assert data['top_steady'][0]['key'] == KEY
    assert data['history_complete'] is False
    assert data['history_coverage']['complete_pool_count'] == 0
