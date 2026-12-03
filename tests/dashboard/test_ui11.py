"""UI-T11: the two follow-ups from UI-T10.

1. The top bar's 「纸面 X 前」 clamped a future time to 0 and said 「刚刚」. Store.freshness() now treats a time more than
   CLOCK_SKEW_S ahead the same way /api/health does: no age (null), stale, a warning, and the bar says the times don't
   add up.
2. A chain whose feed status is unknown has its own「i」(no reliable status: missing or malformed data), not the
   「数据源中断」 one, and it stays out of the to-do list (only the line at the top of the home page shows it).
"""

import json
import re

import pytest

from .test_ui8 import STATIC, TEXT, run_node
from .test_ui10 import BROKEN, CASES, PAGES, api, broken, feed, store_for


# ---------- 1. freshness: a future time has no age ----------

@pytest.mark.parametrize("case, paper_age, snapshot_age, live_age", [
    ("normal", 160, 60, 300),
    ("engine_future", None, 60, 300),
    ("snapshot_future", 160, None, 300),
    ("live_future", 160, 60, None),
])
def test_future_times_have_no_age(tmp_path, case, paper_age, snapshot_age, live_age):
    data = api(store_for(tmp_path, case))
    paper, live = data["overview"]["data"]["paper"], data["overview"]["data"]["live"]
    slots = data["slots"]
    assert (paper["data"]["age_seconds"], paper["data"]["snapshot_age_seconds"], live["data"]["age_seconds"]) == (paper_age, snapshot_age, live_age)
    assert slots["data"]["age_seconds"] == paper_age
    future = case != "normal"
    # A future time is never fresh: stale, with the future warning, on the part it belongs to.
    part = live if case == "live_future" else paper
    assert part["data"]["stale"] is future
    assert ("msg.future" in [w["key"] for w in part["warnings_t"]]) is future
    if case != "live_future":
        assert slots["data"]["stale"] is future


@pytest.mark.parametrize("skew, age", [(60, 0), (61, None)])
def test_clock_skew_allowance_matches_health(tmp_path, skew, age):
    CASES["_skew"] = {**CASES["normal"], "engine": -skew}
    try:
        data = api(store_for(tmp_path, "_skew"))
        assert data["overview"]["data"]["paper"]["data"]["age_seconds"] == age
        assert data["health"]["data"]["engine"]["state"] == ("ok" if age == 0 else "unknown")
    finally:
        del CASES["_skew"]


# The real app.js in the DOM shim: what the top bar says, in both languages.
TOP_BAR = r"""
const [shim, base, appFile, payloadFile, lang] = process.argv.slice(1);
const { setReducedMotion, Element } = await import(shim);
setReducedMotion(true);
const payload = JSON.parse((await import("node:fs")).readFileSync(payloadFile, "utf8"));
const ids = Object.fromEntries(["freshness", "theme", "refresh", "nav", "view", "lang"].map((id) => [id, new Element(id === "view" ? "main" : "div")]));
const html = new Element("html");
html.setAttribute("lang", lang === "en" ? "en" : "zh-CN");
Object.assign(globalThis.document, { getElementById: (id) => ids[id], documentElement: html, title: "", querySelectorAll: () => [] });
Object.assign(globalThis.window, { addEventListener() {}, scrollTo() {}, scrollY: 0, localStorage: { getItem: () => null, setItem() {} } });
globalThis.location = { hash: "#/" };
globalThis.setInterval = () => 0;
globalThis.fetch = async (url) => ({ ok: true, json: async () => JSON.parse(JSON.stringify(payload[url.replace("/api/", "")])) });
await import(appFile);
await new Promise((r) => setTimeout(r, 30));
console.log(JSON.stringify({ cls: ids.freshness.className, text: ids.freshness.textContent }));
"""


@pytest.fixture(scope="module")
def top_bar(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ui11")
    app = tmp / "app.mjs"
    app.write_text((STATIC / "app.js").read_text().replace('"/static/', f'"{STATIC.as_uri()}/'))
    out = {}
    for case in ("normal", "engine_future", "snapshot_future", "live_future"):
        path = tmp / f"{case}.json"
        path.write_text(json.dumps(api(store_for(tmp / case, case))))
        out[case] = {lang: run_node(TOP_BAR, app.as_uri(), path, lang) for lang in ("zh", "en")}
    return out


def test_top_bar_says_the_times_do_not_add_up(top_bar):
    assert top_bar["normal"]["zh"] == {"cls": "freshness", "text": "纸面 3 分钟前"}
    assert top_bar["normal"]["en"]["text"] == "Paper 3 minutes ago"
    for case in ("engine_future", "snapshot_future"):
        assert top_bar[case]["zh"] == {"cls": "freshness is-stale", "text": "纸面 时间对不上 · 已过期"}, case
        assert top_bar[case]["en"]["text"].startswith("Paper: times don't add up"), case
        assert "刚刚" not in top_bar[case]["zh"]["text"] and "just now" not in top_bar[case]["en"]["text"]
    # Real money's report ahead of the clock: the paper time is still right, the bar turns amber.
    assert top_bar["live_future"]["zh"] == {"cls": "freshness is-stale", "text": "纸面 3 分钟前 · 已过期"}


# ---------- 2. an unknown chain has its own「i」and no to-do item ----------

@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    cases = {"normal": api(store_for(tmp_path_factory.mktemp("n"), "normal")),
             "snapshot_future": api(store_for(tmp_path_factory.mktemp("s"), "snapshot_future")),
             "e30": api(store_for(tmp_path_factory.mktemp("e"), "e30")),
             "no_feeds": api(store_for(tmp_path_factory.mktemp("f"), "normal", feeds={}))}
    for name, change in BROKEN.items():
        cases[name] = api(store_for(tmp_path_factory.mktemp(name), "normal", feeds={"bsc": broken(change), "robinhood": feed()}))
    path = tmp_path_factory.mktemp("ui11p") / "cases.json"
    path.write_text(json.dumps(cases))
    return run_node(PAGES, path)


@pytest.mark.parametrize("name", list(BROKEN) + ["snapshot_future", "no_feeds"])
def test_unknown_chain_has_its_own_explanation_and_no_to_do(pages, name):
    for lang in ("zh", "en"):
        page = pages[name][lang]
        strip = page["home"]["strip"]
        assert "feed_unknown" in strip["terms"] and "feed_down" not in strip["terms"], (name, lang)
        # Not a to-do item: the badge only counts what it counted before (a clock problem adds its own item).
        assert page["badge"] == pages["normal"][lang]["badge"] + (name == "snapshot_future"), (name, lang)
        assert not any("状态未知" in item["text"] or "unknown" in item["text"] for item in page["home"]["todo"])


def test_down_chain_keeps_the_down_explanation(pages):
    assert pages["e30"]["zh"]["home"]["strip"]["terms"] == ["engine_lag", "feed_down"]


# ---------- R2: each chain state has its own「i」; a null age never shows as NaN, 0 or "just now" ----------

@pytest.fixture(scope="module")
def slow_pages(tmp_path_factory):
    store = store_for(tmp_path_factory.mktemp("slow"), "normal", feeds={"bsc": feed(run=7), "robinhood": feed()})
    path = tmp_path_factory.mktemp("ui11s") / "cases.json"
    path.write_text(json.dumps({"slow": api(store)}))
    return run_node(PAGES, path)["slow"]


def test_slow_chain_has_its_own_explanation(slow_pages):
    for lang, text in (("zh", "BSC 变慢（连续出错 7 次）"), ("en", "BSC slow (7 errors in a row)")):
        strip = slow_pages[lang]["home"]["strip"]
        assert text in strip["text"] and strip["terms"] == ["feed_slow"], (lang, strip)


@pytest.mark.parametrize("case", ["engine_future", "snapshot_future", "live_future"])
def test_no_age_never_reads_as_a_number(tmp_path, case):
    # Every page in both languages (pages and the health line read ages; the top bar is checked above).
    path = tmp_path / "data.json"
    path.write_text(json.dumps(api(store_for(tmp_path / case, case))))
    for lang in ("zh", "en"):
        for page, out in run_node(TEXT, path, lang).items():
            for bad in (r"NaN", r"undefined", r"\bnull\b", r"Infinity", r"刚刚", r"just now", r"(?<![\d.])0 (?:秒|分钟|minutes?\b)"):
                assert not re.search(bad, out["all"]), (case, lang, page, bad)


def test_span_text_without_an_age():
    out = run_node(r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const { spanText } = await import(base + "/js/model.js");
console.log(JSON.stringify([null, undefined, NaN, Infinity, 90, 7200].map(spanText)));
""")
    assert out == ["—", "—", "—", "—", "2 分钟", "2.0 小时"]


# ---------- R3 review: the slow-feed explanation only describes that chain ----------

SLOW_TERM = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const i18n = await import(base + "/js/i18n.js");
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const text = (n) => n.nodeType === 3 ? n.data : n.childNodes.map(text).join("");
const out = {};
for (const lang of ["zh", "en"]) {
  i18n.setLang(lang);
  const root = document.createElement("main");
  root.append(...(await import(base + "/js/pages/home.js")).render(data, { rerender() {} }));
  const part = root.querySelectorAll(".h-part").find((n) => n.querySelectorAll("[data-term]").some((x) => x.dataset.term === "feed_slow"));
  out[lang] = { strip: root.querySelector(".health").className, part: text(part) };
}
console.log(JSON.stringify(out));
"""


def test_slow_feed_explanation_promises_nothing_about_the_system(tmp_path):
    # The paper program stopped (50 minutes behind) while BSC is only slow: the「i」must not say things keep running.
    CASES["_stopped_slow"] = {**CASES["normal"], "engine": 3000, "feeds": {"bsc": feed(run=7), "robinhood": feed()}}
    try:
        path = tmp_path / "data.json"
        path.write_text(json.dumps(api(store_for(tmp_path / "c", "_stopped_slow"))))
    finally:
        del CASES["_stopped_slow"]
    out = run_node(SLOW_TERM, path)
    assert out["zh"]["strip"] == "card health bad"
    zh, en = out["zh"]["part"], out["en"]["part"]
    assert "BSC 变慢" in zh and "看同一行的纸面程序状态" in zh and "BSC slow" in en and "on the same line" in en
    for word in ("照常", "风控", "10 分钟"):
        assert word not in zh, word
    for word in ("keep running", "as usual", "risk", "10 minutes"):
        assert word not in en.lower(), word
