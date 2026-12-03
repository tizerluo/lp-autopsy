"""Evidence-gate regressions: new shadows may be additive; old money state may not change."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path


spec = importlib.util.spec_from_file_location("wide_replay", Path(__file__).parents[1] / "scripts" / "wide_replay.py")
wide = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wide)


def test_projection_keeps_old_books_marks_money_and_global_state():
    old = ("main", "pool", "primary", "dust")
    new = ("main", "pool", "k6", "dust")
    fp = {"books": {old: {"marks": [(1, 90.0)], "costs": [1.0]}, new: {"marks": [(1, 89.0)]}},
          "ledger": [(1, old, "open", {}), (1, new, "open", {})],
          "decisions": [{"key": old, "action": "open"}, {"key": new, "action": "open"}],
          "kill": ["slot_line"], "owner": {"halted": False}, "wide_trails": {new: {}},
          "management": {"lines": {"main": {"held": True}}, "trails": {old: {"oor_since": 3}, new: {}}}}
    saved = deepcopy(fp)
    actual = wide.legacy_fingerprint(fp)
    assert actual["books"] == {old: fp["books"][old]}
    assert actual["ledger"] == [fp["ledger"][0]]
    assert actual["decisions"] == [fp["decisions"][0]]
    assert actual["kill"] == fp["kill"] and actual["owner"] == fp["owner"]
    assert actual["management"]["lines"] == fp["management"]["lines"]
    assert actual["management"]["trails"] == {old: {"oor_since": 3}}
    assert "wide_trails" not in actual
    assert fp == saved


def test_report_projection_rejects_changed_old_aggregate():
    old = {"arms": {"primary": {"dust": 90}}, "n_rejected": 1, "pa1": {"pass": False}}
    new = deepcopy(old)
    new["arms"].update(k6={"dust": 91}, k10={"dust": 92})
    new["wide_shadow"] = {"k6": {"enabled_at": None}}
    assert wide.legacy_report(new) == old
    new["n_rejected"] = 2
    assert wide.first_mismatch(old, wide.legacy_report(new))["path"] == "$.n_rejected"


def test_target_trace_detects_same_id_mark_only_change(tmp_path):
    left, right = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    row = {"ts": 1, "target": {"id": "same-open", "paper": {"equity": 90.0}}, "risk": {"halted": False}}
    left.write_bytes(wide.encoded(row))
    row["target"]["paper"]["equity"] = 89.9
    right.write_bytes(wide.encoded(row))
    mismatch = wide.compare_file(left, right)
    assert mismatch["line"] == 1 and mismatch["path"] == "$.target.paper.equity"


def test_target_trace_detects_owner_only_hold_change(tmp_path):
    left, right = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    row = {"ts": 1, "target": {"id": "same-open"}, "risk": {"slot_lines": {"main": {"held": False}}}}
    left.write_bytes(wide.encoded(row))
    row["risk"]["slot_lines"]["main"]["held"] = True
    right.write_bytes(wide.encoded(row))
    assert wide.compare_file(left, right)["path"] == "$.risk.slot_lines.main.held"


def test_manifest_and_compare_preserve_exact_bigints_and_first_missing_row(tmp_path):
    value = {("main", "pool", "primary", "dust"): {"liquidity": 2 ** 160 + 1}}
    projected = json.loads(wide.encoded(value))
    assert next(iter(projected.values()))["liquidity"] == 2 ** 160 + 1
    old, new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old.write_bytes(wide.encoded({"id": 1}) + wide.encoded({"id": 2}))
    new.write_bytes(wide.encoded({"id": 1}))
    assert wide.compare_file(old, new)["line"] == 2
