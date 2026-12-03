"""UI-T3 review round 2: each review counterexample as a regression test."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lpbot.dashboard.loaders import ROOT, Store, tournament_v1
from lpbot.dashboard.server import STATIC
from .test_loaders import change

SENTINEL = "PRIVATE_SENTINEL_7f3a"


def write_alerts(paths, rows):
    paths.alerts.write_text("\n".join(json.dumps(row) for row in rows) + "\n")


# ---------- P1-1: the live range comes from live ticks, not from the paper slot on the same pool ----------

def test_p1_1_same_pool_different_ticks_is_not_in_sync(paths, store):
    """Review case: live [-32000, -31500), paper [-31400, -30950), current tick -31122 → live is OUT of range."""
    change(paths.live_status, lambda raw: raw["position"].update(tick_lower=-32000, tick_upper=-31500))
    change(paths.status, lambda raw: raw["slots"]["main"].update(tick=-31122))
    live = store.live()["data"]
    assert live["in_sync"] is False and live["sync_state"] == "range_mismatch"
    assert (live["range"]["tick_lower"], live["range"]["tick_upper"]) == (-32000, -31500)
    assert live["range"]["tick"] == -31122 and live["range"]["in_range"] is False
    # Prices follow the live ticks (paper decimals only), so they differ from the paper bounds.
    paper = json.loads(paths.status.read_text())["slots"]["main"]["position"]
    assert live["range"]["price_lower"] < paper["price_lower"]
    assert live["range"]["price_lower"] == pytest.approx(paper["price_lower"] * 1.0001 ** (-32000 + 31400))


def test_p1_1_matching_ticks_are_in_sync(store):
    live = store.live()["data"]
    assert live["in_sync"] is True and live["sync_state"] == "same"
    assert (live["range"]["tick_lower"], live["range"]["tick_upper"]) == (-31400, -30950)


def test_p1_1_missing_live_ticks_is_unknown_without_borrowed_range(paths, store):
    change(paths.live_status, lambda raw: [raw["position"].pop("tick_lower"), raw["position"].pop("tick_upper")])
    live = store.live()["data"]
    assert live["in_sync"] is None and live["sync_state"] == "unknown" and live["range"] is None


def test_p1_1_paper_position_missing_is_unknown(paths, store):
    change(paths.status, lambda raw: raw["slots"]["main"].update(position=None))
    live = store.live()["data"]
    assert live["in_sync"] is None and live["sync_state"] == "unknown"
    assert live["range"]["price_lower"] is None and live["range"]["tick_lower"] == -31400


@pytest.mark.parametrize("pool,broken,state", [("other:pool", None, "pool_mismatch"), (None, "mismatch", "broken")])
def test_p1_1_other_states(paths, store, pool, broken, state):
    def update(raw):
        raw["eval"]["broken"] = broken
        if pool:
            raw["position"]["pool"] = pool
    change(paths.live_status, update)
    live = store.live()["data"]
    assert live["in_sync"] is False and live["sync_state"] == state


# ---------- P2-1: counters never carry nested objects into text ----------

def test_p2_1_nested_counter_values_do_not_leak(paths, http_request):
    nested = {"wallet": 123, "book": {"tx_hashes": [SENTINEL]}, "budget_usd": 90}
    write_alerts(paths, [
        {"iso": "2026-10-22T22:00:00Z", "kind": "universe_scan", "rows": nested, "candidates": [SENTINEL], "added": True},
        {"iso": "2026-10-22T22:01:00Z", "kind": "replay_unmatched", "unmatched": {"x": SENTINEL}},
        {"iso": "2026-10-22T22:02:00Z", "kind": "pool_retired", "pool": "p", "window_h": {"x": SENTINEL}},
    ])
    status, _, body = http_request("/api/alerts")
    text = body.decode()
    assert status == 200 and SENTINEL not in text and "budget_usd" not in text and "wallet" not in text
    items = json.loads(text)["data"]["items"]
    scan = next(row for row in items if row["kind"] == "universe_scan")
    assert scan["body"] == "扫描 — 个池，— 个达到候选，新加入 — 个"


# ---------- P2-3: huge integers degrade instead of breaking the endpoint ----------

def test_p2_3_huge_integer_value_keeps_alerts_available(paths, http_request):
    raw = ('{"iso": "2026-10-22T22:00:00Z", "kind": "kill_event", "pool": "p", "trigger": "usd_stop", "level": "exit_slot", '
           '"value": 1' + "0" * 400 + ', "threshold": 90}\n')
    paths.alerts.write_text(raw)
    status, _, body = http_request("/api/alerts")
    data = json.loads(body)
    assert status == 200 and data["available"]
    row = data["data"]["items"][0]
    assert row["title"] and "—" in row["body"]


@pytest.mark.parametrize("value", [10 ** 400, 10 ** 307, -10 ** 400, float(10 ** 300)])
def test_p2_3_describe_and_decision_survive_large_numbers(value):
    from lpbot.dashboard.humanize import decision, describe
    for trigger in ("usd_stop", "drop_24h", "exit_quote_bps_no_remint", "gas_spike_x", "feed_stale_s", "slot_line"):
        assert describe({"kind": "kill_event", "trigger": trigger, "level": "exit_slot", "value": value, "threshold": value}, {})["title"]
    assert decision({"action": "hold", "ts": value})["iso"] is None


def test_p2_3_huge_last_decision_ts_keeps_slots_available(paths, store):
    change(paths.status, lambda raw: raw["slots"]["main"]["last_decision"].update(ts=10 ** 400))
    slots = store.slots()
    assert slots["available"] and slots["data"]["items"][0]["data"]["last_decision"]["iso"] is None


# ---------- C1: backup-pool events are downgraded; repeats fold ----------

def test_c1_backup_pool_downgraded_active_pool_kept(paths, store):
    write_alerts(paths, [
        # The active main pool is hit and switched out at the same second: it was active when it fired.
        {"ts": 1792700000, "iso": "2026-10-22T19:33:20Z", "kind": "kill_event", "pool": "bsc:old", "trigger": "drop_24h", "level": "exit_slot", "value": 0.3, "threshold": 0.25},
        {"ts": 1792700000, "iso": "2026-10-22T19:33:20Z", "kind": "slot_switch", "slot": "main", "prev": "bsc:old",
         "pool": "bsc:0x02eda8dbc97a0c9adfbbfab589430d76a7c7f5b6", "reason": "kill_exit"},
        {"ts": 1792701000, "iso": "2026-10-22T19:50:00Z", "kind": "kill_event", "pool": "bsc:backup", "trigger": "usd_stop", "level": "exit_slot", "value": 800, "threshold": 899.1},
        {"ts": 1792702000, "iso": "2026-10-22T20:06:40Z", "kind": "kill_event", "pool": "bsc:0x02eda8dbc97a0c9adfbbfab589430d76a7c7f5b6", "trigger": "liquidity_drop", "level": "no_remint", "value": 0.6, "threshold": 0.5},
    ])
    items = {row["pool"]: row for row in store.alerts()["data"]["items"] if row["kind"] == "kill_event"}
    assert items["bsc:old"]["role"] == "active" and items["bsc:old"]["severity"] == "danger"
    assert items["bsc:0x02eda8dbc97a0c9adfbbfab589430d76a7c7f5b6"]["role"] == "active"
    backup = items["bsc:backup"]
    assert backup["role"] == "backup" and backup["severity"] == "notice"
    assert backup["title"].startswith("备选池") and "已从候选里撤出（纸面）" in backup["body"]


def test_c1_repeats_fold_with_count_and_first_time(paths, store):
    rows = [{"iso": f"2026-10-22T{hour:02d}:00:00Z", "kind": "kill_event", "pool": "robinhood:x", "trigger": "drop_24h",
             "level": "exit_slot", "value": 0.3, "threshold": 0.25} for hour in (10, 12, 14, 16, 18, 20)]
    rows.append({"iso": "2026-10-22T21:00:00Z", "kind": "kill_event", "pool": "robinhood:x", "trigger": "drop_24h", "level": "none"})
    write_alerts(paths, rows)
    items = store.alerts()["data"]["items"]
    assert [(row["level"], row["count"]) for row in items] == [("none", 1), ("exit_slot", 6)]
    assert items[1]["iso"] == "2026-10-22T20:00:00Z" and items[1]["first_iso"] == "2026-10-22T10:00:00Z"


def test_c1_roles_unknown_without_status(paths, store):
    paths.status.unlink()
    items = store.alerts()["data"]["items"]
    assert items and all(row["role"] is None for row in items)


# ---------- C2: tournament format v1 ----------

def test_c2_repository_tournament_file_validates(paths, store):
    shutil.copyfile(ROOT / "fixtures/dashboard_data/tournament.json", paths.tournament)
    result = store.tournament()
    assert result["available"], result
    data = result["data"]["results"]
    assert data["schema"] == "lpbot-tournament/1"
    slots = {row["slot"]: row for row in data["slots"]}
    assert set(slots) == {"main", "satellite", "stock"}
    # UI-T8: data-file texts are bilingual {zh, en} and pass through unchanged.
    assert slots["satellite"]["adoption"] == {"status": "adopted", "label": "已采用", "since": "2026-10-23T04:40:00Z",
                                              "text": {"zh": "已采用：卫星槽从上面这个时间起按新规则运行",
                                                       "en": "Adopted: the Satellite slot runs on the new rule from the time above"}}
    assert slots["main"]["adoption"]["label"] == "已采用" and slots["main"]["adoption"]["since"] == "2026-11-04T14:00:00Z" and slots["stock"]["adoption"]["label"] == "维持现状"
    assert slots["main"]["control"]["total_usd"] == pytest.approx(-21.3)
    rec = slots["satellite"]["recommended"]
    assert rec["total_pct"] == 7.14 and rec["total_usd"] == pytest.approx(71.4) and rec["max_drawdown_pct"] == 13.56
    assert rec["note"]["zh"].startswith("比最佳那组（不设止损）少赚 0.22 个百分点")
    assert rec["note"]["en"].startswith("Made 0.22 percentage points less than the best group (no stop-loss)")


@pytest.mark.parametrize("mutate", [
    lambda raw: raw["slots"][0]["stability"].update(verdict="great"),
    lambda raw: raw["slots"][0]["control"].update(total_pct="1%"),
    lambda raw: raw.update(slots={}),
    lambda raw: raw.update(capital_usd=None),
    lambda raw: raw["slots"][0].update(notes=[{"x": 1}]),
])
def test_c2_malformed_v1_is_unavailable(paths, store, mutate):
    raw = json.loads((ROOT / "fixtures/dashboard_data/tournament.json").read_text())
    mutate(raw)
    paths.tournament.write_text(json.dumps(raw))
    result = store.tournament()
    assert not result["available"] and "数据不可用" in result["error"]


def test_c2_v1_drops_unknown_fields():
    raw = json.loads((ROOT / "fixtures/dashboard_data/tournament.json").read_text())
    raw["slots"][0]["secret"] = SENTINEL
    raw["extra"] = SENTINEL
    assert SENTINEL not in json.dumps(tournament_v1(raw))


# ---------- C3: decision priority ----------

def test_c3_priority_default_later_and_invalid(paths, store):
    raw = json.loads(paths.decisions.read_text())
    raw["items"][1]["priority"] = "later"
    raw["items"][3]["priority"] = "urgent!"
    paths.decisions.write_text(json.dumps(raw))
    result = store.decisions()
    priorities = {row["id"]: row["priority"] for row in result["data"]["items"]}
    assert priorities == {"N1": "now", "UI1": "later", "N2": "now", "D1": "now"}
    assert any("priority 无效" in warning for warning in result["warnings"])


# ---------- P3-1: touch targets ----------

def test_p3_1_segmented_buttons_meet_touch_height():
    css = (STATIC / "style.css").read_text()
    rule = re.search(r"\.segmented button \{([^}]*)\}", css).group(1)
    assert int(re.search(r"min-height:\s*(\d+)px", rule).group(1)) >= 44


# ---------- frontend logic (P1-2, P2-2, P2-4), run in Node when available ----------

NODE_SCRIPT = r"""
const model = await import(process.argv[1] + "/js/model.js");
const charts = await import(process.argv[1] + "/js/charts.js");
const out = {};
const down = { available: false, data: null, error: "数据不可用：缺少文件 status.json", warnings: [] };
out.bothDown = model.todo({ controls: down, decisions: down });
out.decisionsDown = model.todo({ controls: { available: true, data: { halted: false, held_slots: [], held_pools: [] } }, decisions: down });
out.allOk = model.todo({ controls: { available: true, data: { halted: false, held_slots: [], held_pools: [] } },
  decisions: { available: true, data: { items: [{ id: "A", kind: "k", title: "t", note: "n", owner_action: true, priority: "later" },
                                               { id: "B", kind: "k", title: "t2", note: "n", owner_action: true, priority: "now" }] } } });
const v = { fees: 126.197875, costs: 79.317843, net: -58.919408, hodl: -75.031151, total: -133.950559 };
const parts = model.breakdown(v);
out.equation = v.fees - v.costs + parts.range;
out.range = parts.range;
out.stepSum = parts.steps.filter((s) => !s.total).reduce((a, s) => a + s.value, 0);
out.unknownOutside = charts.rangeState({ tick_lower: 0, tick_upper: 100, tick: 200, in_range: null });
out.unknownNoTick = charts.rangeState({ tick_lower: 0, tick_upper: 100, tick: null, in_range: null });
out.fileSays = charts.rangeState({ tick_lower: 0, tick_upper: 100, tick: 50, in_range: false });
out.text = [charts.RANGE_TEXT[out.unknownOutside], charts.RANGE_TEXT[out.unknownNoTick]];
out.important = [model.isImportant({ severity: "notice", category: "risk", kind: "kill_event" }),
                 model.isImportant({ severity: "danger", category: "risk", kind: "kill_event" })];
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend logic checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", NODE_SCRIPT, "file://" + str(STATIC)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_p2_2_unavailable_sources_are_unknown_not_empty(frontend):
    assert frontend["bothDown"]["items"] == [] and len(frontend["bothDown"]["unknown"]) == 2
    assert [u["source"] for u in frontend["decisionsDown"]["unknown"]] == ["待决事项"]
    assert frontend["allOk"]["unknown"] == []


def test_c3_later_decisions_are_split(frontend):
    assert [item["title"] for item in frontend["allOk"]["items"]] == ["t2"]
    assert [item["title"] for item in frontend["allOk"]["later"]] == ["t"]


def test_p1_2_breakdown_equation_is_signed(frontend):
    # fees − costs + range P&L (signed) = net; the old text subtracted the already-negative term (+152.68 ≠ −58.92).
    assert frontend["range"] == pytest.approx(-105.79944)
    assert frontend["equation"] == pytest.approx(-58.919408)
    assert frontend["stepSum"] == pytest.approx(-133.950559)


def test_p2_4_unknown_range_is_never_in_range(frontend):
    assert frontend["unknownOutside"] is False and frontend["unknownNoTick"] is None and frontend["fileSays"] is False
    assert frontend["text"] == ["价格在区间外", "区间状态未知"]


def test_c1_backup_events_not_important(frontend):
    assert frontend["important"] == [False, True]


def test_p1_2_home_text_uses_signed_range_term():
    source = (STATIC / "js/pages/home.js").read_text()
    assert "− 区间损耗" not in source and "+ 区间损益" in source


def test_event_severity_class_does_not_reuse_global_notice_style():
    # `.notice` is the global warning-box style; a severity of "notice" must not pick it up.
    source = (STATIC / "js/pages/inbox.js").read_text()
    assert 'class: `event sev-${row.severity}`' in source
    css = (STATIC / "style.css").read_text()
    assert not re.search(r"\.event\.(danger|warn|notice|info)\b", css)
