"""UI-T6 round 2 review: principal = recon.capital(book); stale daily snapshots give no "recent" projection;
closing a popover releases the deferred redraw."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from lpbot.dashboard.server import STATIC
from .test_loaders import change

SHIM = Path(__file__).with_name("dom_shim.mjs")


def run_node(script, *args):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", script, str(SHIM), "file://" + str(STATIC), *map(str, args)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# ---------- P1-1: principal follows lpbot.live.recon.capital(book) ----------

def test_capital_wins_over_budget_and_stays_private(paths, store, http_request):
    # Underfunded open: budget 90 is only the cap, the slot put in 40 and is now worth 42 → +2, not −48.
    change(paths.live_status, lambda raw: (raw["book"].update(budget_usd=90.0, capital_usd=40.0), raw["eval"].update(equity=42.0)))
    live = store.live()["data"]
    assert live["principal_usd"] == 40.0
    body = http_request("/api/overview")[2].decode()
    assert '"capital_usd"' not in body and '"budget_usd"' not in body and '"principal_usd": 40.0' in body


def test_books_before_c43_fall_back_to_budget(paths, store):
    change(paths.live_status, lambda raw: raw["book"].pop("capital_usd", None))
    assert store.live()["data"]["principal_usd"] == 90.0
    change(paths.live_status, lambda raw: raw["book"].update(capital_usd=None))
    assert store.live()["data"]["principal_usd"] == 90.0


def test_invalid_capital_is_not_replaced_by_budget(paths, store):
    # capital_usd present but unusable: recon.capital would use it, so the page must not quietly show the budget.
    change(paths.live_status, lambda raw: raw["book"].update(capital_usd="40"))
    result = store.live()
    assert result["data"]["principal_usd"] is None and any("capital_usd" in w for w in result["warnings"])


FORMULAS = r"""
const [shim, base] = process.argv.slice(1);
const model = await import(base + "/js/model.js");
const DAY = 86400000, t0 = Date.UTC(2026, 9, 1);
const pick = (p) => ({ pnl: p.pnl, pct: p.pct, projection: p.projection, basis: p.basis, basisDays: p.basisDays, stale: p.stale });
const live = (principal) => ({ data: { principal_usd: principal, start_ts: 1792286069, data_iso: "2026-10-22T22:00:00Z", eval: { equity: 42, gas_usd: 0.1, net: 0.5 } } });
const daily = (days) => ({ available: true, data: { items: days.map((d, i) => ({ date: `d${i}`, data_iso: new Date(t0 + d * DAY).toISOString(), k1000: { equity_usd: 1000 + i, principal_usd: 1000 } })) } });
const block = { principal_usd: 1000, equity_usd: 900, days: 30, start_iso: new Date(t0).toISOString() };
const now = new Date(t0 + 30 * DAY).toISOString();
console.log(JSON.stringify({
  underfunded: pick(model.livePerformance(live(40), null)),
  staleDaily: pick(model.paperPerformance(block, daily([0, 1, 2, 3, 4, 5, 6, 7]), "k1000", null, now)),
  freshDaily: pick(model.paperPerformance(block, daily([22, 23, 24, 25, 26, 27, 28, 29]), "k1000", null, now)),
  noDaily: pick(model.paperPerformance(block, null, "k1000", null, now)),
}));
"""


@pytest.fixture(scope="module")
def formulas():
    return run_node(FORMULAS)


def test_underfunded_live_book_profit_uses_capital(formulas):
    assert formulas["underfunded"]["pnl"] == pytest.approx(2) and formulas["underfunded"]["pct"] == pytest.approx(5)


# ---------- P1-2: projection basis and staleness ----------

def test_stale_daily_snapshots_give_no_recent_projection(formulas):
    # Lifetime is current (day 30) but daily rows stop at day 7: no "近 7 天" projection, the cut-off date instead.
    stale = formulas["staleDaily"]
    assert stale["projection"] is None and stale["basis"] is None and stale["stale"].startswith("2026-10-08")


def test_fresh_daily_snapshots_project_from_the_recent_window(formulas):
    fresh = formulas["freshDaily"]
    assert fresh["basis"] == "recent" and fresh["stale"] is None and fresh["basisDays"] == pytest.approx(7)
    # Last row (day 29) is 24 h old against the day-30 snapshot: fresh. Window day 22 → 29, +$1 a day → $30 per 30 days.
    assert fresh["projection"] == pytest.approx(30)


def test_no_daily_snapshots_project_from_the_whole_run(formulas):
    whole = formulas["noDaily"]
    assert whole["basis"] == "all" and whole["basisDays"] == 30 and whole["projection"] == pytest.approx(-100)


FACTS = r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const model = await import(base + "/js/model.js");
const money = await import(base + "/js/money.js");
const DAY = 86400000, t0 = Date.UTC(2026, 9, 1);
const block = { principal_usd: 1000, equity_usd: 900, days: 30, start_iso: new Date(t0).toISOString() };
const daily = { available: true, data: { items: [0, 1, 2, 3, 4, 5, 6, 7].map((d, i) => ({ date: `d${i}`, data_iso: new Date(t0 + d * DAY).toISOString(), k1000: { equity_usd: 1000 + i, principal_usd: 1000 } })) } };
const facts = (perf) => money.moneyFacts(perf).querySelectorAll(".fact").map((f) => f.textContent);
console.log(JSON.stringify({
  stale: facts(model.paperPerformance(block, daily, "k1000", null, new Date(t0 + 30 * DAY).toISOString()))[3],
  all: facts(model.paperPerformance(block, null, "k1000", null, new Date(t0 + 30 * DAY).toISOString()))[3],
}));
"""


def test_projection_labels_say_which_window_was_used():
    out = run_node(FACTS)
    assert out["stale"].startswith("预计 30 天日结过期") and "日结截至" in out["stale"] and "不给近期预计" in out["stale"]
    assert "近" not in out["all"] and "按全部 30.0 天平均估算" in out["all"]


# ---------- P2: closing a popover releases the deferred redraw (real app.js in the DOM shim) ----------

POPOVER_CLOSE = r"""
const [shim, base] = process.argv.slice(1);
const { setReducedMotion, Element } = await import(shim);
setReducedMotion(true);
const ui = await import(base + "/js/ui.js");
// Every close path notifies listeners exactly once; closing a closed popover does not.
let calls = 0;
ui.onPopoverClose(() => { calls += 1; });
const a = ui.popover("明细", "甲", [ui.el("p", { text: "x" })]);
const [button, panel] = a.children;
button.dispatch("click"); panel.dispatch("keydown", { key: "Escape" });
const afterEsc = calls;
button.dispatch("click"); button.dispatch("click");
const afterToggle = calls;
button.dispatch("focusout", { relatedTarget: null });
const afterIdleFocusout = calls;
globalThis.window.matchMedia = () => ({ matches: true });
const h = ui.popover("明细", "乙", [ui.el("p", { text: "y" })]);
h.dispatch("mouseenter");
await new Promise((r) => setTimeout(r, 180));
const hoverOpen = !h.children[1].hidden;
h.dispatch("mouseleave");
await new Promise((r) => setTimeout(r, 300));
console.log(JSON.stringify({ afterEsc, afterToggle, afterIdleFocusout, hoverOpen, afterHoverLeave: calls, hoverClosed: h.children[1].hidden }));
"""


def test_every_popover_close_path_notifies_once():
    out = run_node(POPOVER_CLOSE)
    assert out == {"afterEsc": 1, "afterToggle": 2, "afterIdleFocusout": 2, "hoverOpen": True, "afterHoverLeave": 3, "hoverClosed": True}


APP = r"""
const [shim, base, appFile, payloadFile] = process.argv.slice(1);
const { setReducedMotion, Element } = await import(shim);
setReducedMotion(true);
const fs = await import("node:fs");
const payloads = JSON.parse(fs.readFileSync(payloadFile, "utf8"));
let current = payloads.before;
const ids = Object.fromEntries(["freshness", "theme", "refresh", "nav", "view"].map((id) => [id, new Element(id === "view" ? "main" : "div")]));
Object.assign(globalThis.document, { getElementById: (id) => ids[id], documentElement: new Element("html"), title: "" });
Object.assign(globalThis.window, { addEventListener() {}, scrollTo() {}, scrollY: 0 });
globalThis.location = { hash: "#/" };
globalThis.setInterval = () => 0;
globalThis.fetch = async (url) => ({ ok: true, json: async () => JSON.parse(JSON.stringify(current[url.replace("/api/", "")])) });
const tick = () => new Promise((r) => setTimeout(r, 30));
await import(appFile);
await tick();
const figure = () => ids.view.querySelector(".ov-live .ov-figure").textContent;
// The real-money details popover (the block also has glossary「i」buttons).
const trigger = () => ids.view.querySelectorAll(".ov-live .pop-trigger").find((b) => b.dataset.pop === "真钱 · 至今明细");
const panelOf = (button) => button.parentNode.children[1];
const out = { initial: figure() };
trigger().dispatch("click");
current = payloads.after;
ids.refresh.dispatch("click");
await tick();
out.whileOpen = figure();
out.open = !panelOf(trigger()).hidden;
const oldTrigger = trigger();
panelOf(oldTrigger).dispatch("keydown", { key: "Escape" });
await tick();
out.afterEsc = figure();
const focused = document.activeElement;
out.focus = { replaced: focused !== oldTrigger, inView: ids.view.contains(focused), key: focused && focused.dataset.pop,
  isTrigger: focused === trigger() };
ids.refresh.dispatch("click");
await tick();
out.sameAgain = figure();
console.log(JSON.stringify(out));
"""


def test_esc_close_redraws_the_deferred_update_once(store, tmp_path):
    routes = ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")
    before = {route: getattr(store, route)() for route in routes}
    after = json.loads(json.dumps(before))
    after["overview"]["data"]["live"]["data"]["eval"]["equity"] += 123
    payloads = tmp_path / "payloads.json"
    payloads.write_text(json.dumps({"before": before, "after": after}))
    # app.js imports absolute /static/ paths; point them at the files on disk for Node.
    app = tmp_path / "app.mjs"
    app.write_text((STATIC / "app.js").read_text().replace('"/static/', f'"{(STATIC).as_uri()}/'))
    out = run_node(APP, app.as_uri(), payloads)
    assert out["open"] is True and out["whileOpen"] == out["initial"], "redraw waits while the popover is open"
    assert out["afterEsc"] != out["initial"] and out["afterEsc"].startswith("+$120.74"), out
    assert out["sameAgain"] == out["afterEsc"]
    # R3: the redraw replaced the trigger; focus moves to the new one, not <body>.
    assert out["focus"] == {"replaced": True, "inView": True, "key": "真钱 · 至今明细", "isTrigger": True}
