"""UI-T10: is the system watching (after E30, 10-25 ~20:30 → 10-26 ~13:55 UTC: a BSC feed outage stalled the paper
engine for ~23.7 hours (10-25 14:17Z → 10-26 13:59Z) while the runner process stayed up and the dashboard showed nothing wrong).

/api/health gives the paper program's lag behind now, each whitelisted chain's feed state and the follower's report
age, never the feed's error text. Home shows one quiet line when all is well; problems become to-do items (first in
the list, counted in the nav badge) in both languages, with the two new glossary terms beside them.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from http.client import HTTPResponse
from types import SimpleNamespace

import pytest

from .conftest import MemoryConnection
from lpbot.dashboard.loaders import Paths, Store
from lpbot.dashboard.server import CSP, make_handler
from .test_ui7 import MUST_EXPLAIN
from .test_ui8 import CJK, MUST_EXPLAIN_EN, build, run_node

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 23, 20, tzinfo=UTC)
T = int(NOW.timestamp())
# What lpbot keeps in errors.last: request URLs with tokens, contract addresses. None of it may reach the API.
RAW_ERROR = ("logs 0x34d0dc12aa: RpcError: POST https://bsc.rpc.hypersync.xyz/SECRET-TOKEN-123 failed after 5 tries: "
             "<HTTPError 403: 'Forbidden'> tx 0x" + "ab" * 32)
SECRETS = ("https://", "hypersync", "SECRET-TOKEN-123", "0x34d0dc12aa", "ab" * 32, "Forbidden", "RpcError")


def feed(age=20.0, stale=False, run=0, last=None, last_ts=None):
    return {"last_state_ts": T - 30, "last_state_block": 1, "last_poll_ok_age_s": age, "stale": stale, "polls": 100,
            "errors": {"total": 7025, "consecutive": run, "last": last, "last_ts": last_ts}, "reorgs": 0,
            "rpc_price_disagreement": 0.0}


# The four cases of the task, plus the runner itself gone quiet. Times are relative to NOW; status.json is written
# every 5 minutes, so a fresh snapshot is 60 s old and the engine ~100 s behind it.
CASES = {
    "normal": {"engine": 160, "snapshot": 60, "feeds": {"bsc": feed(), "robinhood": feed()}, "live": 300},
    # E30: the runner kept writing status.json, the engine stood still 23.7 hours, BSC had failed all along.
    "e30": {"engine": 85320, "snapshot": 60, "live": 300,
            "feeds": {"bsc": feed(age=85220.0, stale=True, run=4100, last=RAW_ERROR, last_ts=T - 70), "robinhood": feed()}},
    "chain_down": {"engine": 160, "snapshot": 60, "live": 300,
                   "feeds": {"bsc": feed(), "robinhood": feed(age=1900.0, stale=True, run=95, last=RAW_ERROR, last_ts=T - 65)}},
    "live_stale": {"engine": 160, "snapshot": 60, "feeds": {"bsc": feed(), "robinhood": feed()}, "live": 7200},
    "runner_quiet": {"engine": 7400, "snapshot": 7300, "feeds": {"bsc": feed(), "robinhood": feed()}, "live": 7300},
    # R3 review: each time alone stamped a day ahead of the clock. A future time is no evidence of being alive.
    "engine_future": {"engine": -86400, "snapshot": 60, "feeds": {"bsc": feed(), "robinhood": feed()}, "live": 300},
    "snapshot_future": {"engine": 160, "snapshot": -86400, "feeds": {"bsc": feed(), "robinhood": feed()}, "live": 300},
    "live_future": {"engine": 160, "snapshot": 60, "feeds": {"bsc": feed(), "robinhood": feed()}, "live": -86400},
}


def write_case(tmp, case, *, feeds=None, status_extra=None):
    spec = CASES[case]
    status = json.loads((tmp / "status.json").read_text())
    engine_at, snapshot_at = NOW - timedelta(seconds=spec["engine"]), NOW - timedelta(seconds=spec["snapshot"])
    status["engine"].update(ts=int(engine_at.timestamp()), iso=engine_at.isoformat().replace("+00:00", "Z"))
    status.update(generated_at=int(snapshot_at.timestamp()), generated_iso=snapshot_at.isoformat().replace("+00:00", "Z"))
    status["feeds"] = feeds if feeds is not None else spec["feeds"]
    status.update(status_extra or {})
    (tmp / "status.json").write_text(json.dumps(status))
    live = json.loads((tmp / "live_status.json").read_text())
    live["ts"] = T - spec["live"]
    (tmp / "live_status.json").write_text(json.dumps(live))


def store_for(tmp, case, **kwargs):
    tmp.mkdir(parents=True, exist_ok=True)
    build("fixtures", tmp=tmp)
    write_case(tmp, case, **kwargs)
    return Store(Paths(status=tmp / "status.json", alerts=tmp / "alerts.log", live_status=tmp / "live_status.json",
                       recon=tmp / "recon_daily.jsonl", books_dir=tmp, decisions=tmp / "decisions.json",
                       tournament=tmp / "tournament.json", portfolio_daily=tmp / "portfolio_daily.jsonl"), now=lambda: NOW)


ROUTES = ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls", "health", "observe", "oos")


def api(store):
    return {route: getattr(store, route)() for route in ROUTES}


def get(store, path):
    raw = f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode()
    connection = MemoryConnection(raw)
    make_handler(store)(connection, ("127.0.0.1", 12345), SimpleNamespace())
    response = HTTPResponse(MemoryConnection(connection.output.getvalue()), method="GET")
    response.begin()
    return response.status, response.read()


def states(health):
    d = health["data"]
    return d["overall"], d["engine"]["state"], {row["chain"]: row["state"] for row in d["chains"]}, d["live"]["state"]


# ---------- /api/health ----------

def test_normal(tmp_path):
    h = store_for(tmp_path, "normal").health()
    assert h["available"] and not h["warnings"]
    assert states(h) == ("ok", "ok", {"bsc": "ok", "robinhood": "ok"}, "ok")
    d = h["data"]
    assert d["engine"]["lag_seconds"] == 160 and d["engine"]["snapshot_age_seconds"] == 60 and d["engine"]["cause"] is None
    # The good poll's age was measured when the snapshot was written; the snapshot's own age is added.
    assert [row["ok_age_seconds"] for row in d["chains"]] == [80, 80]
    assert d["live"]["report_age_seconds"] == 300


def test_e30_engine_stopped_by_a_feed(tmp_path):
    d = store_for(tmp_path, "e30").health()["data"]
    assert states({"data": d}) == ("bad", "stopped", {"bsc": "down", "robinhood": "ok"}, "ok")
    assert d["engine"]["lag_seconds"] == 85320 and d["engine"]["cause"] == "feed"
    bsc = d["chains"][0]
    assert bsc == {"chain": "bsc", "state": "down", "ok_age_seconds": 85280, "consecutive_errors": 4100,
                   "last_error_iso": (NOW - timedelta(seconds=70)).isoformat().replace("+00:00", "Z")}


def test_one_chain_down_while_the_engine_keeps_up(tmp_path):
    assert states(store_for(tmp_path, "chain_down").health()) == ("bad", "ok", {"bsc": "ok", "robinhood": "down"}, "ok")


def test_follower_report_out_of_date(tmp_path):
    h = store_for(tmp_path, "live_stale").health()
    assert states(h) == ("warn", "ok", {"bsc": "ok", "robinhood": "ok"}, "stale")
    assert h["data"]["live"]["report_age_seconds"] == 7200


def test_runner_quiet_feeds_unknown_not_down(tmp_path):
    # status.json itself stopped: its feed figures say nothing about now; the engine row names the cause.
    d = store_for(tmp_path, "runner_quiet").health()["data"]
    assert states({"data": d}) == ("bad", "stopped", {"bsc": "unknown", "robinhood": "unknown"}, "stale")
    assert d["engine"]["cause"] == "snapshot"


@pytest.mark.parametrize("lag, state", [(900, "ok"), (901, "slow"), (1800, "slow"), (1801, "stopped")])
def test_engine_thresholds(tmp_path, lag, state):
    CASES["_lag"] = {**CASES["normal"], "engine": lag}
    try:
        assert store_for(tmp_path, "_lag").health()["data"]["engine"]["state"] == state
    finally:
        del CASES["_lag"]


@pytest.mark.parametrize("row, state", [
    (feed(age=20.0, run=4), "ok"), (feed(age=20.0, run=5), "slow"),
    (feed(age=1740.0), "ok"),                # 1740 + 60 s snapshot = 30 minutes exactly: not yet down
    (feed(age=1741.0), "down"),              # lpbot's stale flag missing, 30 minutes without a good poll
    (feed(age=20.0, stale=True), "down"),    # lpbot: no good poll for feed_stale_s
    (feed(age=None, run=3), "down"),         # never polled successfully since start, failing (the E30 restart case)
    (feed(age=None, run=0), "unknown"),
    (feed(age="20", run=True), "unknown"), ({"stale": "yes"}, "unknown"), ("broken", "unknown"),
])
def test_feed_states(tmp_path, row, state):
    d = store_for(tmp_path, "normal", feeds={"bsc": row}).health()["data"]
    assert d["chains"][0]["state"] == state


def test_feed_numbers_are_strict(tmp_path):
    row = feed(age=-5.0, run=2.5, last_ts="yesterday")
    d = store_for(tmp_path, "normal", feeds={"bsc": row}).health()["data"]["chains"][0]
    assert (d["ok_age_seconds"], d["consecutive_errors"], d["last_error_iso"]) == (None, None, None)


def test_only_whitelisted_chains(tmp_path):
    feeds = {"bsc": feed(), "evil<script>": feed(stale=True), "https://x.example": feed()}
    d = store_for(tmp_path, "normal", feeds=feeds).health()["data"]
    assert [row["chain"] for row in d["chains"]] == ["bsc"] and d["overall"] == "ok"


def test_feeds_missing_or_malformed(tmp_path):
    h = store_for(tmp_path, "normal", feeds="nope").health()
    assert h["available"] and h["data"]["chains"] == [] and h["data"]["overall"] == "warn" and h["warnings"]


def test_status_unreadable_is_unavailable(tmp_path):
    store = store_for(tmp_path, "normal")
    (tmp_path / "status.json").write_text("{")
    assert store.health()["available"] is False


def test_live_status_missing_is_unknown_not_a_failure(tmp_path):
    store = store_for(tmp_path, "normal")
    (tmp_path / "live_status.json").unlink()
    h = store.health()
    assert h["available"] and h["data"]["live"] == {"state": "unknown", "report_age_seconds": None, "data_iso": None, "cause": None}
    assert h["data"]["overall"] == "warn" and h["warnings_t"][0]["key"] == "msg.follower_unknown"


@pytest.mark.parametrize("case", ["e30", "chain_down"])
def test_error_text_never_leaves_the_server(tmp_path, case):
    store = store_for(tmp_path, case)
    body = json.dumps(store.health(), ensure_ascii=False)
    for secret in SECRETS:
        assert secret not in body, secret
    # Every route (the alerts and controls readers also open status.json), over real HTTP parsing.
    for route in ROUTES:
        status, raw = get(store, f"/api/{route}")
        assert status == 200, route
        for secret in SECRETS:
            assert secret not in raw.decode(), (route, secret)


def test_route_is_get_only_with_the_same_headers(store, http_request):
    status, headers, body = http_request("/api/health")
    assert status == 200 and json.loads(body)["available"] is True
    assert headers["Content-Security-Policy"] == CSP == (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
    assert headers["X-Content-Type-Options"] == "nosniff" and headers["Cache-Control"] == "no-store"
    status, headers, body = http_request("/api/health", method="HEAD")
    assert status == 200 and body == b""
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        status, headers, _ = http_request("/api/health", method=method, body=b"{}")
        assert status == 405 and headers["Allow"] == "GET, HEAD"
    assert http_request("/api/health/")[0] == 404 and http_request("/api/health%2F..%2Fstatus")[0] == 404


def test_app_fetches_health():
    app = (ROOT / "src/lpbot/dashboard/static/app.js").read_text()
    assert '"controls", "health", "observe", "oos"]' in app and "HEALTH_AGES" in app


# ---------- pages ----------

PAGES = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const fixed = Date.parse("2026-10-23T20:00:00Z");
Date.now = () => fixed;
const i18n = await import(base + "/js/i18n.js");
const { todo } = await import(base + "/js/model.js");
const cases = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const has = (n, c) => n.className.split(" ").includes(c);
const text = (node, skip) => node.nodeType === 3 ? node.data : skip(node) ? "" : node.childNodes.map((c) => text(c, skip)).join("");
const visible = (n) => text(n, (x) => has(x, "popover") || has(x, "cmd"));
const out = {};
for (const [name, data] of Object.entries(cases)) {
  out[name] = {};
  for (const lang of ["zh", "en"]) {
    i18n.setLang(lang);
    const page = { badge: todo(data).items.length };
    for (const view of ["home", "inbox"]) {
      const root = document.createElement("main");
      root.append(...(await import(`${base}/js/pages/${view}.js`)).render(data, { rerender() {} }));
      const strip = root.querySelector(".health");
      const card = root.querySelectorAll(".card").find((c) => c.querySelector("h2") && c.querySelector("h2").textContent.includes(i18n.t("todo.title")));
      page[view] = {
        first: root.childNodes[0].className,
        strip: strip ? { cls: strip.className, text: visible(strip), terms: strip.querySelectorAll("[data-term]").map((n) => n.dataset.term) } : null,
        todo: card.querySelectorAll(".todo li").map((li) => ({ text: visible(li), terms: li.querySelectorAll("[data-term]").flatMap((n) => n.dataset.term.split(" ")),
          tone: li.querySelector(".mark").className })),
        notices: card.querySelectorAll(".notice").map(visible),
        visible: text(root, (x) => has(x, "popover") || has(x, "cmd")),
        terms: root.querySelectorAll("[data-term]").flatMap((n) => n.dataset.term.split(" ")),
      };
    }
    out[name][lang] = page;
  }
}
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    cases = {name: api(store_for(tmp_path_factory.mktemp(name), name)) for name in CASES if not name.startswith("_")}
    broken = tmp_path_factory.mktemp("broken")
    store = store_for(broken, "normal")
    cases["unavailable"] = {**api(store), "health": {"available": False, "data": None, "error": "数据不可用：x",
                                                    "error_t": {"key": "msg.unavailable", "params": {"reason": {"key": "msg.bad_json", "params": {"name": "status.json"}}}},
                                                    "warnings": [], "warnings_t": []}}
    path = tmp_path_factory.mktemp("ui10") / "cases.json"
    path.write_text(json.dumps(cases))
    return run_node(PAGES, path)


def test_normal_is_one_quiet_line(pages):
    zh, en = pages["normal"]["zh"], pages["normal"]["en"]
    assert zh["home"]["first"] == "card health good"
    assert zh["home"]["strip"]["text"] == "正常盯盘BSC、Robinhood 数据正常 · 真钱跟随 5 分钟前更新"
    assert en["home"]["strip"]["text"] == "Watching normallyBSC, Robinhood data OK · real-money follower updated 5 minutes ago"
    for lang in (zh, en):
        assert not any("health" in item["text"].lower() for item in lang["home"]["todo"])
    # Only the home page carries the strip; the alerts page lists the same to-do items.
    assert zh["inbox"]["strip"] is None


def test_e30_is_loud_and_first_in_the_to_do_list(pages):
    zh, en = pages["e30"]["zh"], pages["e30"]["en"]
    normal = pages["normal"]["zh"]["badge"]
    strip = zh["home"]["strip"]
    assert strip["cls"] == "card health bad"
    assert strip["text"] == "没在正常盯盘纸面程序停住（停在 23.7 小时前）BSC 中断Robinhood 正常真钱跟随正常"
    assert set(strip["terms"]) == {"engine_lag", "feed_down"}
    first = zh["home"]["todo"][0]
    assert first["text"] == "纸面程序停在 23.7 小时前真钱仓位现在没有风控在盯，请检查程序运行状态与日志。原因：BSC 数据源中断。"
    assert first["terms"] == ["engine_lag", "feed_down"] and "bad" in first["tone"]
    # The chain is the cause above, not a second item; the nav badge counts the one new item.
    assert zh["badge"] == normal + 1 and not any(item["text"].startswith("BSC 数据源中断") for item in zh["home"]["todo"])
    assert en["home"]["todo"][0]["text"] == ("Paper program stopped 23.7 hours ago"
                                             "Nothing is applying the risk rules to the real-money position right now. Check the running program and logs. Cause: BSC data feed down.")
    assert en["home"]["strip"]["text"] == "Not watching normallyPaper program stopped (23.7 hours ago)BSC downRobinhood OKReal-money follower OK"
    assert zh["inbox"]["todo"][0] == first


def test_single_chain_down(pages):
    zh, en = pages["chain_down"]["zh"], pages["chain_down"]["en"]
    first = zh["home"]["todo"][0]
    assert first["text"] == "Robinhood 数据源中断已 33 分钟没有拿到新数据（连续出错 95 次）。按规则，这条链上的池暂停常规新操作。请检查程序运行状态与日志。"
    assert first["terms"] == ["feed_down"]
    assert en["home"]["todo"][0]["text"] == ("Robinhood data feed downNo new data for 33 minutes (95 errors in a row). "
                                             "By the rules, pools on this chain pause routine new actions. Check the running program and logs.")
    assert zh["home"]["strip"]["text"] == "没在正常盯盘纸面程序正常BSC 正常Robinhood 中断真钱跟随正常"


def test_follower_out_of_date(pages):
    zh, en = pages["live_stale"]["zh"], pages["live_stale"]["en"]
    assert zh["home"]["strip"]["cls"] == "card health warn"
    assert zh["home"]["strip"]["text"] == "需要留意纸面程序正常BSC 正常Robinhood 正常真钱跟随过期（2.0 小时没有报告）"
    assert zh["home"]["todo"][0]["text"] == "真钱跟随 2.0 小时没有报告纸面要调整或撤出时，真钱可能跟不上。请检查程序运行状态与日志。"
    assert en["home"]["todo"][0]["text"] == "Real-money follower silent for 2.0 hoursWhen paper adjusts or exits, real money may not keep up. Check the running program and logs."


def test_runner_quiet(pages):
    first = pages["runner_quiet"]["zh"]["home"]["todo"][0]["text"]
    # The follower's last (old) report still shows a position: it is treated as open, never as "no position".
    assert first.startswith("纸面程序停在 2.1 小时前真钱仓位现在没有风控在盯") and first.endswith("原因：纸面程序已 2.0 小时没有写出新状态。")


def test_unavailable_health_means_to_do_unknown(pages):
    zh = pages["unavailable"]["zh"]
    assert zh["home"]["strip"]["cls"] == "card health warn" and zh["home"]["strip"]["text"].startswith("无法确认系统状态：status.json")
    assert any(n.startswith("无法确认待办：系统状态不可用") for n in zh["home"]["notices"])
    assert pages["unavailable"]["en"]["home"]["notices"][0].startswith("Cannot confirm your to-do list: system status unavailable")


@pytest.mark.parametrize("case", [name for name in CASES if not name.startswith("_")] + ["unavailable"])
def test_terms_and_no_chinese_in_english(pages, case):
    for view in ("home", "inbox"):
        zh, en = pages[case]["zh"][view], pages[case]["en"][view]
        missing = [key for key, pattern in MUST_EXPLAIN.items() if re.search(pattern, zh["visible"]) and key not in zh["terms"]]
        assert not missing, (case, view, missing)
        missing = [key for key, pattern in MUST_EXPLAIN_EN.items() if re.search(pattern, en["visible"]) and key not in en["terms"]]
        assert not missing, (case, view, missing)
        # Health items come first (decision items after them are data-file text, some Chinese only).
        extra = pages[case]["en"]["badge"] - pages["normal"]["en"]["badge"]
        for item in en["todo"][:extra] + ([en["strip"]] if en["strip"] else []):
            assert not CJK.search(item["text"]), (case, item["text"])


# ---------- R3 review: a future time or a malformed feed field is never evidence of health ----------

def test_future_times_are_unknown_not_healthy(tmp_path):
    engine = store_for(tmp_path / "e", "engine_future").health()
    assert states(engine) == ("warn", "unknown", {"bsc": "ok", "robinhood": "ok"}, "ok")
    assert engine["data"]["engine"]["lag_seconds"] is None and engine["data"]["engine"]["cause"] == "clock"
    # A snapshot from the future cannot vouch for the engine time or the feeds inside it.
    snapshot = store_for(tmp_path / "s", "snapshot_future").health()
    assert states(snapshot) == ("warn", "unknown", {"bsc": "unknown", "robinhood": "unknown"}, "ok")
    assert [row["ok_age_seconds"] for row in snapshot["data"]["chains"]] == [None, None]
    live = store_for(tmp_path / "l", "live_future").health()
    assert states(live) == ("warn", "ok", {"bsc": "ok", "robinhood": "ok"}, "unknown")
    assert live["data"]["live"]["report_age_seconds"] is None and live["data"]["live"]["cause"] == "clock"
    for h in (engine, snapshot, live):
        assert [w["key"] for w in h["warnings_t"]] == ["msg.future"]


@pytest.mark.parametrize("skew, state", [(60, "ok"), (61, "unknown")])
def test_clock_skew_allowance(tmp_path, skew, state):
    CASES["_skew"] = {**CASES["normal"], "engine": -skew}
    try:
        assert store_for(tmp_path, "_skew").health()["data"]["engine"]["state"] == state
    finally:
        del CASES["_skew"]


def broken(change):
    row = feed()
    change(row)
    return row


# Each required field broken alone, everything else a healthy feed (last good poll 20 s before the snapshot).
BROKEN = {
    "stale_string": lambda f: f.update(stale="true"), "stale_missing": lambda f: f.pop("stale"),
    "stale_null": lambda f: f.update(stale=None),
    "errors_missing": lambda f: f.pop("errors"), "errors_not_object": lambda f: f.update(errors="0"),
    "run_string": lambda f: f["errors"].update(consecutive="500"), "run_missing": lambda f: f["errors"].pop("consecutive"),
    "run_negative": lambda f: f["errors"].update(consecutive=-1), "run_fraction": lambda f: f["errors"].update(consecutive=2.5),
    "run_bool": lambda f: f["errors"].update(consecutive=True),
    "age_missing": lambda f: f.pop("last_poll_ok_age_s"), "age_string": lambda f: f.update(last_poll_ok_age_s="20"),
    "age_negative": lambda f: f.update(last_poll_ok_age_s=-5.0), "age_bool": lambda f: f.update(last_poll_ok_age_s=True),
    "only_age": lambda f: [f.pop(key) for key in list(f) if key != "last_poll_ok_age_s"],
}
# Reliable signs of trouble survive a malformed neighbour.
STILL_DOWN = {
    "stale_true_errors_missing": lambda f: (f.update(stale=True), f.pop("errors")),
    "old_age_stale_string": lambda f: f.update(last_poll_ok_age_s=1900.0, stale="true"),
    "never_ok_failing_stale_string": lambda f: (f.update(last_poll_ok_age_s=None, stale="true"), f["errors"].update(consecutive=3)),
}


@pytest.mark.parametrize("name", BROKEN)
def test_malformed_feed_field_is_unknown_not_ok(tmp_path, name):
    h = store_for(tmp_path, "normal", feeds={"bsc": broken(BROKEN[name]), "robinhood": feed()}).health()
    assert states(h) == ("warn", "ok", {"bsc": "unknown", "robinhood": "ok"}, "ok"), name


@pytest.mark.parametrize("name", STILL_DOWN)
def test_reliable_down_survives_a_malformed_field(tmp_path, name):
    h = store_for(tmp_path, "normal", feeds={"bsc": broken(STILL_DOWN[name]), "robinhood": feed()}).health()
    assert states(h)[2]["bsc"] == "down", name


@pytest.fixture(scope="module")
def r3_pages(tmp_path_factory):
    cases = {}
    for name, change in {**BROKEN, **STILL_DOWN}.items():
        cases[name] = api(store_for(tmp_path_factory.mktemp(name), "normal", feeds={"bsc": broken(change), "robinhood": feed()}))
    path = tmp_path_factory.mktemp("ui10r3") / "cases.json"
    path.write_text(json.dumps(cases))
    return run_node(PAGES, path)


@pytest.mark.parametrize("name", BROKEN)
def test_malformed_feed_pages(r3_pages, name):
    zh, en = r3_pages[name]["zh"]["home"], r3_pages[name]["en"]["home"]
    assert zh["strip"]["cls"] == en["strip"]["cls"] == "card health warn"
    assert zh["strip"]["text"] == "需要留意纸面程序正常BSC 状态未知Robinhood 正常真钱跟随正常"
    assert en["strip"]["text"] == "Needs a lookPaper program OKBSC unknownRobinhood OKReal-money follower OK"


@pytest.mark.parametrize("name", STILL_DOWN)
def test_reliable_down_pages(r3_pages, name):
    zh = r3_pages[name]["zh"]["home"]
    assert zh["strip"]["cls"] == "card health bad" and zh["todo"][0]["text"].startswith("BSC 数据源中断")


def test_future_time_pages(pages):
    for name in ("engine_future", "snapshot_future"):
        zh, en = pages[name]["zh"]["home"], pages[name]["en"]["home"]
        assert zh["strip"]["cls"] == "card health warn" and "纸面程序状态未知" in zh["strip"]["text"] and "Paper program unknown" in en["strip"]["text"]
        assert zh["todo"][0]["text"] == "时间对不上，无法确认系统在正常盯盘报告里的时间比现在还晚，可能是哪边的时钟出了问题。请检查程序运行状态与日志。"
        assert en["todo"][0]["text"] == ("Times don't add up; can't confirm the system is watching"
                                         "A report is stamped later than now, so a clock may be wrong somewhere. Check the running program and logs.")
        for text in (zh["strip"]["text"], *(item["text"] for item in zh["todo"])):
            assert "变慢" not in text and "落后" not in text and "停" not in text, (name, text)
        for text in (en["strip"]["text"], *(item["text"] for item in en["todo"])):
            assert "slow" not in text and "behind" not in text and "stopped" not in text, (name, text)
    assert "BSC 状态未知" in pages["snapshot_future"]["zh"]["home"]["strip"]["text"]
    zh, en = pages["live_future"]["zh"]["home"], pages["live_future"]["en"]["home"]
    assert zh["strip"]["text"] == "需要留意纸面程序正常BSC 正常Robinhood 正常真钱跟随状态未知"
    assert en["strip"]["text"] == "Needs a lookPaper program OKBSC OKRobinhood OKReal-money follower unknown"
    assert zh["todo"][0]["text"].startswith("时间对不上") and "刚刚" not in zh["strip"]["text"] and "just now" not in en["strip"]["text"]
