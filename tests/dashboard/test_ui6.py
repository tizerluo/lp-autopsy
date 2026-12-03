"""UI-T6: principal / current value / profit / rate / annualised / projection, real money and paper."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lpbot.dashboard.server import STATIC, parser
from .test_loaders import change

SHIM = Path(__file__).with_name("dom_shim.mjs")
SENTINEL = "PRIVATE-BOOK-VALUE-7731"


def run_node(script, *args):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", script, str(SHIM), "file://" + str(STATIC), *map(str, args)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# ---------- real money: only principal_usd / start_ts leave the private book ----------

def test_live_projects_only_principal_and_start_from_book(paths, store, http_request):
    live = store.live()["data"]
    assert live["principal_usd"] == 90.0 and live["start_ts"] == 1792286069
    def poison(raw):
        raw["book"].update(chain=SENTINEL, quote=SENTINEL, value_open=7731.5, n_actions=7731)
        raw["book"]["paper_open"]["pool"] = SENTINEL
    change(paths.live_status, poison)
    body = http_request("/api/overview")[2].decode()
    assert SENTINEL not in body and "7731" not in body
    for key in ("budget_usd", "opened_ts", "book", "loose", "basket", "paper_open", "value_open"):
        assert f'"{key}"' not in body, key
    assert '"principal_usd": 90.0' in body and '"start_ts": 1792286069' in body


@pytest.mark.parametrize("edit,warning", [
    (lambda raw: raw.pop("book"), "没有 book"),
    (lambda raw: raw["book"].update(budget_usd=0), "budget_usd"),
    (lambda raw: raw["book"].update(budget_usd="90"), "budget_usd"),
    (lambda raw: raw["book"].update(opened_ts=None), "opened_ts"),
])
def test_live_capital_missing_is_null_with_warning_never_inferred(paths, store, edit, warning):
    change(paths.live_status, edit)
    result = store.live()
    assert result["available"] is True
    capital = {key: result["data"][key] for key in ("principal_usd", "start_ts")}
    assert None in capital.values() and any(warning in w for w in result["warnings"])


def test_frontend_no_longer_infers_principal():
    model = (STATIC / "js/model.js").read_text()
    assert "export function principal(" not in model and "equity - evaluation.pnl_usd" not in model
    for page in (STATIC / "js/pages").glob("*.js"):
        assert "principal(" not in page.read_text().replace("Performance(", ""), page.name


# ---------- paper: lifetime (status.json) and portfolio_daily.jsonl, waiting gracefully ----------

def test_lifetime_is_allowlisted_per_scale_and_slot(paths, store):
    change(paths.status, lambda raw: raw["lifetime"]["k1000"]["portfolio"].update(secret=SENTINEL, wallet=SENTINEL))
    life = store.paper()["data"]["lifetime"]
    portfolio = life["k1000"]["data"]["portfolio"]
    assert set(portfolio) == {"start_iso", "days", "principal_usd", "equity_usd", "pnl_usd", "pnl_pct", "fees_usd", "costs_usd", "net_usd", "hodl_usd"}
    assert portfolio["principal_usd"] == 2500 and portfolio["start_iso"] == "2026-10-15T07:16:58Z"
    assert SENTINEL not in json.dumps(life)
    slots = store.slots()["data"]["items"]
    assert {item["slot"]: item["data"]["scales"]["k1000"]["lifetime"]["principal_usd"] for item in slots} == {"main": 1000, "satellite": 1000, "stock": 500}


def test_missing_lifetime_waits_without_failing(paths, store):
    change(paths.status, lambda raw: raw.pop("lifetime"))
    paper = store.paper()
    assert paper["available"] is True
    for scale in ("k1000", "dust"):
        block = paper["data"]["lifetime"][scale]
        assert block["available"] is False and "等待数据" in block["error"]
    assert all(item["data"]["scales"]["k1000"]["lifetime"] is None for item in store.slots()["data"]["items"])


def test_bad_lifetime_values_become_null(paths, store):
    change(paths.status, lambda raw: raw["lifetime"]["k1000"]["portfolio"].update(principal_usd="2500", days="7"))
    portfolio = store.paper()["data"]["lifetime"]["k1000"]["data"]["portfolio"]
    assert portfolio["principal_usd"] is None and portfolio["days"] is None and portfolio["equity_usd"] is not None


def test_portfolio_daily_reads_both_row_shapes_oldest_first(paths, store):
    rows = [json.loads(line) for line in paths.portfolio_daily.read_text().splitlines()]
    flat = dict(rows[-1])
    flat.update(flat.pop("scale"))
    flat.update(date="2026-10-23", ts=1792800000)
    rows[0]["scale"]["k1000"]["secret"] = SENTINEL
    paths.portfolio_daily.write_text("".join(json.dumps(r) + "\n" for r in [flat, *rows]) + "not json\n" + json.dumps({"date": "x"}) + "\n")
    daily = store.paper_daily()
    items = daily["data"]["items"]
    assert [item["date"] for item in items] == [f"2026-10-{d}" for d in range(15, 24)]
    assert items[-1]["k1000"]["equity_usd"] == rows[-1]["scale"]["k1000"]["equity_usd"]
    assert set(items[0]["k1000"]) == {"equity_usd", "principal_usd", "pnl_usd", "fees_usd", "costs_usd", "net_usd", "hodl_usd", "slots"}
    assert SENTINEL not in json.dumps(daily) and any("跳过" in w for w in daily["warnings"])


def test_missing_portfolio_daily_waits(paths, store):
    paths.portfolio_daily.unlink()
    daily = store.paper_daily()
    assert daily["available"] is False and "等待数据" in daily["error"]
    assert store.overview()["available"] is True


def test_cli_has_portfolio_daily_option():
    action = next(a for a in parser()._actions if a.dest == "portfolio_daily")
    assert action.option_strings == ["--portfolio-daily"] and "DASHBOARD_PORTFOLIO_DAILY" in action.help


# ---------- formulas (Node): profit, rate, simple annualisation, 30-day projection, 3-day threshold ----------

FORMULAS = r"""
const [shim, base] = process.argv.slice(1);
const model = await import(base + "/js/model.js");
const DAY = 86400000, t0 = Date.UTC(2026, 9, 1);
const daily = (n, perDay) => Array.from({ length: n }, (_, i) => ({ t: t0 + i * DAY, pnl: i * perDay }));
const pick = (p) => ({ pnl: p.pnl, pct: p.pct, annual: p.annual, feeApr: p.feeApr, projection: p.projection, basisDays: p.basisDays, enough: p.enough });
console.log(JSON.stringify({
  basic: pick(model.performance({ principal: 1000, equity: 1050, days: 10, fees: 20 })),
  tooFew: pick(model.performance({ principal: 1000, equity: 1050, days: 2.9, fees: 20 })),
  week: pick(model.performance({ principal: 1000, equity: 1000, days: 20, daily: [...daily(13, 1), ...daily(20, 5).slice(13).map((p, i) => ({ t: p.t, pnl: 12 + (i + 1) * 5 }))] })),
  short: pick(model.performance({ principal: 1000, equity: 1000, days: 5, daily: daily(4, 2) })),
  noSeries: pick(model.performance({ principal: 1000, equity: 1050, days: 10 })),
  noPrincipal: pick(model.performance({ principal: null, equity: 1050, days: 10, fees: 20 })),
  live: pick(model.livePerformance({ data: { principal_usd: 90, start_ts: 1792286069, data_iso: "2026-10-22T22:00:00Z", eval: { equity: 88.8, gas_usd: 0.29, net: 0.8 } } }, null)),
  liveNoPrincipal: pick(model.livePerformance({ data: { principal_usd: null, start_ts: null, data_iso: "2026-10-22T22:00:00Z", eval: { equity: 88.8, pnl_usd: -1.2 } } }, null)),
}));
"""


@pytest.fixture(scope="module")
def formulas():
    return run_node(FORMULAS)


def test_profit_rate_and_simple_annualisation(formulas):
    basic = formulas["basic"]
    assert basic["pnl"] == pytest.approx(50) and basic["pct"] == pytest.approx(5)
    assert basic["annual"] == pytest.approx(5 * 365 / 10) and basic["feeApr"] == pytest.approx(2 * 365 / 10)


def test_under_three_days_gives_no_annual_or_projection(formulas):
    assert formulas["tooFew"]["pct"] == pytest.approx(5)
    assert formulas["tooFew"]["annual"] is None and formulas["tooFew"]["projection"] is None and formulas["tooFew"]["enough"] is False


def test_projection_uses_last_seven_days_or_all_when_shorter(formulas):
    # Last 7 days rise $5/day (earlier $1/day): 30-day projection is $150, based on 7 days.
    assert formulas["week"]["projection"] == pytest.approx(150) and formulas["week"]["basisDays"] == pytest.approx(7)
    assert formulas["short"]["projection"] == pytest.approx(60) and formulas["short"]["basisDays"] == pytest.approx(3)
    # No daily snapshots: the whole run's average (50 over 10 days → 150 per 30 days).
    assert formulas["noSeries"]["projection"] == pytest.approx(150) and formulas["noSeries"]["basisDays"] == pytest.approx(10)


def test_no_principal_means_no_derived_figures(formulas):
    for case in ("noPrincipal", "liveNoPrincipal"):
        values = formulas[case]
        assert values["pnl"] is None and values["pct"] is None and values["annual"] is None and values["projection"] is None, case


def test_live_uses_book_principal(formulas):
    live = formulas["live"]
    assert live["pnl"] == pytest.approx(-1.2) and live["pct"] == pytest.approx(-1.2 / 90 * 100) and live["enough"] is True


# ---------- popover: createElement / textContent only, keyboard reachable, Esc and toggle ----------

POPOVER = r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const ui = await import(base + "/js/ui.js");
const a = ui.popover("明细", "甲", [ui.el("p", { text: "内容甲" })]);
const b = ui.popover("明细", "乙", [ui.el("p", { text: "内容乙" })]);
const [buttonA, panelA] = a.children, [buttonB, panelB] = b.children;
const out = { tag: buttonA.tagName, type: buttonA.getAttribute("type"), controls: buttonA.getAttribute("aria-controls") === panelA.getAttribute("id"),
  role: panelA.getAttribute("role"), initiallyHidden: panelA.hidden, expanded0: buttonA.getAttribute("aria-expanded") };
buttonA.dispatch("click");
out.openA = !panelA.hidden && buttonA.getAttribute("aria-expanded") === "true" && ui.isPopoverOpen();
buttonB.dispatch("click");
out.onlyOne = panelA.hidden && !panelB.hidden;
panelB.dispatch("keydown", { key: "Escape" });
out.escClosed = panelB.hidden && buttonB.getAttribute("aria-expanded") === "false" && document.activeElement === buttonB && !ui.isPopoverOpen();
buttonA.dispatch("click"); buttonA.dispatch("click");
out.toggled = panelA.hidden;
console.log(JSON.stringify(out));
"""


def test_popover_is_a_keyboard_button_with_esc_and_single_open():
    out = run_node(POPOVER)
    assert out == {"tag": "BUTTON", "type": "button", "controls": True, "role": "dialog", "initiallyHidden": True, "expanded0": "false",
                   "openA": True, "onlyOne": True, "escClosed": True, "toggled": True}


def test_popover_code_builds_dom_without_html_strings():
    for name in ("js/ui.js", "js/money.js"):
        text = (STATIC / name).read_text()
        assert not re.search(r"\.(innerHTML|outerHTML)\b|insertAdjacentHTML", text), name
    assert re.search(r"\.popover \{[^}]*position: fixed", (STATIC / "style.css").read_text())


# ---------- home page (real home.js in the DOM shim) ----------

HOME = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const { render } = await import(base + "/js/pages/home.js");
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const root = document.createElement("main");
root.append(...render(data, { rerender() {} }));
const block = (cls) => root.querySelector(cls);
const facts = (node) => node.querySelectorAll(".fact").map((f) => f.textContent);
const details = (node) => node.querySelectorAll(".details dt").map((d) => d.textContent);
console.log(JSON.stringify({
  paper: { text: block(".ov-paper").textContent, facts: facts(block(".ov-paper")), details: details(block(".ov-paper")) },
  live: { text: block(".ov-live").textContent, facts: facts(block(".ov-live")), details: details(block(".ov-live")) },
  rows: root.querySelectorAll(".t-row").map((r) => r.textContent),
}));
"""


def home(store, tmp_path, drop_lifetime=False):
    data = {route: getattr(store, route)() for route in ("overview", "slots", "controls", "decisions", "alerts")}
    if drop_lifetime:
        for scale in ("k1000", "dust"):
            data["overview"]["data"]["paper"]["data"]["lifetime"][scale] = {"available": False, "data": None, "warnings": [],
                                                                            "error": "数据不可用：等待数据：status.json 尚无 lifetime（lpbot P1-T7 导出后显示）"}
        for item in data["slots"]["data"]["items"]:
            item["data"]["scales"]["k1000"]["lifetime"] = None
    path = tmp_path / "home.json"
    path.write_text(json.dumps(data))
    return run_node(HOME, path)


def test_home_first_glance_shows_principal_value_profit_and_annual(store, tmp_path):
    out = home(store, tmp_path)
    paper = out["paper"]
    assert "−$90.23" in paper["text"] and "−3.61%" in paper["text"]
    assert paper["facts"][0] == "本金$2,500.00" and paper["facts"][1] == "当前价值$2,409.77"
    assert paper["facts"][2].startswith("年化−") and "按 7.6 天折算" in paper["facts"][2]
    assert paper["facts"][3].startswith("预计 30 天") and "不是承诺" in paper["facts"][3]
    assert {"手续费收入", "成本（gas + 滑点）", "相对拿着不动", "币价变化", "手续费年化", "起始"} <= set(paper["details"])
    live = out["live"]
    assert live["facts"][0] == "本金$90.00" and "按" in live["facts"][2]
    assert "未领手续费" in live["details"]
    main = next(row for row in out["rows"] if row.startswith("主槽"))
    assert "本金 $1,000.00" in main and "$983.76" in main


def test_home_waits_for_paper_lifetime_without_inventing_numbers(store, tmp_path):
    out = home(store, tmp_path, drop_lifetime=True)
    paper = out["paper"]
    assert "等待数据" in paper["text"] and "$2,500" not in paper["text"] and paper["facts"] == [] and paper["details"] == []
    assert "本周美元损益" in paper["text"]
    assert all("至今：等待数据" in row for row in out["rows"])
    assert out["live"]["facts"][0] == "本金$90.00"
