"""UI-T3 review round 3: counterexamples for equity fallback, malformed enums, device time zone, and empty states."""

import json
import re
import shutil
import subprocess

import pytest

from lpbot.dashboard.humanize import describe
from lpbot.dashboard.loaders import ROOT
from lpbot.dashboard.server import STATIC
from .test_loaders import change

RISK = {"ts": 1792706400, "iso": "2026-10-22T22:00:00Z", "kind": "kill_event", "pool": "bsc:risk",
        "trigger": "usd_stop", "level": "exit_slot", "value": 800, "threshold": 899.1}


def write_alerts(paths, rows):
    paths.alerts.write_text("\n".join(json.dumps(row) for row in rows) + "\n")


def alerts_over_http(http_request):
    status, _, body = http_request("/api/alerts")
    assert status == 200 and body, "the endpoint must always answer with an envelope"
    return json.loads(body)


# ---------- R2-P2-1: role sources are validated; bad input never breaks /api/alerts nor downgrades risk ----------

@pytest.mark.parametrize("main", [{"active_pool": {}}, {"active_pool": ["x"]}, {}, {"active_pool": 5}])
def test_r2_p2_1_bad_active_pool_keeps_alerts_and_severity(paths, http_request, main):
    change(paths.status, lambda raw: raw["slots"].update(main=main))
    write_alerts(paths, [RISK])
    data = alerts_over_http(http_request)
    assert data["available"]
    row = data["data"]["items"][0]
    # Unknown role: the risk event keeps its own severity instead of being treated as a backup pool.
    assert row["role"] is None and row["severity"] == "danger" and not row["title"].startswith("备选池")


def test_r2_p2_1_bad_slot_switch_row_does_not_break_other_events(paths, http_request):
    write_alerts(paths, [
        RISK,
        {"ts": 1792707000, "iso": "2026-10-22T22:10:00Z", "kind": "slot_switch", "slot": "main", "prev": "bsc:a", "pool": {}},
        {"ts": 1792707120, "iso": "2026-10-22T22:12:00Z", "kind": "kill_event", "pool": "bsc:newer", "trigger": "drop_24h",
         "level": "exit_slot", "value": 0.3, "threshold": 0.25},
    ])
    data = alerts_over_http(http_request)
    assert data["available"]
    items = {row["pool"]: row for row in data["data"]["items"] if row["kind"] == "kill_event"}
    # Newer than the bad switch: still judged (backup). Older: unknown, so not downgraded.
    assert items["bsc:newer"]["role"] == "backup"
    assert items["bsc:risk"]["role"] is None and items["bsc:risk"]["severity"] == "danger"


def test_r2_p2_1_bad_prev_type_stops_replay(paths, store):
    write_alerts(paths, [RISK, {"ts": 1792707000, "iso": "2026-10-22T22:10:00Z", "kind": "slot_switch", "slot": "main",
                                "prev": {"x": 1}, "pool": "bsc:b"}])
    risk = next(row for row in store.alerts()["data"]["items"] if row["kind"] == "kill_event")
    assert risk["role"] is None and risk["severity"] == "danger"


def test_r2_p2_1_bad_live_pool_type_is_ignored(paths, store):
    change(paths.live_status, lambda raw: raw["position"].update(pool={"x": 1}))
    write_alerts(paths, [RISK])
    assert store.alerts()["available"]


# ---------- R2-P2-2: tournament enum fields must be strings first ----------

@pytest.mark.parametrize("mutate", [
    lambda raw: raw["slots"][0]["stability"].update(verdict=[]),
    lambda raw: raw["slots"][0]["adoption"].update(status={}),
    lambda raw: raw["slots"][0]["stability"].update(verdict={"stable": 1}),
    lambda raw: raw["slots"][0].update(slot=[]),
])
def test_r2_p2_2_unhashable_enum_values_return_unavailable(paths, http_request, mutate):
    raw = json.loads((ROOT / "fixtures/dashboard_data/tournament.json").read_text())
    mutate(raw)
    paths.tournament.write_text(json.dumps(raw))
    status, _, body = http_request("/api/tournament")
    data = json.loads(body)
    assert status == 200 and data["available"] is False and "数据不可用" in data["error"]


def test_section_safety_net_turns_unexpected_errors_into_envelopes(store, monkeypatch):
    def boom(*args, **kwargs):
        raise TypeError("unhashable type: 'dict'")
    monkeypatch.setattr("lpbot.dashboard.loaders.tournament_v1", boom)
    shutil.copyfile(ROOT / "fixtures/dashboard_data/tournament.json", store.paths.tournament)
    result = store.tournament()
    assert result["available"] is False and "TypeError" in result["error"]


# ---------- C6: no fixed time zone anywhere; times in text come as ISO placeholders ----------

def test_c6_until_time_is_iso_placeholder_not_a_fixed_zone(store):
    stop = next(row for row in store.alerts()["data"]["items"] if row["trigger"] == "portfolio_week_loss_satellite_stop")
    assert "{until}" in stop["body"] and stop["times"] == {"until": "2026-10-26T00:00:00Z"}
    assert "北京" not in json.dumps(store.alerts(), ensure_ascii=False)


def test_c6_no_until_in_detail_means_no_placeholder():
    row = {"kind": "kill_event", "trigger": "portfolio_week_loss_satellite_stop", "level": "no_remint",
           "value": 0.09, "threshold": 0.08, "detail": "week loss 9%"}
    assert "{until}" not in describe(row, {})["body"]


def test_c6_sources_hold_no_fixed_zone():
    sources = [ROOT / "src/lpbot/dashboard/humanize.py", ROOT / "src/lpbot/dashboard/loaders.py", *(STATIC / "js").rglob("*.js"), STATIC / "app.js"]
    for path in sources:
        text = path.read_text()
        assert "北京" not in text and not re.search(r"\btimezone\(", text) and 'timeZone: "' not in text and "（UTC）" not in text, path
    assert "Z 起" not in (ROOT / "fixtures/dashboard_data/tournament.json").read_text()


# ---------- frontend (Node): slot equity label, placeholder filling ----------

NODE = r"""
const model = await import(process.argv[1] + "/js/model.js");
const ui = await import(process.argv[1] + "/js/ui.js");
console.log(JSON.stringify({
  slot: model.slotEquity({ slot_equity: 991.6695166940806, equity: 1019.7364330505205 }),
  fallback: model.slotEquity({ slot_equity: null, equity: 1019.7364330505205 }),
  none: model.slotEquity({ slot_equity: null, equity: null }),
  filled: ui.fillTimes("卫星槽暂停到 {until}", { until: "2026-10-26T00:00:00Z" }),
  expected: new Date("2026-10-26T00:00:00Z").toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }),
  missing: ui.fillTimes("到 {until}", {}),
}));
"""


@pytest.fixture(scope="module")
def frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend logic checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", NODE, "file://" + str(STATIC)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_r2_p1_1_missing_slot_equity_is_not_labelled_as_slot(frontend):
    # Review case: slot 991.67 vs pool 1019.74; with slot_equity null the pool figure must not be called slot equity.
    assert frontend["slot"]["label"] == "槽当前权益" and frontend["slot"]["value"] == pytest.approx(991.6695166940806)
    assert frontend["fallback"]["label"] == "当前池权益" and frontend["fallback"]["value"] == pytest.approx(1019.7364330505205)
    assert "槽权益未知" in frontend["fallback"]["note"]
    assert frontend["none"]["label"] == "槽权益未知" and frontend["none"]["value"] is None


def test_r2_p1_1_both_pages_use_the_shared_helper():
    # Since UI-T5 both pages go through slotShares(), which labels every row with slotEquity() (see test_ui5.py).
    for page in ("home.js", "positions.js"):
        source = (STATIC / "js/pages" / page).read_text()
        assert ("slotEquity(" in source or "slotShares(" in source) and "slot_equity ??" not in source and '"槽当前权益"' not in source, page
    assert "slotEquity(scale)" in (STATIC / "js/model.js").read_text()


def test_c6_placeholder_filled_in_device_time_zone(frontend):
    assert frontend["filled"] == f"卫星槽暂停到 {frontend['expected']}"
    assert frontend["missing"] == "到 —"
