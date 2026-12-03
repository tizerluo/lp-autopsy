"""UI-T9: lpbot's three risk layers (P1-R1, live from 2026-10-24T11:20:00Z; lpbot docs/risk-layers.md).

The real-money slot drawdown stop and the portfolio drawdown alert have names in both languages and never show their
raw trigger ids; the alert (level NONE in lpbot) is something the owner must acknowledge, not a minor event; a held
Main slot says paper exited and real money follows that target (R3: "real money has no position" only from a fresh
live report); the home drawdown block covers no data / normal / at the line.
"""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lpbot.dashboard.humanize import describe
from lpbot.dashboard.loaders import Paths, Store
from .test_ui8 import CJK, build, run_node

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 24, 13, tzinfo=UTC)
CMD = "python -m lpbot.ops.cli --state-dir /x owner {} --note '<owner reason>'"
LIVE_RISK = {"slot": "main", "scale": "k1000", "arm": "primary", "peak_usd": 1050.0, "equity_usd": 1016.3, "drawdown": 1 - 1016.3 / 1050,
             "threshold": 0.12, "release": CMD.format("resume-slot main")}
ALERT = {"ts": 1792843200, "drawdown": 0.1311, "peak_usd": 2400.0, "equity_usd": 2085.36, "threshold": 0.12,
         "no_live_increase": True, "no_new_live_slot": True, "acknowledge": CMD.format("reset-halt")}
EVENTS = [
    {"ts": 1792843200, "iso": "2026-10-24T12:00:00Z", "kind": "kill_event", "engine_ts": 1792843100, "pool": None,
     "trigger": "portfolio_drawdown_alert", "level": "none", "value": 0.1311, "threshold": 0.12,
     "detail": "ALERT: portfolio equity USD 2085.36, peak USD 2400, drawdown 13.11%; advisory: do not approve capital "
               "increases or new live slots; existing live slot follows normally; owner reset-halt acknowledgement required"},
    {"ts": 1792846800, "iso": "2026-10-24T13:00:00Z", "kind": "kill_event", "engine_ts": 1792846700, "pool": "main",
     "trigger": "live_slot_drawdown_exit", "level": "exit_slot", "value": 0.1234, "threshold": 0.12,
     "detail": "live slot main: equity USD 920.1, peak USD 1049.6, drawdown 12.34%; owner resume-slot main required"},
]


def store_for(tmp, owner=None, events=()):
    """fixtures + frozen decisions / tournament (as test_ui8), with owner_controls and alerts.log rows added."""
    tmp.mkdir(parents=True, exist_ok=True)
    build("fixtures", tmp=tmp)
    status = json.loads((tmp / "status.json").read_text())
    if owner is not None:
        status["owner_controls"] = {"halted": False, "release_halt": None, "held_slots": {}, "held_pools": {}, **owner}
    (tmp / "status.json").write_text(json.dumps(status))
    with (tmp / "alerts.log").open("a") as log:
        for row in events:
            log.write(json.dumps(row) + "\n")
    return Store(Paths(status=tmp / "status.json", alerts=tmp / "alerts.log", live_status=tmp / "live_status.json",
                       recon=tmp / "recon_daily.jsonl", books_dir=tmp, decisions=tmp / "decisions.json",
                       tournament=tmp / "tournament.json", portfolio_daily=tmp / "portfolio_daily.jsonl"), now=lambda: NOW)


def api(store):
    return {route: getattr(store, route)() for route in ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")}


# Home and Alerts pages in both languages: visible text (popovers and commands skipped) of the to-do card, the holds
# card, the drawdown block, the alert timeline; plus the gauge's class and the terms that have an「i」.
PAGES = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const i18n = await import(base + "/js/i18n.js");
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const has = (n, c) => n.className.split(" ").includes(c);
const text = (node) => node.nodeType === 3 ? node.data : has(node, "popover") || has(node, "cmd") ? "" : node.childNodes.map(text).join("");
const out = {};
for (const lang of ["zh", "en"]) {
  i18n.setLang(lang);
  const page = {};
  for (const name of ["home", "inbox"]) {
    const root = document.createElement("main");
    root.append(...(await import(`${base}/js/pages/${name}.js`)).render(data, { rerender() {} }));
    const card = (key) => root.querySelectorAll(".card").find((c) => c.querySelector("h2") && c.querySelector("h2").textContent.includes(i18n.t(key)));
    const todo = card("todo.title");
    page[name] = {
      todo: todo.querySelectorAll(".todo li").map(text),
      todoTerms: todo.querySelectorAll("[data-term]").map((n) => n.dataset.term),
      cmds: todo.querySelectorAll(".cmd").map((n) => [n.textContent, n.getAttribute("aria-label")]),
      all: text(root),
      terms: root.querySelectorAll("[data-term]").flatMap((n) => n.dataset.term.split(" ")),
    };
    if (name === "home") {
      const block = root.querySelector(".risk-gauge");
      const gauge = block.querySelector(".gauge");
      page.home.risk = text(block);
      page.home.gauge = gauge ? [gauge.className, gauge.querySelector("i").style.width] : null;
    } else {
      page.inbox.holds = text(card("inbox.holds"));
      page.inbox.events = root.querySelectorAll(".event").map(text);
    }
  }
  out[lang] = page;
}
console.log(JSON.stringify(out));
"""


def render(store, tmp):
    path = tmp / "api.json"
    path.write_text(json.dumps(api(store)))
    return run_node(PAGES, path)


# ---------- alert wording ----------

@pytest.mark.parametrize("row,zh,en", [
    (EVENTS[0], "组合回撤提醒（待确认）", "Portfolio drawdown alert (needs your OK)"),
    (EVENTS[1], "真钱跟随槽回撤止损", "Real-money slot drawdown stop"),
])
def test_new_triggers_have_names_in_both_languages(tmp_path, row, zh, en):
    out = render(store_for(tmp_path, events=[row]), tmp_path)
    for lang, name in (("zh", zh), ("en", en)):
        events = [e for e in out[lang]["inbox"]["events"] if name in e]
        assert events, (lang, out[lang]["inbox"]["events"][:3])
        for page in ("home", "inbox"):
            assert row["trigger"] not in out[lang][page]["all"], (lang, page)
            assert "ALERT:" not in out[lang][page]["all"] and "owner resume-slot" not in out[lang][page]["all"]
    assert not CJK.search(" ".join(e for e in out["en"]["inbox"]["events"] if en in e))


def test_drawdown_alert_is_caution_and_its_cleared_event_shows_as_usual():
    alert = describe(EVENTS[0], {}, None)
    assert (alert["category"], alert["severity"]) == ("risk", "warn"), "level NONE must not read as minor / cleared"
    assert alert["title"] == "全局：组合回撤提醒（待确认）"
    assert alert["body"] == "三个槽合计从最高点回撤 13.11%（线 12%）。只是提醒，不撤任何池，真钱照常跟随；需要你确认"
    cleared = describe({**EVENTS[0], "value": None, "detail": "CLEARED: portfolio_drawdown_alert; owner reset-halt"}, {}, None)
    assert (cleared["severity"], cleared["title"]) == ("info", "全局：组合回撤提醒已解除")
    assert "确认" in cleared["body"] and "最高点" in cleared["body"]


def test_live_slot_stop_names_the_slot_and_says_real_money_exited():
    row = describe(EVENTS[1], {}, None)
    assert (row["severity"], row["title"]) == ("danger", "主槽：真钱跟随槽回撤止损")
    assert row["body"] == ("从最高点回撤 12.34%（线 12%）。纸面已撤出当前池并停住这个槽；真钱会按这个目标跟着撤出，"
                           "实际状态看真钱仓位卡；需要你确认放行")
    assert "已跟着撤出" not in row["body"] and "真钱跟着撤出；" not in row["body"]
    # The event names a logical slot: never downgraded as a backup pool, whatever role is passed.
    assert describe(EVENTS[1], {}, "backup")["severity"] == "danger"


def test_both_events_are_important_on_the_alert_pages(tmp_path):
    store = store_for(tmp_path, events=EVENTS)
    items = store.alerts()["data"]["items"]
    by_trigger = {row["trigger"]: row for row in items}
    assert by_trigger["portfolio_drawdown_alert"]["severity"] == "warn"
    assert by_trigger["live_slot_drawdown_exit"]["severity"] == "danger"
    out = render(store, tmp_path)
    assert any("组合回撤提醒（待确认）" in e and e.startswith("注意") for e in out["zh"]["inbox"]["events"])
    assert any("Portfolio drawdown alert" in e and e.startswith("Caution") for e in out["en"]["inbox"]["events"])


# ---------- R1: level-none events read by their detail prefix (lpbot risk/killswitch.py) ----------

STOCK_POOL = "robinhood:0x34d0dc122cf9a8eb296fc5e0d3a233625d7d19b7"  # the Stock slot's active pool in fixtures
PREFIX_CASES = {
    # killswitch.py:446-448: level NONE, value = worst deviation from $1, detail names the token address.
    "stable_depeg_alert": ({"pool": None, "level": "none", "value": 0.0123, "threshold": 0.01,
                            "detail": "ALERT: 0x55d398326f99059ff775485246999027b3197955 off peg 1.23%"},
                           "稳定币脱锚预警", "Stablecoin depeg warning", "稳定币偏离 1 美元 1.23%（预警线 1%）。只是预警，不撤任何池",
                           "A stablecoin is 1.23% off $1 (warning line 1%). Only a warning; no pool is exited"),
    # killswitch.py:401-403: written at level NO_REMINT (an alert that also pauses range resets), stock pools only.
    "anchor_deviation": ({"pool": STOCK_POOL, "level": "no_remint", "value": 0.0231, "threshold": 0.02,
                          "detail": "ALERT: sister-pool deviation > 2.0% for 2400s"},
                         "和同股票另一池价差过大", "Price gap with the same stock's other pool",
                         "这只股票和它另一个池的价差 2.3%（线 2%），已持续 40 分钟。现有仓位保留，但不再重铺",
                         "This stock's price differs from its other pool by 2.3% (line 2%) for 40 minutes. Position kept, but no more range resets"),
    "portfolio_drawdown_alert": (EVENTS[0], "组合回撤提醒（待确认）", "Portfolio drawdown alert (needs your OK)",
                                 "三个槽合计从最高点回撤 13.11%", "All three slots together fell 13.11% from their peak"),
}
RAW = ("ALERT", "CLEARED", "sister-pool", "off peg", "0x55d3", "owner reset-halt")


def prefix_event(trigger, kind, level=None):
    base, *_ = PREFIX_CASES[trigger]
    row = {**base, "kind": "kill_event", "trigger": trigger, "ts": 1792843200, "iso": "2026-10-24T12:00:00Z"}
    if kind == "cleared":
        row.update(level="none", value=None, detail=f"CLEARED: {trigger}" + ("; owner reset-halt" if trigger == "portfolio_drawdown_alert" else ""))
    if level:
        row["level"] = level
    return row


# Every alert of /api/alerts as the browser renders it (severity label + title + body), in both languages. Cleared
# events are information, so they are not on the alerts page's default "Important" tab; this covers them too.
TREES = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const i18n = await import(base + "/js/i18n.js");
const items = JSON.parse((await import("node:fs")).readFileSync(file, "utf8")).alerts.data.items;
const out = {};
for (const lang of ["zh", "en"]) {
  i18n.setLang(lang);
  out[lang] = items.map((row) => [row.severity, `${i18n.tm(row.t.title, row.times)} | ${i18n.tm(row.t.body, row.times)}`]);
}
console.log(JSON.stringify(out));
"""


@pytest.mark.parametrize("trigger", list(PREFIX_CASES))
@pytest.mark.parametrize("kind", ["alert", "cleared"])
def test_level_none_events_follow_the_detail_prefix(tmp_path, trigger, kind):
    _, zh_name, en_name, zh_body, en_body = PREFIX_CASES[trigger]
    store = store_for(tmp_path, events=[prefix_event(trigger, kind)])
    path = tmp_path / "api.json"
    path.write_text(json.dumps(api(store)))
    trees = run_node(TREES, path)
    zh = [row for row in trees["zh"] if zh_name.split("（")[0] in row[1]]
    en = [row for row in trees["en"] if en_name.split(" (")[0].lower() in row[1].lower()]
    assert len(zh) == 1 and len(en) == 1, (trees["zh"][:3], trees["en"][:3])
    (severity, zh_text), (_, en_text) = zh[0], en[0]
    if kind == "alert":
        assert severity == "warn" and zh_body in zh_text and "已解除" not in zh_text, zh_text
        assert en_body in en_text and "cleared" not in en_text, en_text
    else:
        assert severity == "info" and "已解除" in zh_text and "cleared" in en_text, (zh_text, en_text)
    assert not any(raw in zh_text + en_text for raw in RAW) and trigger not in zh_text + en_text
    assert not CJK.search(en_text)
    # On the pages (both languages): an alert is on the Important tab as 注意 / Caution; no raw text anywhere.
    out = render(store, tmp_path)
    if kind == "alert":
        assert any(e.startswith("注意") and zh_body in e for e in out["zh"]["inbox"]["events"])
        assert any(e.startswith("Caution") and en_body in e for e in out["en"]["inbox"]["events"])
    for lang in ("zh", "en"):
        for page in ("home", "inbox"):
            text = out[lang][page]["all"]
            assert trigger not in text and not any(raw in text for raw in RAW), (lang, page)


def test_alert_prefix_wins_over_level_and_unknown_wording_stays_hidden():
    # The stable alert at level none; the anchor alert's real level is no_remint, and the same rule holds at none.
    row = prefix_event("anchor_deviation", "alert", level="none")
    assert describe(row, {}, None)["severity"] == "warn" and "已解除" not in describe(row, {}, None)["title"]
    assert describe(prefix_event("anchor_deviation", "alert"), {}, "active")["severity"] == "warn"
    unknown = describe({"kind": "kill_event", "trigger": "new_alert", "level": "none", "detail": "ALERT: raw runner text"}, {}, None)
    assert unknown["severity"] == "warn" and unknown["body"] == "风控提醒，详情见日志" and "raw runner text" not in json.dumps(unknown)
    # Neither prefix: the existing logic (a level-none event is a clearing).
    other = describe({"kind": "kill_event", "trigger": "stable_depeg_alert", "level": "none", "detail": ""}, {}, None)
    assert other["title"] == "全局：稳定币脱锚预警已解除" and other["severity"] == "info"
    assert describe({**prefix_event("anchor_deviation", "alert"), "detail": "ALERT: no run time"}, {}, None)["body"] == \
        "这只股票和它另一个池的价差 2.3%（线 2%）。现有仓位保留，但不再重铺"


# ---------- things for you to do ----------

def test_drawdown_alert_is_on_the_to_do_list(tmp_path):
    store = store_for(tmp_path, owner={"portfolio_drawdown_alert": ALERT, "live_slot_risk": LIVE_RISK}, events=EVENTS[:1])
    controls = store.controls()["data"]
    assert controls["owner_items"] == 1 and controls["drawdown_alert"]["iso"] == "2026-10-24T12:00:00Z"
    assert controls["drawdown_alert"]["acknowledge"] == ALERT["acknowledge"]
    out = render(store, tmp_path)
    zh, en = out["zh"], out["en"]
    for page in ("home", "inbox"):
        item = next(text for text in zh[page]["todo"] if "组合回撤提醒" in text)
        # The three points: only an alert and real money keeps following; no approvals meanwhile; gone once confirmed.
        assert "13.11%" in item and "线 12%" in item
        assert "只是提醒" in item and "没有撤任何池" in item and "真钱照常跟随" in item
        assert "不要批准追加真钱" in item and "不要新开真钱槽" in item and "你确认后提醒消失" in item
        assert "一般" not in item
        assert [ALERT["acknowledge"], "确认命令（确认后在本机执行）"] in zh[page]["cmds"]
        assert "drawdown_alert" in zh[page]["todoTerms"]
        item_en = next(text for text in en[page]["todo"] if "Portfolio drawdown alert" in text)
        assert "13.11%" in item_en and "only an alert" in item_en and "real money keep following" in item_en
        assert "don't approve adding real money or opening a new real-money slot" in item_en and "the alert goes away" in item_en
        assert not CJK.search(item_en)
    assert "组合回撤提醒中 · 等你确认" in zh["inbox"]["holds"] and "不批准追加真钱" in zh["inbox"]["holds"]
    assert "Portfolio drawdown alert · waiting for your OK" in en["inbox"]["holds"]


def test_an_unreadable_drawdown_alert_means_the_list_is_unknown(tmp_path):
    store = store_for(tmp_path, owner={"portfolio_drawdown_alert": "yes", "live_slot_risk": LIVE_RISK})
    assert not store.controls()["available"]
    out = render(store, tmp_path)
    assert "无法确认待办" in out["zh"]["home"]["all"]
    assert "没有需要你做的事" not in out["zh"]["home"]["all"]


def test_held_main_slot_says_real_money_exited(tmp_path):
    held = {"held_slots": {"main": {"held": True, "ledger_line_armed": None, "release": CMD.format("resume-slot main")}},
            "live_slot_risk": {**LIVE_RISK, "equity_usd": 920.1, "peak_usd": 1049.6, "drawdown": 1 - 920.1 / 1049.6}}
    store = store_for(tmp_path, owner=held, events=EVENTS[1:])
    slots = store.controls()["data"]["held_slots"]
    assert slots == [{"slot": "main", "label": "主槽", "ledger_line_armed": None, "live": True, "release": CMD.format("resume-slot main")}]
    out = render(store, tmp_path)
    item = next(text for text in out["zh"]["inbox"]["todo"] if text.startswith("主槽已停"))
    assert item.startswith("主槽已停，等你确认放行") and "纸面主槽已撤出当前池并停住" in item and "槽级总账线" not in item
    assert "真钱会按这个目标跟着撤出，实际状态看真钱仓位卡。" in item and "已跟着撤出" not in item and "真钱也已空仓" not in item
    assert [CMD.format("resume-slot main"), "放行命令（确认后在本机执行）"] in out["zh"]["inbox"]["cmds"]
    assert "live_drawdown" in out["zh"]["inbox"]["todoTerms"]
    item_en = next(text for text in out["en"]["inbox"]["todo"] if text.startswith("Main slot stopped"))
    assert "paper Main slot exited" in item_en and "Real money will follow that target and exit" in item_en
    assert "has exited too" not in item_en and "already has no position" not in item_en
    # A held satellite slot keeps its own wording (slot loss line), even with the risk layers on.
    satellite = {"satellite": {"ledger_line_armed": False, "release": CMD.format("resume-slot satellite")}}
    store = store_for(tmp_path / "sat", owner={**held, "held_slots": satellite})
    assert store.controls()["data"]["held_slots"][0]["live"] is False


# ---------- home: the live slot's drawdown against its line ----------

@pytest.mark.parametrize("state", ["absent", "null", "no_equity", "normal", "over"])
def test_drawdown_block_states(tmp_path, state):
    owner = {"absent": None, "null": {"live_slot_risk": None},
             "no_equity": {"live_slot_risk": {**LIVE_RISK, "peak_usd": None, "equity_usd": None, "drawdown": None}},
             "normal": {"live_slot_risk": LIVE_RISK},
             "over": {"live_slot_risk": {**LIVE_RISK, "equity_usd": 920.1, "peak_usd": 1049.6, "drawdown": 1 - 920.1 / 1049.6},
                      "held_slots": {"main": {"held": True, "ledger_line_armed": None, "release": CMD.format("resume-slot main")}}}}[state]
    out = render(store_for(tmp_path, owner=owner), tmp_path)
    zh, en = out["zh"]["home"], out["en"]["home"]
    assert zh["risk"].startswith("主槽离最高点回撤") and en["risk"].startswith("Main slot drawdown from peak")
    assert "live_drawdown" in zh["terms"] and "live_drawdown" in en["terms"]
    if state in ("absent", "null", "no_equity"):
        assert "还没有数据" in zh["risk"] and "No data yet" in en["risk"] and zh["gauge"] is None
        return
    if state == "normal":
        assert "3.21%" in zh["risk"] and "线 12%" in zh["risk"] and "离线还差 8.79%" in zh["risk"]
        assert "最高点 $1,050.00 · 现在 $1,016.30" in zh["risk"] and "标准规模（k1000）" in zh["risk"]
        assert zh["gauge"] == ["gauge", "26.7%"]
        assert "8.79% left to the line" in en["risk"] and "Peak $1,050.00 · now $1,016.30" in en["risk"]
    else:
        assert "12.34%" in zh["risk"] and "已到线" in zh["risk"] and "纸面已撤出并停住，等你放行；真钱会跟着撤出，实际状态看真钱仓位卡" in zh["risk"]
        assert zh["gauge"] == ["gauge bad", "100.0%"]
        assert "At the line" in en["risk"] and "Real money will follow; see the real-money position card" in en["risk"]
        assert "exited too" not in en["risk"]
    assert not CJK.search(en["risk"])


def test_drawdown_block_without_controls(tmp_path):
    store = store_for(tmp_path)
    (tmp_path / "status.json").write_text("{")
    data = api(store)
    data["overview"] = store_for(tmp_path / "ok", owner={"live_slot_risk": LIVE_RISK}).overview()
    path = tmp_path / "api.json"
    path.write_text(json.dumps(data))
    out = run_node(PAGES, path)
    assert "暂停与放行状态不可用，看不到回撤" in out["zh"]["home"]["risk"] and "还没有数据" not in out["zh"]["home"]["risk"]


def test_bad_live_slot_risk_is_a_warning_not_an_outage(tmp_path):
    store = store_for(tmp_path, owner={"live_slot_risk": [1, 2]})
    result = store.controls()
    assert result["available"] and result["data"]["live_slot_risk"] is None
    assert any("live_slot_risk" in w for w in result["warnings"])
    store = store_for(tmp_path / "x", owner={"live_slot_risk": {**LIVE_RISK, "drawdown": "12%", "peak_usd": True}})
    risk = store.controls()["data"]["live_slot_risk"]
    assert risk["drawdown"] is None and risk["peak_usd"] is None and risk["equity_usd"] == 1016.3


# ---------- glossary: checked against lpbot (risk/killswitch.py, paper/engine.py, config/risk.yaml @ ba43852) ----------

def ge(value, threshold, eps=1e-12):
    # killswitch._ge: a drawdown that reaches the line fires (12% fires, 11.99% does not)
    return value >= threshold - eps


@pytest.fixture(scope="module")
def glossary():
    return run_node(r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const { GLOSSARY, GLOSSARY_EN } = await import(base + "/js/glossary.js");
console.log(JSON.stringify({ zh: GLOSSARY, en: GLOSSARY_EN }));
""")


def test_live_drawdown_entry_matches_the_rule(glossary):
    entry = glossary["zh"]["live_drawdown"]
    # Example: peak $1000 falling to $880 is exactly 12% (risk.yaml live_slot_drawdown_exit: 0.12) and fires.
    peak, low = [float(x) for x in re.findall(r"\$(\d+)", entry["body"])]
    assert (peak, low) == (1000, 880) and ge(1 - low / peak, 0.12) and not ge(0.1199, 0.12)
    assert "主槽" in entry["applies"] and "10-24 UTC 11:20" in entry["applies"] and "标准规模（k1000）在用方案" in entry["applies"]
    # trigger_exit(..., hold=True, cooldown=False): exit + hold, no cooldown; real money follows the paper exit.
    assert "停住" in entry["body"] and "真钱会按这个目标跟着撤出" in entry["body"] and "放行" in entry["body"]
    assert "不加冷却" in glossary["zh"]["cooldown"]["body"] and "不加冷却" in glossary["zh"]["exit_slot"]["body"]


def test_drawdown_alert_and_full_halt_entries(glossary):
    alert, halt = glossary["zh"]["drawdown_alert"], glossary["zh"]["halt_all"]
    assert "12%" in alert["body"] and "只提醒" in alert["body"] and "不撤任何池" in alert["body"]
    assert "不要批准追加真钱" in alert["body"] and "不要新开真钱槽" in alert["body"] and "提醒消失" in alert["body"]
    assert "10-24 UTC 11:20" in alert["applies"]
    # Since 10-24 11:20Z nothing in killswitch.py emits HALT_ALL (portfolio_drawdown_halt only before risk_layers_since).
    assert "目前没有规则会自动触发它，保留以备将来" in halt["body"] and "10-24 UTC 11:20" in halt["body"]
    assert "所有槽全部停下" not in glossary["zh"]["slot"]["body"] and "组合回撤提醒" in glossary["zh"]["slot"]["body"]
    assert "No rule fires it automatically now" in glossary["en"]["halt_all"]["body"]


# ---------- R2: the remaining risk triggers in plain words (lpbot risk/killswitch.py @ ba43852, config/risk.yaml) ----------

HELD = ("已撤出这个池并停住，等你确认放行（放行后仍有冷却）",
        "Exited this pool and stopped it; waiting for your release (the cooldown still applies after release)")
SATELLITE_POOL = "robinhood:0x2b0d0183d017c58b924401ca8ac362f6e01f0e9e"  # HMM / WETH 1%, the Satellite slot's active pool
R2_CASES = {
    # killswitch.py:364-367: token status flags -> EXIT_SLOT, value 1.0, no line; HOLD_TRIGGERS (:37) hold the pool.
    "token_paused": ("exit_slot", 1.0, None, "代币合约已暂停", "Token contract paused",
                     "这个池的代币合约处于暂停状态，可能卖不出去", "The token contract in this pool is paused, so it may not be sellable", HELD),
    "token_frozen": ("exit_slot", 1.0, None, "代币已冻结", "Token frozen",
                     "代币转账被冻结（代币本身、我们的钱包或这个池）", "Token transfers are frozen (for the token, our wallet or this pool)", HELD),
    "token_blacklisted": ("exit_slot", 1.0, None, "代币黑名单限制", "Token blacklist restriction",
                          "这个池或我们的钱包上了代币的黑名单", "This pool or our wallet is on the token's blacklist", HELD),
    "token_implementation_changed": ("exit_slot", 1.0, None, "代币合约被升级或改动", "Token contract upgraded or changed",
                                     "代币合约的代码或管理员和当初记录的不一样了",
                                     "The token contract's code or admin no longer matches what was recorded", HELD),
    # :369-371 meme only: simulated sell tax > sell_tax_max 0.01 -> EXIT_SLOT + hold.
    "sell_tax_max": ("exit_slot", 0.035, 0.01, "卖出税太高", "Sell tax too high",
                     "模拟卖出要交 3.5% 的税（线 1%）", "A simulated sale pays 3.5% tax (line 1%)", HELD),
    # :372-377 meme only: max - min top-10 share (percentage points) within 1 h > 10 -> EXIT_SLOT + hold.
    "top10_holder_jump_pp_1h": ("exit_slot", 12.4, 10, "前十大户持仓一小时内大幅变动", "Top 10 holders' share swung within an hour",
                                "前十大户的持仓占比一小时内变动了 12.4 个百分点（线 10 个）",
                                "The top 10 holders' share moved 12.4 percentage points within an hour (line 10)", HELD),
    # :513-515 per chain: |p_a / p_b - 1| > 0.005 -> FREEZE (chain scope, no pool).
    "rpc_price_disagreement": ("freeze", 0.0071, 0.005, "两个数据源报价对不上", "Two data sources disagree on price",
                               "两个数据源给的价格差了 0.71%（线 0.5%）", "Two data sources' prices differ by 0.71% (line 0.5%)",
                               ("这条链上的池暂停常规新操作，仓位不动；更严重的风控要求撤出时照常撤出",
                                "Pools on this chain pause routine new actions and positions stay as they are; an exit required by a more serious risk control still happens")),
    # :449-454: the slot's stable (else the worst) off $1 by > 0.03 -> EXIT_SLOT (cooldown, no hold).
    "stable_depeg_exit": ("exit_slot", 0.0312, 0.03, "稳定币脱锚·撤出", "Stablecoin depeg · exited",
                          "稳定币偏离 1 美元 3.12%（线 3%）", "The stablecoin is 3.12% off $1 (line 3%)",
                          ("已撤出这个池", "Exited this pool")),
}
LEAKS = ("raw runner", "0xdeadbeef", "sell tax", "top10 moved", "RPC price", "stable off peg", "bsc:")


@pytest.mark.parametrize("trigger", list(R2_CASES))
def test_remaining_triggers_in_plain_words(tmp_path, trigger):
    level, value, threshold, zh_name, en_name, zh_body, en_body, (zh_out, en_out) = R2_CASES[trigger]
    pool = None if trigger == "rpc_price_disagreement" else SATELLITE_POOL
    row = {"ts": 1792843200, "iso": "2026-10-24T12:00:00Z", "kind": "kill_event", "pool": pool, "trigger": trigger,
           "level": level, "value": value, "threshold": threshold, "detail": "bsc: raw runner text 0xdeadbeef"}
    store = store_for(tmp_path, events=[row])
    path = tmp_path / "api.json"
    path.write_text(json.dumps(api(store)))
    trees = run_node(TREES, path)
    subject = ("BSC 链", "BSC chain") if pool is None else ("HMM / WETH 1%", "HMM / WETH 1%")
    severity = "warn" if level == "freeze" else "danger"
    assert [severity, f"{subject[0]}：{zh_name} | {zh_body}。{zh_out}"] in trees["zh"], [r for r in trees["zh"] if zh_name in r[1]]
    assert [severity, f"{subject[1]}: {en_name} | {en_body}. {en_out}"] in trees["en"], [r for r in trees["en"] if en_name in r[1]]
    out = render(store, tmp_path)
    for lang in ("zh", "en"):
        for page in ("home", "inbox"):
            text = out[lang][page]["all"]
            assert trigger not in text and not any(leak in text for leak in LEAKS), (lang, page)


def test_triggers_without_wording_never_show_runner_text():
    for level in ("exit_slot", "no_remint", "freeze", "none"):
        row = {"kind": "kill_event", "trigger": "brand_new_trigger", "level": level, "pool": None, "value": 3, "threshold": 2,
               "detail": ("ALERT: " if level == "none" else "") + "raw runner text 0xdeadbeef"}
        described = describe(row, {}, None)
        assert "raw runner text" not in json.dumps(described, ensure_ascii=False), level
        if level != "none":
            assert described["body"].startswith("风控提醒，详情见日志"), described["body"]
    # A known trigger with unusable numbers falls back the same way.
    row = {"kind": "kill_event", "trigger": "exit_quote_bps_no_remint", "level": "no_remint", "value": 160, "threshold": None,
           "detail": "exit cost 160bp"}
    assert describe(row, {}, "active")["body"] == "风控提醒，详情见日志。现有仓位保留，但不再重铺"


# ---------- R3 review: a paper exit is only real money's target; chain names from an allowlist; strict inputs ----------

HELD_OWNER = {"held_slots": {"main": {"held": True, "ledger_line_armed": None, "release": CMD.format("resume-slot main")}},
              "live_slot_risk": {**LIVE_RISK, "equity_usd": 920.1, "peak_usd": 1049.6, "drawdown": 1 - 920.1 / 1049.6}}


@pytest.mark.parametrize("live,flat", [({"position_open": False, "stale": False}, True),
                                       ({"position_open": False, "stale": True}, False),
                                       ({"position_open": True, "stale": False}, False)])
def test_real_money_is_called_flat_only_from_a_fresh_flat_report(tmp_path, live, flat):
    data = api(store_for(tmp_path, owner=HELD_OWNER, events=EVENTS[1:]))
    assert data["overview"]["data"]["live"]["available"]
    data["overview"]["data"]["live"]["data"].update(live)
    path = tmp_path / "api.json"
    path.write_text(json.dumps(data))
    out = run_node(PAGES, path)
    item = next(text for text in out["zh"]["inbox"]["todo"] if text.startswith("主槽已停"))
    item_en = next(text for text in out["en"]["inbox"]["todo"] if text.startswith("Main slot stopped"))
    assert ("（真钱也已空仓）" in item) is flat and ("real money already has no position" in item_en) is flat
    assert ("真钱也已空仓" in out["zh"]["home"]["risk"]) is flat and ("Real money already has no position" in out["en"]["home"]["risk"]) is flat
    for text in (item, out["zh"]["home"]["risk"]):
        assert "已跟着撤出" not in text and "真钱跟着撤出，" not in text
    if not flat:
        assert "实际状态看真钱仓位卡" in item and "实际状态看真钱仓位卡" in out["zh"]["home"]["risk"]


@pytest.mark.parametrize("detail,zh_title,zh_body,en_title", [
    ("bsc: feed stale 901s", "BSC 链：行情数据过期", "BSC 行情已 15 分钟没有更新（线 10 分钟）", "BSC chain: Price data out of date"),
    ("robinhood: feed stale 901s", "Robinhood 链：行情数据过期", "Robinhood 行情已 15 分钟没有更新（线 10 分钟）", "Robinhood chain: Price data out of date"),
    ("PRIVATE_CHAIN_0xabc123: feed stale 901s", "链上数据：行情数据过期", "行情已 15 分钟没有更新（线 10 分钟）", "On-chain data: Price data out of date"),
    ("no chain here", "链上数据：行情数据过期", "行情已 15 分钟没有更新（线 10 分钟）", "On-chain data: Price data out of date"),
])
def test_chain_events_name_a_known_chain_only(tmp_path, detail, zh_title, zh_body, en_title):
    row = {"ts": 1792843200, "iso": "2026-10-24T12:00:00Z", "kind": "kill_event", "pool": None, "trigger": "feed_stale_s",
           "level": "freeze", "value": 901.0, "threshold": 600.0, "detail": detail}
    described = describe(row, {}, None)
    freeze = "这条链上的池暂停常规新操作，仓位不动；更严重的风控要求撤出时照常撤出"
    assert (described["title"], described["body"]) == (zh_title, f"{zh_body}。{freeze}")
    assert "全局" not in described["title"] and "PRIVATE" not in json.dumps(described) and "0xabc" not in json.dumps(described)
    store = store_for(tmp_path, events=[row])
    path = tmp_path / "api.json"
    path.write_text(json.dumps(api(store)))
    trees = run_node(TREES, path)
    # The rendered words never carry it (the API's legacy raw `detail` / `summary` fields are not read by the page).
    assert not any("PRIVATE" in text or "0xabc" in text for lang in ("zh", "en") for _, text in trees[lang])
    out = render(store, tmp_path)
    assert not any("PRIVATE" in out[lang][page]["all"] for lang in ("zh", "en") for page in ("home", "inbox"))
    assert any(text.startswith(f"{en_title} | ") and "an exit required by a more serious risk control still happens" in text
               for _, text in trees["en"])
    assert not any("All slots" in text and "Price data out of date" in text for _, text in trees["en"])


def test_chain_fields_of_feed_and_rpc_events_use_the_allowlist():
    for kind in ("feed_stale", "feed_recovered", "rpc_error_burst"):
        for chain, shown in (("bsc", "BSC"), ("PRIVATE_CHAIN_0xabc", "链上数据"), (None, "链上数据"), ({"x": 1}, "链上数据")):
            described = describe({"kind": kind, "chain": chain, "age_s": 901}, {}, None)
            text = described["title"] + described["body"]
            assert shown in text and "PRIVATE" not in json.dumps(described) and "'x'" not in text, (kind, chain, text)


@pytest.mark.parametrize("alert", [{}, {**ALERT, "ts": None}, {**ALERT, "drawdown": "13%"}, {**ALERT, "threshold": None},
                                   {k: v for k, v in ALERT.items() if k != "drawdown"}])
def test_an_incomplete_drawdown_alert_is_unknown(tmp_path, alert):
    store = store_for(tmp_path, owner={"portfolio_drawdown_alert": alert, "live_slot_risk": LIVE_RISK})
    result = store.controls()
    assert not result["available"] and "portfolio_drawdown_alert" in result["error"]
    out = render(store, tmp_path)
    assert "无法确认待办" in out["zh"]["inbox"]["all"] and not any("组合回撤提醒" in text for text in out["zh"]["inbox"]["todo"])


@pytest.mark.parametrize("field,bad", [("slot", "PRIVATE_SLOT"), ("slot", None), ("scale", "k9999"), ("scale", 7),
                                       ("arm", "PRIVATE_ARM"), ("arm", None)])
def test_live_slot_risk_only_passes_known_values(tmp_path, field, bad):
    store = store_for(tmp_path, owner={"live_slot_risk": {**LIVE_RISK, field: bad}})
    result = store.controls()
    assert result["available"] and any(f"live_slot_risk.{field}" in w for w in result["warnings"])
    risk = result["data"]["live_slot_risk"]
    if field == "slot":
        assert risk is None
    else:
        assert risk[field] is None and risk["slot"] == "main" and risk["drawdown"] == LIVE_RISK["drawdown"]
    assert "PRIVATE" not in json.dumps(store.controls()) and "k9999" not in json.dumps(store.controls())
    out = render(store, tmp_path)
    if field == "slot":
        assert "还没有数据" in out["zh"]["home"]["risk"]
    else:
        # The basis line names the size only when size and arm are both known.
        assert "3.21%" in out["zh"]["home"]["risk"] and "在用方案的槽权益算" not in out["zh"]["home"]["risk"]


# ---------- R4: the public API carries no runner text (detail / summary / error / reason / why / tx hashes) ----------

ADDR, TX, URL = "0x1234567890abcdef1234567890abcdef12345678", "0x" + "ab" * 32, "https://evil.example/leak?k=1"
RAW_TEXT = f"boom at {ADDR} tx {TX} see {URL}"
R4_ROWS = [
    # (row, expected Chinese body, expected English body) — every category of event that used to show runner text
    ({"kind": "step_error", "error": f"ValueError: {RAW_TEXT}"}, "错误类型 ValueError，详情见日志", "Error type ValueError; details are in the log"),
    ({"kind": "step_error", "error": f"{ADDR}: {RAW_TEXT}"}, "详情见日志", "Details are in the log"),
    ({"kind": "universe_error", "error": f"HTTP 500 from {URL}"}, "详情见日志", "Details are in the log"),
    ({"kind": "universe_error", "error": f"Timeout_Error: {RAW_TEXT}"}, "详情见日志", "Details are in the log"),
    ({"kind": "brand_new_kind", "detail": RAW_TEXT, "error": RAW_TEXT}, "详情见日志", "Details are in the log"),
    ({"kind": "live_error", "action": "open", "error": f"RuntimeError: {RAW_TEXT}", "broadcasts": 1, "paused": False},
     "错误类型 RuntimeError，详情见日志", "Error type RuntimeError; details are in the log"),
    ({"kind": "live_error", "why": RAW_TEXT}, "详情见日志", "Details are in the log"),
    ({"kind": "live_book_error", "action": "exit", "error": f"KeyError: {RAW_TEXT}"}, "错误类型 KeyError，详情见日志",
     "Error type KeyError; details are in the log"),
    ({"kind": "live_exit", "why": f"halted {RAW_TEXT}", "tx_hashes": [TX], "position": {"pool": ADDR}}, "详情见日志", "Details are in the log"),
    ({"kind": "live_daily", "date": "2026-10-23", "pnl_usd": -1.93, "deviation_usd": 0.05, "detail": RAW_TEXT},
     "真钱当天损益 −$1.93，与纸面偏差 $0.05", "Real money's P&L for the day −$1.93, gap vs. paper $0.05"),
    ({"kind": "runner_stop", "reason": RAW_TEXT}, "详情见日志", "Details are in the log"),
    ({"kind": "runner_stop", "reason": "deadline"}, "到了设定的运行时长", "Reached its set running time"),
    ({"kind": "weekly_report", "week": RAW_TEXT, "path": f"/tmp/{ADDR}.md"}, "", ""),
    ({"kind": "kill_event", "pool": None, "trigger": "brand_new_trigger", "level": "exit_slot", "value": 1, "threshold": 2,
      "detail": RAW_TEXT}, "风控提醒，详情见日志。已撤出这个池", "Risk alert; details are in the log. Exited this pool"),
    ({"kind": "slot_switch", "slot": "satellite", "prev": SATELLITE_POOL, "pool": SATELLITE_POOL, "reason": RAW_TEXT},
     "原因：详情见日志", "Reason: Details are in the log"),
    ({"kind": "owner_action", "action": RAW_TEXT, "target": "main", "outcome": RAW_TEXT, "reason": RAW_TEXT},
     "结果 详情见日志", "Result: Details are in the log"),
]


def test_no_runner_text_from_store_to_pages(tmp_path):
    rows = [{"ts": 1792843200 - i, "iso": f"2026-10-24T12:{i:02d}:00Z", **row} for i, (row, _, _) in enumerate(R4_ROWS)]
    store = store_for(tmp_path, events=rows)
    alerts = store.alerts()
    published = json.dumps(alerts, ensure_ascii=False)
    for leak in (ADDR, TX, URL, "evil.example", "boom at"):
        assert leak not in published, leak
    items = alerts["data"]["items"]
    assert all("detail" not in item and "summary" not in item for item in items)
    data = api(store)
    path = tmp_path / "api.json"
    path.write_text(json.dumps(data))
    trees = run_node(TREES, path)
    for (row, zh_body, en_body) in R4_ROWS:
        if not zh_body:
            continue
        assert any(text.endswith(f" | {zh_body}") for _, text in trees["zh"]), (row["kind"], zh_body)
        assert any(text.endswith(f" | {en_body}") for _, text in trees["en"]), (row["kind"], en_body)
    assert any(text.startswith("未知事件 | ") for _, text in trees["zh"]) and any(text.startswith("Unknown event | ") for _, text in trees["en"])
    for lang in ("zh", "en"):
        assert not any(leak in text for _, text in trees[lang] for leak in (ADDR, TX, URL, "boom at", "brand_new"))
    out = render(store, tmp_path)
    for lang in ("zh", "en"):
        for page in ("home", "inbox"):
            text = out[lang][page]["all"]
            assert not any(leak in text for leak in (ADDR, TX, URL, "boom at", "brand_new")), (lang, page)
