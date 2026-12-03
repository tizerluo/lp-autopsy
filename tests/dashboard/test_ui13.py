"""UI-T13 (queue item Q8): the candidate pool watch page, the Main slot's old-vs-new rules comparison on the research
page, and「自 X 起，持续中」for decisions the management rules log once per state.

Sources checked (read-only): lpbot observe/process.py `_summary` / `status` / `_annotate_same_ranges`,
observe/selection.py, config/observation.yaml, paper/management.py:389-403, paper/engine.py:1100-1153,
reports/p1-main-oos-2026-11-04.md.
"""

import json
import math
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lpbot.dashboard.humanize import decision
from lpbot.dashboard.loaders import Paths, Store
from .test_ui8 import BANNED_EN, CJK, run_node

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT.parent / "reports/p1-main-oos-2026-11-04.md"
NOW = datetime(2026, 11, 8, 13, 50, tzinfo=UTC)  # the fixtures are from 11-08 13:47Z


def store_at(tmp, now=NOW, observe=None, oos=None, status="status_live_1108.json"):
    for path in (ROOT / "fixtures/dashboard").iterdir():
        shutil.copyfile(path, tmp / path.name)
    shutil.copyfile(ROOT / "fixtures/dashboard_data/tournament.json", tmp / "tournament.json")
    shutil.copyfile(ROOT / "fixtures/dashboard_data/decisions.json", tmp / "decisions.json")
    shutil.copyfile(ROOT / "fixtures/dashboard_data/main_oos.json", tmp / "main_oos.json")
    if observe is not None:
        raw = json.loads((tmp / "observe_status.json").read_text())
        observe(raw)
        (tmp / "observe_status.json").write_text(json.dumps(raw))
    if oos is not None:
        raw = json.loads((tmp / "main_oos.json").read_text())
        oos(raw)
        (tmp / "main_oos.json").write_text(json.dumps(raw))
    return Store(Paths(status=tmp / status, alerts=tmp / "alerts.log", live_status=tmp / "live_status.json",
                       recon=tmp / "recon_daily.jsonl", books_dir=tmp, decisions=tmp / "decisions.json",
                       tournament=tmp / "tournament.json", portfolio_daily=tmp / "portfolio_daily.jsonl",
                       observe_status=tmp / "observe_status.json", main_oos=tmp / "main_oos.json"), now=lambda: now)


def episode(data, name):
    return next(e for e in data["episodes"] if e["name"] == name)


def book(ep, arm, scale="usd1000"):
    return next(b for b in ep["books"] if b["arm"] == arm and b["scale"] == scale)


# ---------- ① the observation loader ----------

def test_observe_counts_order_and_public_fields(tmp_path):
    response = store_at(tmp_path).observe()
    assert response["available"] and response["warnings"] == []
    d = response["data"]
    assert (d["active"], d["retired"], d["stopped"]) == (12, 5, 0)
    assert d["since"] == "2026-11-04T11:10:00Z" and d["freshness"]["stale"] is False
    assert d["read_errors"] == 68 and d["failed_scans"] == 1
    assert 3.0 < d["max_days"] < 3.2
    # Running pools in admission order first, then retired ones, newest retirement first.
    status = [e["status"] for e in d["episodes"]]
    assert status == ["active"] * 12 + ["retired"] * 5
    running = [e["entered_iso"] for e in d["episodes"][:12]]
    retired = [e["retired_iso"] for e in d["episodes"][12:]]
    assert running == sorted(running) and retired == sorted(retired, reverse=True)
    assert {e["retire_reason"] for e in d["episodes"][12:]} == {"dropped"}
    # Each pool runs three range groups at two sizes; nothing but the projected fields leaves the server.
    assert all({(b["arm"], b["scale"]) for b in e["books"]} == {(a, s) for a in ("primary", "ultra", "ultra01")
                                                                  for s in ("usd1000", "usd90")} for e in d["episodes"])
    body = json.dumps(response)
    for private in ('"mark"', '"a0"', '"liq"', '"selection"', '"replay_health"', '"kill_log"', '"window"', "logs_batch"):
        assert private not in body, private


def test_observe_money_fields_follow_the_window(tmp_path):
    d = store_at(tmp_path).observe()["data"]
    raw = json.loads((ROOT / "fixtures/dashboard/observe_status.json").read_text())
    source = next(e for e in raw["episodes"] if e["name"] == "GME / WETH 0.05%")
    window = next(b for b in source["books"] if b["arm"] == "ultra" and b["scale"] == "usd1000")["window"]
    projected = book(episode(d, "GME / WETH 0.05%"), "ultra")
    # total = equity − deposited (dollar P&L), net = equity − just holding (process.py:475-500)
    for key in ("total", "total_pct", "net", "net_pct", "fees", "costs"):
        assert projected[key] == window[key], key
    assert projected["total"] < projected["net"] < 0  # a falling price: dollar loss is bigger than the loss vs. holding
    # FIL / WBNB only deposited $902.27 of its $1000 (the page shows the deposit, not a reason).
    fil = book(episode(d, "FIL / WBNB 0.05%"), "primary")
    assert fil["allocation_usd"] == 1000.0 and round(fil["deposited_usd"], 2) == 902.27


def test_same_range_flag_is_kept_but_only_means_the_current_range(tmp_path):
    d = store_at(tmp_path).observe()["data"]
    gld = episode(d, "GLD / USDG 0.05%")
    narrow, ultra = book(gld, "ultra01"), book(gld, "ultra")
    assert narrow["same_range_as"] == "ultra" and narrow["range"] == ultra["range"]
    # Same range now, different history: the figures differ, so the page must not call them one result.
    assert narrow["total"] != ultra["total"]
    assert book(gld, "ultra")["same_range_as"] is None and book(gld, "primary")["same_range_as"] is None


def test_categories_come_from_the_scanner_hints(tmp_path):
    d = store_at(tmp_path).observe()["data"]
    assert episode(d, "USD1 / WBNB 0.01%")["category"] == "stable"
    assert episode(d, "SPY / WETH 0.05%")["category"] == "stock"
    assert episode(d, "DOT / WBNB 0.25%")["category"] == "coin"
    groups = {row["key"]: row for row in d["summary"]["category"]}
    assert {k: v["pools"] for k, v in groups.items()} == {"coin": 5, "stable": 1, "stock": 11}
    assert {row["key"]: row["pools"] for row in d["summary"]["chain"]} == {"bsc": 10, "robinhood": 7}


def test_summary_is_a_plain_average_of_every_book(tmp_path):
    d = store_at(tmp_path).observe()["data"]
    for by in ("category", "chain"):
        for row in d["summary"][by]:
            members = [e for e in d["episodes"] if (e[by] or "unknown") == row["key"]]
            for scale, arms in row["cells"].items():
                for arm, cell in arms.items():
                    books = [book(e, arm, scale) for e in members]
                    assert cell["n"] == len(books)
                    assert cell["total"] == pytest.approx(sum(b["total"] for b in books) / len(books))
                    assert cell["total_pct"] == pytest.approx(sum(b["total_pct"] for b in books) / len(books))
                    assert cell["net_pct"] == pytest.approx(sum(b["net_pct"] for b in books) / len(books))


def stop_one(raw):
    target = next(e for e in raw["episodes"] if e["name"] == "SPY / WETH 0.05%")
    target["data_gap"] = [{"pool": target["pool"], "from_block": 1, "to_block": 2, "reason": "logs"}]
    target["accounting_stopped"] = True
    other = next(e for e in raw["episodes"] if e["name"] == "AAPL / WETH 0.05%")
    other["replay_health"]["x"] = {"unmatched": 3}
    other["fee_mismatches"] = 2


def test_stopped_accounts_come_first_and_are_counted(tmp_path):
    d = store_at(tmp_path, observe=stop_one).observe()["data"]
    assert d["stopped"] == 1 and d["episodes"][0]["name"] == "SPY / WETH 0.05%"
    first = d["episodes"][0]
    assert first["stopped"] is True and first["gaps"] == 1 and first["data_cutoff_iso"]
    aapl = episode(d, "AAPL / WETH 0.05%")
    assert aapl["unmatched"] == 3 and aapl["fee_mismatches"] == 2 and aapl["stopped"] is False


def test_a_gap_alone_also_stops_the_accounts(tmp_path):
    def gap_only(raw):
        raw["episodes"][0]["data_gap"] = [{"pool": "p", "from_block": 1, "to_block": 2, "reason": "x"}]
    assert store_at(tmp_path, observe=gap_only).observe()["data"]["stopped"] == 1


@pytest.mark.parametrize("change,reason", [
    (lambda raw: raw.update(observation_only=False), "observation_only"),
    (lambda raw: raw.update(episodes={}), "episodes"),
])
def test_observe_refuses_the_wrong_file(tmp_path, change, reason):
    response = store_at(tmp_path, observe=change).observe()
    assert response["available"] is False and reason in response["error"]


def test_bad_books_and_episodes_are_skipped_with_a_warning(tmp_path):
    def damage(raw):
        raw["episodes"][0]["books"][0]["arm"] = "mystery"
        raw["episodes"][1] = "not an episode"
    response = store_at(tmp_path, observe=damage).observe()
    assert response["available"] and len(response["data"]["episodes"]) == 16
    assert response["warnings"] == ["候选池观察跳过 2 条格式不对的记录"]


def test_old_observe_status_is_stale(tmp_path):
    response = store_at(tmp_path, now=datetime(2026, 11, 8, 14, 10, tzinfo=UTC)).observe()
    assert response["data"]["freshness"]["stale"] is True and "候选池观察" in response["warnings"][0]


# ---------- ② the Main slot comparison file: numbers copied from the report ----------

EXPECTED_ROWS = [  # reports/p1-main-oos-2026-11-04.md「结果」table, in order
    (2.87, 29.15, -0.43, 3.22, 1.31, 2.75, 2.10, 1.91),
    (3.40, 34.46, 0.10, 4.40, 1.81, 2.21, 2.53, 2.31),
    (3.22, None, -0.08, 4.08, 1.89, 2.21, 2.73, 2.49),
    (3.40, None, 0.10, 4.40, 1.81, 2.21, 2.53, None),
]
FIELDS = ("usd1000_pct", "usd1000_usd", "net_pct", "fees_pct", "costs_pct", "max_drawdown_pct", "usd90_pct", "usd90_usd")


def test_oos_numbers_are_the_reports(tmp_path):
    d = store_at(tmp_path).oos()["data"]
    assert [tuple(row[f] for f in FIELDS) for row in d["rows"]] == EXPECTED_ROWS
    assert [row["pick"] for row in d["rows"]] == [False, True, False, False]
    assert d["window"] == {"start": "2026-10-23T04:40:00Z", "end": "2026-11-04T12:10:00Z", "days": 12.3}
    assert d["adopted_since"] == "2026-11-04T14:00:00Z"
    assert d["daily"]["current"] == [1.11, 0.78, 0.58, 1.12, 2.17, 1.10, 2.13, 2.04, 2.04, 2.04, 1.68, 1.90, 2.87]
    assert d["daily"]["recommended"] == [1.11, 1.08, 1.00, 1.67, 2.16, 2.65, 3.20, 2.62, 2.62, 2.62, 2.21, 2.43, 3.40]
    # 11 days ahead, 2 level (day 1 the same, day 5 −0.01), as the report says.
    diffs = [round(r - c, 2) for c, r in zip(d["daily"]["current"], d["daily"]["recommended"])]
    assert sum(x > 0 for x in diffs) == 11 and diffs[0] == 0 and diffs[4] == -0.01
    assert "+0.10%" in d["summary"]["zh"] and "−0.43%" in d["summary"]["zh"] and "11 天领先、2 天持平" in d["summary"]["zh"]
    assert "11-04 UTC 14:00 起生效" in d["decision"]["zh"]
    limits = " ".join(item["zh"] for item in d["limitations"])
    assert "约 12 天" in limits and "没起作用" in limits and "$200" in limits and "±$0.08" in limits


@pytest.mark.skipif(not REPORT.exists(), reason="the report lives outside the worktree")
def test_oos_file_matches_the_report_text():
    report = REPORT.read_text()
    table = report.split("## 结果")[1].split("**逐日累计")[0]
    cells = [line.split("|")[2:-1] for line in table.splitlines() if line.startswith("| ") and "---" not in line][1:]
    rows = json.loads((ROOT / "fixtures/dashboard_data/main_oos.json").read_text())["rows"]
    assert len(cells) == len(rows)
    for cell, row in zip(cells, rows):
        line = " ".join(cell).replace("**", "")
        found = [float(x.replace("−", "-")) for x in re.findall(r"[−+-]?\d+\.\d+", line)]
        mine = [row[f] for f in FIELDS if row[f] is not None]
        assert sorted(abs(x) for x in found) == sorted(abs(x) for x in mine), (line, mine)
    daily = report.split("**逐日累计")[1]
    for key, label in (("current", "现行"), ("recommended", "推荐")):
        line = next(l for l in daily.splitlines() if l.startswith(f"| {label} |"))
        values = json.loads((ROOT / "fixtures/dashboard_data/main_oos.json").read_text())["daily"][key]
        assert [float(x) for x in line.split("|")[2].split(",")] == values


@pytest.mark.parametrize("change,needle", [
    (lambda raw: raw.update(schema="other"), "lpbot-main-oos/1"),
    (lambda raw: raw["daily"]["current"].pop(), "天数不一样"),
    (lambda raw: raw["rows"][0].update(net_pct="x"), "rows.net_pct"),
])
def test_oos_file_is_checked(tmp_path, change, needle):
    response = store_at(tmp_path, oos=change).oos()
    assert response["available"] is False and needle in response["error"]


# ---------- ③ decisions the management rules log once per state ----------

def test_ongoing_only_for_management_holds_refusals_and_blocks():
    slots = json.loads((ROOT / "fixtures/dashboard/status_live_1108.json").read_text())["slots"]
    main, satellite, stock = (decision(slots[s]["last_decision"]) for s in ("main", "satellite", "stock"))
    assert main["ongoing"] is True and main["iso"] == "2026-11-05T14:20:00Z" and main["action"] == "hold"
    assert satellite["ongoing"] is True and satellite["action"] == "blocked"
    # The stock slot is on the legacy daily rule, which logs every check: its time is the latest check, not a start.
    assert stock["ongoing"] is False and stock["iso"] == "2026-11-08T00:00:00Z"
    refused = {"ts": 1, "action": "remint", "trigger": "management_check", "outcome": "refused: payback"}
    assert decision(refused)["ongoing"] is True
    assert decision({"ts": 1, "action": "remint", "trigger": "management_check", "outcome": "remint"})["ongoing"] is False
    assert decision({"ts": 1, "action": "blocked", "reason": "KS entry restricted"})["ongoing"] is False  # engine.py:1107


# ---------- pages (Chinese and English) ----------

RENDER = r"""
const [shim, base, file, lang, pages] = process.argv.slice(1);
await import(shim);
const fixed = Date.parse("2026-11-08T13:50:00Z");
Date.now = () => fixed;
(await import(base + "/js/i18n.js")).setLang(lang);
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const out = {};
for (const page of pages.split(",")) {
  const { render } = await import(`${base}/js/pages/${page}.js`);
  const root = document.createElement("main");
  root.append(...render(data, { rerender() {} }));
  const has = (n, c) => n.className.split(" ").includes(c);
  const raw = (node, skip) => node.nodeType === 3 ? node.data : skip(node) ? "" : node.childNodes.map((c) => raw(c, skip)).join(" ");
  const text = (node, skip) => raw(node, skip).replace(/\s+/g, " ").trim();
  out[page] = {
    all: text(root, () => false), visible: text(root, (n) => has(n, "popover")),
    terms: root.querySelectorAll("[data-term]").flatMap((n) => n.dataset.term.split(" ")),
    cards: root.querySelectorAll(".card").map((n) => text(n, (m) => has(m, "popover"))),
    errors: root.querySelectorAll(".notice.error").map((n) => text(n, () => false)),
    decisions: root.querySelectorAll(".decision").map((n) => text(n, () => false)),
  };
}
console.log(JSON.stringify(out));
"""
ROUTES = ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls", "health", "observe", "oos")


def rendered(tmp_path, lang, pages="observe,research,positions", **kwargs):
    store = store_at(tmp_path, **kwargs)
    path = tmp_path / f"api-{lang}.json"
    path.write_text(json.dumps({route: getattr(store, route)() for route in ROUTES}))
    return run_node(RENDER, path, lang, pages)


@pytest.fixture(scope="module")
def zh(tmp_path_factory):
    return rendered(tmp_path_factory.mktemp("zh"), "zh")


@pytest.fixture(scope="module")
def en(tmp_path_factory):
    return rendered(tmp_path_factory.mktemp("en"), "en")


def test_observe_page_explains_its_terms_and_shows_both_figures(zh):
    page = zh["observe"]
    assert {"observe", "ultra"} <= set(page["terms"])
    for words in ("不花钱", "常规区间", "±0.05%", "±0.01%", "数据还少，只看趋势", "按池类", "超窄区间有没有用",
                  "实际存入 $902.27", "读取出错累计 68 次、扫描失败 1 轮", "已退榜的 5 个池（退榜时的最终账）"):
        assert words in page["visible"], words
    # Dollar P&L first, then vs. just holding, inside every range group row.
    gme = next(c for c in page["cards"] if c.startswith("GME / WETH 0.05%"))
    assert gme.index("−$134.62") < gme.index("相对一直拿着计价币 −$59.27")
    assert "不是两种币各一半" in gme and "本期计价币价值变化 −7.54%" in gme
    # Same range now ≠ same results: the note says only that, and both figures stay.
    gld = next(c for c in page["cards"] if c.startswith("GLD / USDG 0.05%"))
    assert "现在的区间取整后与 ±0.05% 相同" in gld and "−$21.80" in gld and "−$17.88" in gld
    assert "一模一样" not in page["all"] and "结果相同" not in page["all"]
    # No field names or arm codes on the Chinese page.
    for code in ("usd1000", "usd90", "ultra01", "primary", "same_range_as", "accounting_stopped", "data_gap", "dropped"):
        assert code not in page["visible"], code


def test_stopped_accounts_are_impossible_to_miss(tmp_path):
    page = rendered(tmp_path, "zh", pages="observe", observe=stop_one)["observe"]
    assert page["cards"][1].startswith("SPY / WETH 0.05%")  # cards[0] is the summary
    assert "账停了" in page["cards"][1] and page["errors"] and "1 段缺口，账停了" in page["errors"][0]
    aapl = next(c for c in page["cards"] if c.startswith("AAPL / WETH 0.05%"))
    assert "3 笔链上记录对不上" in aapl and "手续费核对有 2 次不符" in aapl


def test_research_page_shows_the_main_slot_comparison_first(zh):
    page = zh["research"]
    first = page["cards"][0]
    assert first.startswith("主槽新旧规则对比（样本外）") and "已采用" in first
    for words in ("+0.10%", "−0.43%", "+$34.46", "+$29.15", "最大回撤 2.75%", "约 12.3 天",
                  "11-04 UTC 14:00 起生效", "要注意", "没起作用"):
        assert words in first, words
    assert re.search(r"\$90 档 \+2\.53% ?（ ?\+\$2\.31 ?）", first) and re.search(r"\$90 档 \+2\.53%(?! ?（)", first)


def test_positions_say_since_when_for_ongoing_states(zh, en):
    main, satellite, stock = zh["positions"]["decisions"]
    assert "自" in main and "起（每 5 分钟复查，持续中）" in main
    assert "起（每 5 分钟复查，持续中）" in satellite
    assert "持续中" not in stock
    assert "Since" in en["positions"]["decisions"][0] and "still in effect" in en["positions"]["decisions"][0]


@pytest.mark.parametrize("page", ["observe", "research"])
def test_english_pages_have_no_chinese_or_codes(en, page):
    out = en[page]
    assert not CJK.search(out["all"]), out["all"][max(0, CJK.search(out["all"]).start() - 60):][:120]
    for pattern in BANNED_EN + [r"\b(?:usd1000|usd90|ultra01|same_range_as|accounting_stopped|data_gap)\b"]:
        match = re.search(pattern, out["all"])
        assert not match, (page, pattern, out["all"][max(0, match.start() - 40):match.end() + 40])
    if page == "observe":
        assert re.search(r"\bprimary\b", out["visible"]) is None
        assert {"observe", "ultra"} <= set(out["terms"])
        assert "Its current range, once snapped to ticks, is the same as ±0.05%" in out["visible"]


def test_research_without_the_comparison_route_is_unchanged(tmp_path):
    # Older inputs with no /api/oos (the UI-T8 golden snapshot) render no comparison card at all.
    store = store_at(tmp_path)
    path = tmp_path / "old.json"
    path.write_text(json.dumps({route: getattr(store, route)() for route in ROUTES if route != "oos"}))
    page = run_node(RENDER, path, "zh", "research")["research"]
    assert not page["cards"][0].startswith("主槽新旧规则对比")


def test_missing_comparison_file_says_so(tmp_path):
    store = store_at(tmp_path)
    (tmp_path / "main_oos.json").unlink()
    path = tmp_path / "missing.json"
    path.write_text(json.dumps({route: getattr(store, route)() for route in ROUTES}))
    page = run_node(RENDER, path, "zh", "research")["research"]
    assert page["cards"][0].startswith("主槽新旧规则对比") and "缺少文件 main_oos.json" in page["cards"][0]


# ---------- R2: what "vs. holding" means on the candidate pool page; research no longer contradicts itself ----------

def flat_weth(raw):
    """Review case: a WETH pool whose quote coin did not move this period (net = total, hodl 0 in every book)."""
    target = next(e for e in raw["episodes"] if e["name"] == "GME / WETH 0.05%")
    for b in target["books"]:
        b["window"].update(hodl=0.0, hodl_pct=0.0, net=b["window"]["total"], net_pct=b["window"]["total_pct"])


def test_quote_basis_never_names_or_classifies_the_coin(tmp_path):
    # status.json has no token metadata: only figures that agree across books are reported (UI-T13 R3).
    d = store_at(tmp_path).observe()["data"]
    assert all(set(e["quote"]) == {"same", "change_pct"} for e in d["episodes"])
    spy = episode(d, "SPY / USDG 0.05%")["quote"]  # a real USDG pool: the two figures really are the same
    assert spy == {"same": True, "change_pct": 0.0}
    gme = episode(d, "GME / WETH 0.05%")["quote"]
    assert gme["same"] is False and round(gme["change_pct"], 2) == -7.54
    usd1 = episode(d, "USD1 / WBNB 0.01%")["quote"]
    assert usd1["same"] is False and usd1["change_pct"] is not None


@pytest.mark.parametrize("change,same,pct", [
    (flat_weth, True, 0.0),  # merged, but only as "the two figures are the same", never as "a dollar stablecoin"
    (lambda raw: next(e for e in raw["episodes"] if e["name"] == "SPY / USDG 0.05%")["books"].pop(), False, 0.0),
    (lambda raw: next(e for e in raw["episodes"] if e["name"] == "SPY / USDG 0.05%")["books"][2].update(window=None), False, 0.0),
    (lambda raw: next(e for e in raw["episodes"] if e["name"] == "SPY / USDG 0.05%")["books"][1]["window"].update(hodl_pct=0.5), True, None),
])
def test_merge_needs_every_book_and_the_change_needs_agreement(tmp_path, change, same, pct):
    name = "GME / WETH 0.05%" if change is flat_weth else "SPY / USDG 0.05%"
    quote = episode(store_at(tmp_path, observe=change).observe()["data"], name)["quote"]
    assert quote["same"] is same and quote["change_pct"] == pct


def test_observe_page_says_vs_holding_the_quote_coin(zh, en, tmp_path):
    page = zh["observe"]
    assert "相对拿着不动" not in page["visible"], "the main engine's two-coin basis must not be implied here"
    for claim in ("美元稳定币", "计价币 USDG", "计价币 WETH", "计价币 WBNB", "计价币 USD1"):
        assert claim not in page["visible"], claim
    spy = next(c for c in page["cards"] if c.startswith("SPY / USDG 0.05%"))
    assert "本期这两项数值相同，下面只列美元损益" in spy and "相对一直拿着计价币 −$" not in spy
    usd1 = next(c for c in page["cards"] if c.startswith("USD1 / WBNB 0.01%"))
    assert "本期这两项数值相同" not in usd1 and "相对一直拿着计价币" in usd1
    assert "混合了各池不同的计价币" in page["cards"][0]
    assert "vs. just holding" not in en["observe"]["visible"].lower() and "dollar stablecoin" not in en["observe"]["visible"]
    flat = rendered(tmp_path, "zh", pages="observe", observe=flat_weth)["observe"]
    card = next(c for c in flat["cards"] if c.startswith("GME / WETH 0.05%"))
    assert "本期这两项数值相同" in card and "美元稳定币" not in card and "本期计价币价值变化 0.00%" in card


# ---------- R3: sums that overflow, counters out of range, serialisation that can't fail silently ----------

def huge_totals(raw):
    for e in raw["episodes"]:
        for b in e["books"]:
            b["window"]["total"] = 1e308


def test_averages_of_huge_finite_values_stay_finite_or_empty(tmp_path):
    response = store_at(tmp_path, observe=huge_totals).observe()
    assert response["available"]
    cells = [c for g in response["data"]["summary"]["chain"] for arms in g["cells"].values() for c in arms.values()]
    assert all(c["total"] is None or math.isfinite(c["total"]) for c in cells)
    json.dumps(response, allow_nan=False)


def test_a_mean_that_overflows_is_left_empty_with_a_warning(tmp_path):
    def opposite(raw):  # 1e308 and −1e308 in one group: the running mean's step overflows
        pools = [e for e in raw["episodes"] if e["pool"].startswith("bsc:")]
        for n, e in enumerate(pools):  # alternate by pool, so each (range group, size) cell sees both signs
            for b in e["books"]:
                b["window"]["total"] = 1.7e308 if n % 2 else -1.7e308
    response = store_at(tmp_path, observe=opposite).observe()
    cells = [c for g in response["data"]["summary"]["chain"] if g["key"] == "bsc" for arms in g["cells"].values() for c in arms.values()]
    assert any(c["total"] is None for c in cells) and all(c["total"] is None or math.isfinite(c["total"]) for c in cells)
    assert "候选池观察里「分组平均」有数值超出合理范围，已按未知处理" in response["warnings"]
    json.dumps(response, allow_nan=False)


def test_counters_out_of_range_are_unknown_not_inf(tmp_path):
    def counters(raw):
        raw["errors"]["bsc:head"] = 1e308
        raw["failed_scans"]["robinhood"] = 2 ** 80
        first = raw["episodes"][0]
        next(iter(first["replay_health"].values()))["unmatched"] = 1e308
        first["fee_mismatches"] = 1e308
    response = store_at(tmp_path, observe=counters).observe()
    d = response["data"]
    assert d["read_errors"] == 64 and d["failed_scans"] == 1  # the odd ones are left out, the rest still add up
    assert d["episodes"][0]["unmatched"] == 0 and d["episodes"][0]["fee_mismatches"] == 0
    for label in ("读取错误次数", "扫描失败次数", "重放对不上的笔数", "手续费核对次数"):
        assert sum(label in w for w in response["warnings"]) == 1, label
    json.dumps(response, allow_nan=False)


def test_unserialisable_payload_degrades_to_an_envelope_not_an_empty_reply():
    from types import SimpleNamespace
    from .conftest import MemoryConnection
    from lpbot.dashboard.server import make_handler

    class Broken:
        def observe(self):
            return {"available": True, "data": {"x": float("inf")}, "error": None, "warnings": [], "error_t": None, "warnings_t": []}

    connection = MemoryConnection(b"GET /api/observe HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
    make_handler(Broken())(connection, ("127.0.0.1", 12345), SimpleNamespace())
    head, _, body = connection.output.getvalue().partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.0 200") or head.startswith(b"HTTP/1.1 200")
    data = json.loads(body)
    assert data["available"] is False and "无法输出的数值（ValueError）" in data["error"]
    assert data["error_t"]["key"] == "msg.unavailable"


def test_research_page_no_longer_contradicts_itself(zh):
    page = zh["research"]
    main = next(c for c in page["cards"] if c.startswith("主槽 稳的币对"))
    assert "已采用" in main and "11-04 UTC 14:00 起主槽按推荐组的规则运行" in main and "3–5 天" not in main
    assert "还在规划" not in page["all"]
    assert "阶段 " not in page["all"]
