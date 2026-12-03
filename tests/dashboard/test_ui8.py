"""UI-T8: Chinese / English. Dictionaries and glossary complete in both languages, server wording as message trees that
render identically in Chinese and fully in English, English pages without Chinese or internal codes, the Chinese pages
unchanged (golden snapshot of the live version), and the language switch."""

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lpbot.dashboard.humanize import decision, describe
from lpbot.dashboard.loaders import Paths, Store, safe_describe
from lpbot.dashboard.messages import ZH, msg, text
from lpbot.dashboard.server import STATIC

ROOT = Path(__file__).resolve().parents[2]
SHIM = Path(__file__).with_name("dom_shim.mjs")
GOLDEN = Path(__file__).with_name("golden")
PAGES = ("home", "positions", "inbox", "research")
CJK = re.compile(r"[㐀-鿿豈-﫿]")
NOW = datetime(2026, 10, 23, 20, tzinfo=UTC)


def run_node(script, *args, tz="Asia/Shanghai"):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", script, str(SHIM), "file://" + str(STATIC), *map(str, args)],
                            capture_output=True, text=True, timeout=60, env={**os.environ, "TZ": tz})
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# ---------- inputs: fixtures + frozen decisions / tournament, optionally with synthetic holds ----------

def build(case, tournament=None, tmp=None):
    import tempfile
    tmp = Path(tmp or tempfile.mkdtemp())
    for path in (ROOT / "fixtures/dashboard").iterdir():
        shutil.copyfile(path, tmp / path.name)
    shutil.copyfile(GOLDEN / "decisions.json", tmp / "decisions.json")
    (tmp / "tournament.json").write_text(json.dumps(tournament or json.loads((GOLDEN / "tournament.json").read_text())))
    if case == "holds":
        status = json.loads((tmp / "status.json").read_text())
        cmd = "python -m lpbot.ops.cli --state-dir /x owner {} --note '<owner reason>'"
        status["owner_controls"] = {"halted": True, "release_halt": cmd.format("reset-halt"),
                                    "held_slots": {"satellite": {"ledger_line_armed": False, "release": cmd.format("resume-slot satellite")}},
                                    "held_pools": {"0xabc": {"kill_level": "exit_slot", "cooldown_until": 1793000000,
                                                             "release": cmd.format("resume-pool 0xabc")}}}
        (tmp / "status.json").write_text(json.dumps(status))
    store = Store(Paths(status=tmp / "status.json", alerts=tmp / "alerts.log", live_status=tmp / "live_status.json",
                        recon=tmp / "recon_daily.jsonl", books_dir=tmp, decisions=tmp / "decisions.json",
                        tournament=tmp / "tournament.json", portfolio_daily=tmp / "portfolio_daily.jsonl"), now=lambda: NOW)
    return {route: getattr(store, route)() for route in ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")}


# Renders the four pages; "dom" serialises tags / attributes / text (ids of popovers excepted, data-key excepted:
# it only marks <details> for the language switch). Older frontends without js/i18n.js render in Chinese.
RENDER = r"""
const [shim, base, file, lang] = process.argv.slice(1);
await import(shim);
const fixed = Date.parse("2026-10-23T20:00:00Z");
Date.now = () => fixed;
try { (await import(base + "/js/i18n.js")).setLang(lang); } catch (error) { if (lang !== "zh") throw error; }
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const ser = (n) => n.nodeType === 3 ? n.data : `<${n.tagName}${[...n.attrs].filter(([k]) => !["id", "aria-controls"].includes(k)).map(([k, v]) => ` ${k}=${JSON.stringify(v)}`).join("")}${Object.entries(n.dataset).filter(([k]) => k !== "key").map(([k, v]) => ` data-${k}=${JSON.stringify(v)}`).join("")}>${n.childNodes.map(ser).join("")}</${n.tagName}>`;
const out = {};
for (const page of ["home", "positions", "inbox", "research"]) {
  const { render } = await import(`${base}/js/pages/${page}.js`);
  const root = document.createElement("main");
  root.append(...render(data, { rerender() {} }));
  out[page] = ser(root);
}
console.log(JSON.stringify(out));
"""

# Text of the rendered pages for content checks: `all` skips release commands; `visible` also skips popovers;
# `foreign` skips text marked lang="zh-CN" (data-file text with no English, shown with a "Chinese only" mark).
TEXT = r"""
const [shim, base, file, lang] = process.argv.slice(1);
await import(shim);
(await import(base + "/js/i18n.js")).setLang(lang);
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const out = {};
for (const page of ["home", "positions", "inbox", "research"]) {
  const { render } = await import(`${base}/js/pages/${page}.js`);
  const root = document.createElement("main");
  root.append(...render(data, { rerender() {} }));
  const has = (n, c) => n.className.split(" ").includes(c);
  const text = (node, skip) => node.nodeType === 3 ? node.data : skip(node) ? "" : node.childNodes.map((c) => text(c, skip)).join(" ");
  const attrs = root.descendants().flatMap((n) => ["aria-label", "title"].map((a) => n.getAttribute(a)).filter(Boolean));
  out[page] = {
    all: text(root, (n) => has(n, "cmd")),
    visible: text(root, (n) => has(n, "cmd") || has(n, "popover")),
    foreign: text(root, (n) => has(n, "cmd") || n.getAttribute("lang") === "zh-CN") + " " + attrs.join(" "),
    marks: root.querySelectorAll(".zh-only").length,
    terms: root.querySelectorAll("[data-term]").flatMap((n) => n.dataset.term.split(" ")),
  };
}
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
    paths = {}
    for case in ("fixtures", "holds"):
        path = tmp_path_factory.mktemp("ui8") / f"{case}.json"
        path.write_text(json.dumps(build(case, tmp=path.parent)))
        paths[case] = path
    return paths


# ---------- the Chinese interface is unchanged ----------

def without_slot_rows(dom):
    """R3: positions slot cards gained a class (slot-grid), a wrapper around the week block (slot-week) and empty
    row placeholders (slot-fill) so the three cards align; nothing else may differ from 506559c."""
    dom = dom.replace(" slot-grid", "").replace('<DIV class="slot-fill"></DIV>', "")
    return re.sub(r'<DIV class="slot-week">(.*?)</DIV>(?=<DIV class="decision"|</SECTION>)', r"\1", dom)


@pytest.mark.parametrize("case", ["fixtures", "holds"])
def test_chinese_pages_match_the_live_version(inputs, case):
    golden = json.loads((GOLDEN / "zh-dom.json").read_text())[case]
    out = run_node(RENDER, inputs[case], "zh")
    assert out["positions"].count('class="slot-week"') == 3 and out["positions"].count(" slot-grid") == 3
    for page in PAGES:
        assert without_slot_rows(out[page]) == golden[page], page


# ---------- dictionaries ----------

DICTS = r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const zh = (await import(base + "/js/i18n/zh.js")).default;
const en = (await import(base + "/js/i18n/en.js")).default;
const g = await import(base + "/js/glossary.js");
console.log(JSON.stringify({ zh, en, gzh: g.GLOSSARY, gen: g.GLOSSARY_EN }));
"""


@pytest.fixture(scope="module")
def dicts():
    return run_node(DICTS)


def placeholders(template):
    return sorted(set(re.findall(r"\{(\w+)(?::\w+)?\}", template)) | set(re.findall(r"\{(\w+)\|", template)))


def test_dictionaries_have_the_same_keys_and_no_empty_values(dicts):
    zh, en = dicts["zh"], dicts["en"]
    assert set(zh) == set(en) and len(zh) > 400
    for key in zh:
        assert isinstance(zh[key], str) and isinstance(en[key], str), key
        assert zh[key].strip() and en[key].strip(), key
        # Same placeholders: a translation can't drop or invent a number, a time or a name.
        assert placeholders(zh[key]) == placeholders(en[key]), key
        assert sorted(re.findall(r"\{\w+:(\w+)\}", zh[key])) == sorted(re.findall(r"\{\w+:(\w+)\}", en[key])), key
        assert not CJK.search(en[key]), key


def test_server_catalog_matches_the_browser_dictionary(dicts):
    # dashboard/messages.py renders the legacy Chinese fields; the browser renders the same templates.
    for key, template in ZH.items():
        assert dicts["zh"].get(key) == template, key
        assert key in dicts["en"], key


def test_glossary_has_complete_english(dicts):
    zh, en = dicts["gzh"], dicts["gen"]
    assert set(zh) == set(en)
    for key, entry in en.items():
        assert set(entry) == set(zh[key]), key
        assert all(entry[field].strip() for field in entry), key
        assert not any(CJK.search(entry[field]) for field in entry), key
        assert len(entry["short"]) <= 60, (key, entry["short"])
        sentences = [s for s in re.split(r"(?<=[.!?])\s+", entry["body"].strip()) if s]
        assert 2 <= len(sentences) <= 4, (key, len(sentences))
        # Same numbers, dates and percentages as the Chinese entry (meaning must not change).
        numbers = lambda value: sorted(re.findall(r"\d+(?:\.\d+)?", " ".join(value.values()).replace("UTC 0 点", "00:00 UTC")))  # noqa: E731
        assert numbers(entry) == numbers(zh[key]), (key, numbers(zh[key]), numbers(entry))
    assert len({entry["name"] for entry in en.values()}) == len(en), "one name per concept"


def test_english_names_keep_the_codes_in_parentheses(dicts):
    for code in ("k1000", "dust", "primary", "k0.5", "k2", "strict"):
        assert dicts["gen"][code]["name"].endswith(f"({code})"), code


def test_copy_guide_lists_the_english_names(dicts):
    guide = (ROOT / "docs/dashboard/copy-guide.md").read_text()
    rows = dict(re.findall(r"^\| `([\w.]+)` \| [^|]+? \| ([^|]+?) \|", guide.split("## 10.")[1], re.M))
    assert rows == {key: entry["name"] for key, entry in dicts["gen"].items()}


# ---------- server wording: message trees ----------

def corpus():
    names = {"0xpool": "BEM/WBNB 1%", "0xprev": "FXIon/USDT"}
    rows = []
    triggers = [key.split(".", 1)[1] for key in ZH if key.startswith("trigger.")] + ["mystery", ""]
    details = ["", "bsc: feed stale 1250s", "week loss 8.32%; satellite stop until ts 1792972800"]
    for trigger in triggers:
        for level in ("none", "freeze", "no_remint", "exit_slot", "halt_all", "weird", ""):
            for role, pool in (("active", "0xpool"), ("backup", "0xpool"), (None, None), (None, "main")):
                for value, threshold in ((0.0812, 0.08), (1250, 600), (767.3, 899.1), (2.5, None), (None, None), ({"x": 1}, 10**400), (True, "x")):
                    for detail in details:
                        rows.append(({"kind": "kill_event", "trigger": trigger, "level": level, "pool": pool,
                                      "value": value, "threshold": threshold, "detail": detail}, names, role))
    kinds = [key.split(".", 1)[1] for key in ZH if key.startswith("kind.") and "._" not in key]
    kinds += ["slot_switch", "pool_added", "universe_register", "pool_retired", "universe_scan", "owner_action", "halt_all",
              "feed_stale", "feed_recovered", "live_daily", "live_error", "live_book_error", "live_other", "step_error",
              "rpc_error_burst", "universe_error", "universe_full", "something_new", ""]
    for kind in kinds:
        for variant in range(4):
            number = (3, 1, None, {"nested": [1]})[variant]
            rows.append(({"kind": kind, "slot": ("main", "satellite", "nope", "")[variant], "prev": ("0xprev", None, "0xprev", "")[variant],
                          "pool": "0xpool" if variant != 2 else None, "reason": ("rotate", "custom", "", "kill_exit")[variant],
                          "name": "NEW/TOKEN" if variant == 1 else "", "window_h": number, "rows": number, "candidates": 10**400,
                          "added": number, "action": ("resume-slot", "x", "", "reset-halt")[variant], "target": ("main", "", "0xpool", "  ")[variant],
                          "outcome": ("ok", "", "done", "")[variant], "note": ("", "n", "n", "")[variant], "chain": ("bsc", "", "eth", "")[variant],
                          "age_s": (150, 2.5, None, True)[variant], "detail": "dd", "error": "ee", "week": "2026-W43", "unmatched": number}, names, None))
    # UI-T9: the portfolio drawdown alert (level none) and its CLEARED event written on acknowledgement.
    for detail in ("ALERT: portfolio equity USD 2100, peak USD 2400", "CLEARED: portfolio_drawdown_alert; owner reset-halt"):
        rows.append(({"kind": "kill_event", "trigger": "portfolio_drawdown_alert", "level": "none", "pool": None,
                      "value": 0.125 if detail.startswith("ALERT") else None, "threshold": 0.12, "detail": detail}, names, None))
    # UI-T9 R1: level-none "ALERT:" events of every alert trigger (and one without wording), the anchor run time.
    for trigger, detail in (("stable_depeg_alert", "ALERT: 0x55d3 off peg 1.23%"), ("mystery_alert", "ALERT: raw"),
                            ("anchor_deviation", "ALERT: sister-pool deviation > 2.0% for 2400s")):
        for level in ("none", "no_remint"):
            rows.append(({"kind": "kill_event", "trigger": trigger, "level": level, "pool": "0xpool", "value": 0.0231,
                          "threshold": 0.02, "detail": detail}, names, "active"))
    # UI-T9 R4: system / live rows with runner text: only an error type that looks like a class name, known stop reasons.
    for kind, field, value in (("step_error", "error", "ValueError: boom 0xabc"), ("live_book_error", "error", "KeyError: 'x'"),
                               ("runner_stop", "reason", "signal/stop"), ("runner_stop", "reason", "deadline"),
                               ("runner_stop", "reason", "weird"), ("owner_action", "outcome", "applied"),
                               ("owner_action", "outcome", "rejected")):
        rows.append(({"kind": kind, field: value, "action": "reset-halt"}, names, None))
    # Every named switch reason and owner action.
    for key in ZH:
        group, _, name = key.partition(".")
        if group == "switch":
            rows.append(({"kind": "slot_switch", "slot": "satellite", "prev": "0xprev", "pool": "0xpool", "reason": name}, names, None))
        if group == "owner":
            rows.append(({"kind": "owner_action", "action": name, "target": "satellite", "outcome": "ok"}, names, None))
    return rows


def raw_decisions():
    """Every action and every risk level a slot's last decision can name, plus unknown ones."""
    actions = [key.split(".", 1)[1] for key in ZH if key.startswith("action.")] + ["zz", ""]
    levels = [key.split(".", 1)[1] for key in ZH if key.startswith("level.")] + ["qq"]
    reasons = ["lazy hold: x", "lazy remint: |tick-centre|=94 > 0.5*155", "out of range: remint", "strict arm: remint at every check",
               "no position: open", "logical slot held for owner", "insufficient hourly samples and no fallback sigma: hold",
               "insufficient hourly samples and no fallback sigma: cannot open", "raw runner words"] + [f"kill level {level}" for level in levels]
    outcomes = ["refused: wait", "refused: payback", "refused: cap", "refused: execution", "refused: cash_restore", "refused: new",
                "open_rejected", "remint_rejected", "reenter_rejected"]
    return [{"action": action, "reason": reasons[i % len(reasons)]} for i, action in enumerate(actions)] + \
        [{"action": "blocked", "reason": reason} for reason in reasons] + \
        [{"action": "remint", "reason": "out of range: remint", "outcome": outcome} for outcome in outcomes]


@pytest.fixture(scope="module")
def alert_trees():
    described = [{**describe(row, names, role), "times": {"until": "2026-10-26T00:00:00Z"}} for row, names, role in corpus()]
    decisions = [decision(raw) for raw in raw_decisions()]
    return described, decisions


def keys_in(tree, found):
    if isinstance(tree, dict) and "key" in tree:
        found.add(tree["key"])
        for value in tree["params"].values():
            keys_in(value, found)
    return found


def test_every_alert_template_is_exercised(alert_trees):
    described, decisions = alert_trees
    found = set()
    for row in described:
        keys_in(row["t"]["title"], found)
        keys_in(row["t"]["body"], found)
    for row in decisions:
        keys_in(row["t"]["label"], found)
        keys_in(row["t"]["plain"], found)
    # kind.* names are the generic fallback (and the legacy `summary`); alert.untranslatable is tested separately.
    groups = ("alert.", "kill.", "trigger.", "level.", "outcome.", "backup.", "switch.", "owner.", "decision.", "action.", "word.")
    # outcome.none is unreachable (a cleared event has its own body) but kept: OUTCOMES predates UI-T8.
    expected = {key for key in ZH if key.startswith(groups)} - {"alert.untranslatable", "word.portfolio", "outcome.none"}
    expected |= {"kind._unknown"}
    assert expected <= found, sorted(expected - found)


RENDER_TREES = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const i18n = await import(base + "/js/i18n.js");
const rows = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const out = {};
for (const lang of ["zh", "en"]) {
  i18n.setLang(lang);
  out[lang] = rows.map((row) => [i18n.tm(row.title, row.times), i18n.tm(row.body, row.times)]);
}
i18n.setLang("zh");
out.fill = i18n.tm({ key: "kill.week_loss_until", params: { v: 0.0832, t: 0.08 } }, { until: "2026-10-26T00:00:00Z" });
out.expected = new Date("2026-10-26T00:00:00Z").toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
out.ties = [i18n.fixed(2.5, 0), i18n.fixed(3.5, 0), i18n.fixed(0.125, 2), i18n.fixed(0.375, 2), i18n.fixed(2.675, 2), i18n.fixed(-0.04, 1)];
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def rendered_trees(alert_trees, tmp_path_factory):
    described, decisions = alert_trees
    rows = [{"title": row["t"]["title"], "body": row["t"]["body"], "times": row["times"]} for row in described]
    rows += [{"title": row["t"]["label"], "body": row["t"]["plain"], "times": {}} for row in decisions]
    path = tmp_path_factory.mktemp("trees") / "rows.json"
    path.write_text(json.dumps(rows))
    return run_node(RENDER_TREES, path), described + decisions


def test_browser_chinese_matches_the_server_text(rendered_trees):
    out, rows = rendered_trees
    for (title, body), row in zip(out["zh"], rows):
        legacy_title, legacy_body = (row["title"], row["body"]) if "title" in row else (row["label"], row["plain"])
        filled = legacy_body.replace("{until}", out["expected"])
        assert (title, body) == (legacy_title, filled), row


def test_browser_english_is_complete_and_degrades_like_chinese(rendered_trees):
    out, rows = rendered_trees
    for (title, body), (zh_title, zh_body) in zip(out["en"], out["zh"]):
        for text_en, text_zh in ((title, zh_title), (body, zh_body)):
            # No Chinese, no unfilled placeholder, no object text; a bad number is "—" in both languages.
            assert not CJK.search(text_en), text_en
            assert not re.search(r"\{\w+(:\w+)?\}|\[object|undefined|NaN", text_en), text_en
            assert text_en.count("—") == text_zh.count("—"), (text_en, text_zh)


def test_python_and_browser_round_exact_ties_the_same(rendered_trees):
    out, _ = rendered_trees
    assert out["ties"] == [f"{2.5:.0f}", f"{3.5:.0f}", f"{0.125:.2f}", f"{0.375:.2f}", f"{2.675:.2f}", f"{-0.04:.1f}"]
    assert out["fill"] == f"本周组合亏损 8.32%（线 8%）；卫星槽暂停到 {out['expected']}"


def test_untranslatable_fallback_is_a_tree(monkeypatch):
    monkeypatch.setattr("lpbot.dashboard.loaders.describe", lambda *a: (_ for _ in ()).throw(TypeError("x")))
    row = safe_describe({"kind": "kill_event"}, {}, None)
    assert row["t"] == {"title": msg("kind.kill_event"), "body": msg("alert.untranslatable")}
    assert (row["title"], row["body"]) == ("风控触发", "事件详情格式异常，未能翻译")


def test_message_params_never_carry_objects():
    tree = msg("kill.usd_stop", v={"secret": 1}, t=[1, 2])
    assert tree["params"] == {"v": None, "t": None} and text(tree) == "仓位价值 — 跌破止损线 —"
    with pytest.raises(KeyError):
        msg("no.such.key")


def test_envelopes_carry_trees_beside_text(store, paths):
    paths.status.unlink()
    result = store.slots()
    assert result["error"] == text(result["error_t"]) and result["error_t"]["key"] == "msg.unavailable"
    live = store.live()
    assert [text(w) for w in live["warnings_t"]] == live["warnings"]


# ---------- data files: {"zh": …, "en": …} ----------

def test_data_texts_may_be_bilingual(paths, store):
    raw = json.loads(paths.decisions.read_text())
    raw["items"][0]["title"] = {"zh": "中文", "en": "English"}
    raw["items"][1]["note"] = {"zh": "只有中文"}
    raw["items"][2]["kind"] = {"zh": "甲", "en": "A", "extra": "dropped"}
    paths.decisions.write_text(json.dumps(raw))
    items = store.decisions()["data"]["items"]
    assert items[0]["title"] == {"zh": "中文", "en": "English"} or any(i["title"] == {"zh": "中文", "en": "English"} for i in items)
    assert any(i["note"] == {"zh": "只有中文"} for i in items) and any(i["kind"] == {"zh": "甲", "en": "A"} for i in items)


@pytest.mark.parametrize("bad", [{"en": "no zh"}, {"zh": "x", "en": 3}, {"zh": 1}])
def test_bad_bilingual_text_is_unavailable(paths, store, bad):
    raw = json.loads(paths.decisions.read_text())
    raw["items"][0]["title"] = bad
    paths.decisions.write_text(json.dumps(raw))
    result = store.decisions()
    assert result["available"] is False and "应为文本" in result["error"]


# ---------- English pages ----------

@pytest.fixture(scope="module")
def english(inputs):
    return {case: run_node(TEXT, path, "en") for case, path in inputs.items()}


@pytest.fixture(scope="module")
def pool_names():
    names = json.loads(next((ROOT / "fixtures/dashboard").glob("names_*.json")).read_text())
    books = json.loads(next((ROOT / "fixtures/dashboard").glob("books_*.json")).read_text())
    return sorted(set(names.values()) | {row.get("pair", "") for row in books}, key=len, reverse=True)


BANNED_EN = [r"\bP\d+-T\d+\b", r"\b[CDN]\d{1,3}\b", r"\bUI-T\d\b",
             r"\b(?:total_pct|net_pct|wtd_\w+|no_remint|exit_slot|halt_all|kill_event|slot_switch|kill_level|hodl)\b",
             r"\b(?:budget_usd|capital_usd|principal_usd|equity_a|lifetime|eval)\b", r"\w+\.jsonl?\b", r"\bstatus\.json\b",
             r"\bbps?\b", r"\bRPC\b", r"\bengine\b"]
# Like「无常损失」in Chinese, the trade term may appear inside the「i」explanation only.
BANNED_VISIBLE_EN = [r"\bimpermanent loss\b"]


@pytest.mark.parametrize("case", ["fixtures", "holds"])
@pytest.mark.parametrize("page", PAGES)
def test_english_pages_have_no_chinese_or_codes(english, pool_names, case, page):
    out = english[case][page]
    rest = out["foreign"]
    for name in pool_names:
        rest = rest.replace(name, "")
    assert not CJK.search(rest), (case, page, rest[max(0, CJK.search(rest).start() - 60):CJK.search(rest).start() + 60])
    for pattern in BANNED_EN:
        match = re.search(pattern, out["all"])
        assert not match, (page, pattern, out["all"][max(0, match.start() - 40):match.end() + 40])
    for pattern in BANNED_VISIBLE_EN:
        assert not re.search(pattern, out["visible"], re.I), (page, pattern)
    for match in re.finditer(r"\b(?:k1000|dust|primary|strict|k0\.5|k2)\b", out["all"]):
        assert out["all"][match.start() - 1:match.end() + 1] == f"({match.group()})", (page, out["all"][match.start() - 30:match.end() + 30])


def test_chinese_only_data_is_marked(english):
    # decisions.json has no English yet: every such text is shown in Chinese with a "Chinese only" mark.
    assert english["fixtures"]["inbox"]["marks"] > 0 and "Chinese only" in english["fixtures"]["inbox"]["visible"]
    assert english["fixtures"]["research"]["marks"] == 0, "tournament.json is fully translated"


MUST_EXPLAIN_EN = {
    "k1000": r"\(k1000\)|Standard size", "dust": r"\(dust\)|Small size", "primary": r"\(primary\)", "k0.5": r"\(k0\.5\)",
    "k2": r"\(k2\)", "strict": r"\(strict\)", "no_remint": r"Range resets paused", "exit_slot": r"Pool exit", "freeze": r"\bFreeze\b",
    "halt_all": r"Full halt", "cooldown": r"\b[Cc]ooldown\b", "week_loss": r"Weekly loss stop", "usd_stop": r"Dollar stop-loss",
    "slot_line": r"Slot loss line", "net": r"Vs\. just holding", "range_pnl": r"Range P&L", "deviation": r"Gap vs\. paper",
    "arena": r"Parameter tournament", "recommended": r"Recommended group", "control": r"Control group", "best": r"Best of 37",
    "max_drawdown": r"Max drawdown", "stability": r"Consistency", "backup": r"Backup pool",
    "live_drawdown": r"Real-money slot drawdown stop", "drawdown_alert": r"Portfolio drawdown alert",
    "engine_lag": r"Paper program (?:stopped|slow|\d)", "feed_down": r"[Dd]ata feed down|\b(?:BSC|Robinhood) down\b",
    "feed_unknown": r"\b(?:BSC|Robinhood) unknown\b|Data feeds unknown", "feed_slow": r"\b(?:BSC|Robinhood) slow\b|Data feed slow",
}


@pytest.mark.parametrize("page", PAGES)
def test_english_terms_have_explanations(english, page):
    out = english["fixtures"][page]
    missing = [key for key, pattern in MUST_EXPLAIN_EN.items() if re.search(pattern, out["visible"]) and key not in out["terms"]]
    assert not missing, (page, missing)


# ---------- language switch ----------

THEME = r"""
const [shim, base, stored, browser, broken] = process.argv.slice(1);
const { Element } = await import(shim);
const root = new Element("html");
globalThis.document.documentElement = root;
globalThis.window.localStorage = { getItem: (key) => { if (broken === "1") throw new Error("blocked"); return key === "lpbot-lang" ? (stored || null) : null; } };
globalThis.window.navigator = { language: browser };
const code = (await import("node:fs")).readFileSync(new URL(base + "/theme.js"), "utf8");
new Function("window", "document", code)(globalThis.window, globalThis.document);
console.log(JSON.stringify(root.getAttribute("lang")));
"""


@pytest.mark.parametrize("stored,browser,broken,expected", [
    ("", "zh-CN", "0", "zh-CN"), ("", "zh-TW", "0", "zh-CN"), ("", "en-GB", "0", "en"), ("", "fr", "0", "en"),
    ("en", "zh-CN", "0", "en"), ("zh", "en-US", "0", "zh-CN"), ("bogus", "en-US", "0", "en"), ("en", "zh-CN", "1", "zh-CN"),
])
def test_first_visit_follows_the_browser_and_a_choice_sticks(stored, browser, broken, expected):
    assert run_node(THEME, stored, browser, broken) == expected


APP = r"""
const [shim, base, appFile, payloadFile, storageBroken] = process.argv.slice(1);
const { setReducedMotion, Element } = await import(shim);
setReducedMotion(true);
const fs = await import("node:fs");
const payload = JSON.parse(fs.readFileSync(payloadFile, "utf8"));
const ids = Object.fromEntries(["freshness", "theme", "refresh", "nav", "view", "lang"].map((id) => [id, new Element(id === "view" ? "main" : "div")]));
const html = new Element("html");
html.setAttribute("lang", "zh-CN");
const staticText = new Element("footer");
staticText.dataset.i18n = "app.footer";
const saved = {};
const scrolls = [];
Object.assign(globalThis.document, { getElementById: (id) => ids[id], documentElement: html, title: "",
  querySelectorAll: (sel) => (sel === "[data-i18n]" ? [staticText] : []) });
Object.assign(globalThis.window, { addEventListener() {}, scrollTo: (x, y) => scrolls.push(y), scrollY: 640,
  localStorage: { getItem: (k) => saved[k] ?? null, setItem: (k, v) => { if (storageBroken === "1") throw new Error("blocked"); saved[k] = v; } } });
globalThis.location = { hash: "#/inbox" };
globalThis.setInterval = () => 0;
let fetches = 0;
globalThis.fetch = async (url) => { fetches += 1; return { ok: true, json: async () => JSON.parse(JSON.stringify(payload[url.replace("/api/", "")])) }; };
const tick = () => new Promise((r) => setTimeout(r, 30));
await import(appFile);
await tick();
const details = ids.view.querySelectorAll("details")[0];
details.setAttribute("open", "");  // as a browser does when the owner expands it
const before = { title: ids.view.querySelector("h1").textContent, fetches, lang: html.getAttribute("lang"), button: ids.lang.textContent };
ids.lang.dispatch("click");
await tick();
const after = { title: ids.view.querySelector("h1").textContent, fetches, lang: html.getAttribute("lang"), saved: saved["lpbot-lang"] ?? null,
  footer: staticText.textContent, docTitle: document.title, nav: ids.nav.textContent, open: ids.view.querySelectorAll("details")[0].open === true,
  scroll: scrolls.at(-1), theme: ids.theme.getAttribute("aria-label"), button: ids.lang.getAttribute("aria-label") };
ids.lang.dispatch("click");
await tick();
console.log(JSON.stringify({ before, after, back: { title: ids.view.querySelector("h1").textContent, lang: html.getAttribute("lang") } }));
"""


@pytest.mark.parametrize("broken", ["0", "1"])
def test_language_switch_redraws_in_place_and_persists(inputs, tmp_path, broken):
    app = tmp_path / "app.mjs"
    app.write_text((STATIC / "app.js").read_text().replace('"/static/', f'"{STATIC.as_uri()}/'))
    out = run_node(APP, app.as_uri(), inputs["holds"], broken)
    before, after = out["before"], out["after"]
    assert before["title"] == "提醒" and before["lang"] == "zh-CN" and "中" in before["button"]
    assert after["title"] == "Alerts" and after["lang"] == "en" and after["docTitle"] == "Alerts · LP Dashboard"
    assert after["fetches"] == before["fetches"], "switching must not refetch"
    assert after["open"] is True and after["scroll"] == 640, "open sections and scroll position are kept"
    assert after["footer"].startswith("Reads local files only") and "Overview" in after["nav"] and after["theme"].startswith("Color scheme")
    assert after["button"].startswith("Language: English")
    # Stored when storage works; a blocked storage only loses persistence (the switch itself still works).
    assert after["saved"] == ("en" if broken == "0" else None)
    assert out["back"] == {"title": "提醒", "lang": "zh-CN"}


def test_new_modules_build_dom_without_html_strings():
    for path in ("js/i18n.js", "js/i18n/zh.js", "js/i18n/en.js", "app.js", "theme.js"):
        assert not re.search(r"\.(innerHTML|outerHTML)\b|insertAdjacentHTML|document\.write", (STATIC / path).read_text()), path


WATERFALL = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const i18n = await import(base + "/js/i18n.js");
const charts = await import(base + "/js/charts.js");
const { render } = await import(base + "/js/pages/home.js");
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const out = {};
for (const lang of ["zh", "en"]) {
  i18n.setLang(lang);
  const root = document.createElement("main");
  root.append(...render(data, { rerender() {} }));
  const chart = root.querySelectorAll(".chart").find((svg) => svg.getAttribute("aria-label").includes(i18n.t("home.breakdownChart", { scale: "" }).trim().slice(-6)));
  const axis = chart.querySelectorAll("text").filter((n) => !n.className.includes("value-label")).map((n) => n.textContent);
  out[lang] = { axis, fits: axis.map((text) => charts.axisFits(text, 5)), note: (root.querySelector(".chart-note") || { textContent: null }).textContent };
}
console.log(JSON.stringify(out));
"""


def test_waterfall_axis_labels_fit_in_both_languages(inputs):
    # R1: English hints ("gas+slippage" …) are wider than a bar's column; they move to a note and long labels wrap.
    out = run_node(WATERFALL, inputs["fixtures"])
    assert out["zh"]["axis"] == ["手续费", "成本", "gas+滑点", "区间损益", "倒算", "币价变化", "拿着不动", "美元损益"] and out["zh"]["note"] is None
    assert all(out["en"]["fits"]) and "gas+slippage" not in out["en"]["axis"], out["en"]
    assert out["en"]["axis"] == ["Fees", "Costs", "Range P&L", "Price", "change", "Dollar", "P&L"]
    assert out["en"]["note"] == "Costs: gas+slippage · Range P&L: worked back · Price change: from holding"


# ---------- R2 review ----------

def test_message_params_are_projected_onto_the_template():
    # P2-1: params the template lacks are dropped; text slots keep strings / bilingual text / rebuilt messages only.
    tree = msg("alert.kill_title", name={"key": "word.global", "params": {"wallet": "PRIVATE_WALLET"}, "tx": "PRIVATE_TX"},
               trigger={"key": "no.such.key", "params": {}}, extra="PRIVATE_EXTRA")
    assert tree == {"key": "alert.kill_title", "params": {"name": {"key": "word.global", "params": {}}, "trigger": None}}
    assert msg("kill.gas", v=2.5, t=3)["params"] == {"v": 2.5}, "t has no placeholder in kill.gas"
    assert msg("alert.retired", pair=7)["params"] == {"pair": None}, "a number in a text slot is not text"
    assert msg("alert.retired", pair={"zh": "甲", "en": "A", "secret": 1})["params"] == {"pair": None}
    deep = "x"
    for _ in range(20):
        deep = {"key": "alert.switch_reason", "params": {"reason": deep}}
    assert "x" not in json.dumps(msg("alert.switch_reason", reason=deep))


@pytest.mark.parametrize("rows", ["PRIVATE_WALLET", {"key": "word.global", "params": {"wallet": "PRIVATE_WALLET"}, "tx": "PRIVATE_TX"}])
def test_bad_runner_fields_never_reach_the_api(paths, http_request, rows):
    # P2-1, two review counterexamples through the whole Store.alerts() → /api/alerts path.
    row = {"iso": "2026-10-22T21:15:00Z", "ts": 1792703700, "kind": "universe_scan", "rows": rows, "candidates": 1, "added": 0}
    with paths.alerts.open("a") as stream:
        stream.write(json.dumps(row) + "\n")
    body = http_request("/api/alerts")[2].decode()
    data = json.loads(body)
    scan = next(item for item in data["data"]["items"] if item["kind"] == "universe_scan" and item["iso"] == "2026-10-22T21:15:00Z")
    assert scan["t"]["body"]["params"] == {"rows": None, "candidates": 1, "added": 0}
    assert scan["body"] == "扫描 — 个池，1 个达到候选，新加入 0 个"
    assert "PRIVATE_WALLET" not in body and "PRIVATE_TX" not in body and "wallet" not in body


ROUNDING = r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const i18n = await import(base + "/js/i18n.js");
const ui = await import(base + "/js/ui.js");
const model = await import(base + "/js/model.js");
const money = await import(base + "/js/money.js");
const out = {};
for (const lang of ["zh", "en"]) {
  i18n.setLang(lang);
  out[lang] = { pct: ui.pctText(2.675, false), neg: ui.pctText(-2.675), plain: ui.plain(1.005).textContent, plainPct: ui.plain(2.675, 2, "%").textContent,
    facts: money.moneyFacts(model.performance({ principal: 100, equity: 101, days: 1.15 })).textContent };
}
console.log(JSON.stringify(out));
"""


def test_rounding_matches_the_live_version():
    # P2-2: expected values are what 506559c printed (toFixed rounds the exact binary value: 2.675 → 2.67);
    # English uses the same rounding.
    out = run_node(ROUNDING)
    for lang in ("zh", "en"):
        assert (out[lang]["pct"], out[lang]["neg"], out[lang]["plain"], out[lang]["plainPct"]) == ("2.67%", "−2.67%", "1.00", "2.67%"), lang
    assert "已运行 1.1 天，满 3 天后显示" in out["zh"]["facts"]
    assert "Running 1.1 days; shown after 3 days" in out["en"]["facts"]


MARKS = r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
(await import(base + "/js/i18n.js")).setLang("en");
const { todoList } = await import(base + "/js/pages/inbox.js");
const count = (item) => todoList([{ tone: "info", icon: "bell", ref: "X", ...item }]).querySelectorAll(".zh-only").length;
console.log(JSON.stringify({
  bodyAndKindZh: count({ title: { zh: "标题", en: "Title" }, body: { zh: "正文" }, tag: "等你决定" }),
  allEnglish: count({ title: { zh: "标题", en: "Title" }, body: { zh: "正文", en: "Body" }, tag: { zh: "计划", en: "Planned" } }),
  allChinese: count({ title: "标题", body: "正文", tag: "计划" }),
  kindOnly: count({ title: { zh: "标题", en: "Title" }, body: { zh: "正文", en: "Body" }, tag: "计划" }),
}));
"""


def test_an_item_with_any_chinese_only_field_is_marked_once():
    # P3: a translated title with a Chinese-only note or kind is still marked, once per item.
    assert run_node(MARKS) == {"bodyAndKindZh": 1, "allEnglish": 0, "allChinese": 1, "kindOnly": 1}


# ---------- R3: no live position, aligned slot cards, plain last decisions ----------

def flat_inputs(tmp_path):
    """fixtures + the real 10-24 shape: live_status.json with position {} and the follower's log ending in a halt exit."""
    data_dir = tmp_path / "flat"
    data_dir.mkdir()
    build("fixtures", tmp=data_dir)
    shutil.copyfile(ROOT / "fixtures/dashboard/live_status_flat.json", data_dir / "live_status.json")
    shutil.copyfile(ROOT / "fixtures/dashboard/live_alerts_flat.log", data_dir / "live_alerts.log")
    return store_of(data_dir)


def store_of(data_dir):
    return Store(Paths(status=data_dir / "status.json", alerts=data_dir / "alerts.log", live_status=data_dir / "live_status.json",
                        recon=data_dir / "recon_daily.jsonl", books_dir=data_dir, decisions=data_dir / "decisions.json",
                        tournament=data_dir / "tournament.json", portfolio_daily=data_dir / "portfolio_daily.jsonl"),
                 now=lambda: datetime(2026, 10, 24, 6, 40, tzinfo=UTC))


def test_flat_live_position_is_a_normal_state(tmp_path):
    store = flat_inputs(tmp_path)
    live = store.live()
    assert live["available"], live
    d = live["data"]
    assert d["position_open"] is False and d["range"] is None and d["sync_state"] == "flat" and d["pool"] is None
    assert d["exit"] == {"why": "halted", "iso": "2026-10-24T06:21:34Z"}
    assert d["principal_usd"] == 90.0 and d["eval"]["equity"] == pytest.approx(88.07333158144793)
    assert "tx_hashes" not in json.dumps(live) and "0x46096f" not in json.dumps(live)
    slots = {row["slot"]: row["data"] for row in store.slots()["data"]["items"]}
    assert (slots["main"]["real_money"], slots["main"]["live_open"]) == (True, False)
    assert not slots["satellite"]["real_money"] and not slots["stock"]["real_money"]
    overview = store.overview()
    assert overview["data"]["live"]["available"]


def test_exit_reason_categories_and_missing_log(tmp_path):
    store = flat_inputs(tmp_path)
    log = store.paths.live_alerts_path
    log.write_text(log.read_text() + json.dumps({"iso": "2026-10-24T06:30:00Z", "kind": "live_exit", "why": "pool switch a -> b"}) + "\n")
    assert store.live()["data"]["exit"] == {"why": "pool_switch", "iso": "2026-10-24T06:30:00Z"}
    log.write_text(log.read_text() + json.dumps({"iso": "2026-10-24T06:31:00Z", "kind": "live_exit", "why": "SECRET_RAW_WHY"}) + "\n")
    assert store.live()["data"]["exit"]["why"] == "other" and "SECRET_RAW_WHY" not in json.dumps(store.live())
    log.write_text(log.read_text() + json.dumps({"iso": "2026-10-24T06:32:00Z", "kind": "live_open", "why": "x"}) + "\n")
    assert store.live()["data"]["exit"] is None, "an open after the exit: no exit to explain"
    log.unlink()
    live = store.live()
    assert live["available"] and live["data"]["exit"] is None and any("live_alerts.log" in w for w in live["warnings"])


FLAT_PAGES = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const i18n = await import(base + "/js/i18n.js");
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const out = {};
for (const lang of ["zh", "en"]) {
  i18n.setLang(lang);
  const home = document.createElement("main");
  home.append(...(await import(base + "/js/pages/home.js")).render(data, { rerender() {} }));
  const positions = document.createElement("main");
  positions.append(...(await import(base + "/js/pages/positions.js")).render(data, { rerender() {} }));
  const liveCard = home.querySelectorAll(".card").find((c) => c.querySelector("h2") && c.querySelector("h2").textContent.includes(i18n.t("home.liveCard")));
  const cards = positions.querySelectorAll(".slot-grid");
  out[lang] = { live: liveCard.textContent, ruler: liveCard.querySelectorAll(".ruler").length, overview: home.querySelector(".ov-live").textContent,
    slots: cards.map((c) => c.textContent), rows: cards.map((c) => c.children.length), decisions: positions.querySelectorAll(".decision").map((n) => n.textContent) };
}
console.log(JSON.stringify(out));
"""


def test_flat_pages_say_exited_and_why(tmp_path):
    store = flat_inputs(tmp_path)
    data = {route: getattr(store, route)() for route in ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")}
    path = tmp_path / "flat.json"
    path.write_text(json.dumps(data))
    out = run_node(FLAT_PAGES, path)
    zh, en = out["zh"], out["en"]
    assert "已空仓" in zh["live"] and "全局停机后自动全部撤出" in zh["live"] and zh["ruler"] == 0 and "$88.07" in zh["live"]
    assert "No position (exited)" in en["live"] and "Everything exited automatically after the full halt" in en["live"] and en["ruler"] == 0
    assert "$90.00" in zh["overview"] and "−$1.93" in zh["overview"] and "$88.07" in en["overview"]
    assert "真钱跟随 · 当前空仓" in zh["slots"][0] and "Real money follows · no position now" in en["slots"][0]
    assert "数据不可用" not in zh["live"] and "Data unavailable" not in en["live"]
    assert zh["rows"] == en["rows"] == [7, 7, 7], "every slot card has the same seven rows (aligned columns)"


def test_last_decisions_are_plain_words(tmp_path):
    store = flat_inputs(tmp_path)
    status = json.loads((store.paths.status).read_text())
    examples = {"main": {"action": "remint", "reason": "lazy remint: |tick-centre|=94 > 0.5*155", "outcome": "remint", "ts": 1792822000},
                "satellite": {"action": "blocked", "trigger": "slot_line", "reason": "logical slot held for owner", "ts": 1792822000},
                "stock": {"action": "remint", "reason": "out of range: remint", "outcome": "refused: wait", "ts": 1792822000}}
    for slot, raw in examples.items():
        status["slots"][slot]["last_decision"] = raw
    store.paths.status.write_text(json.dumps(status))
    data = {route: getattr(store, route)() for route in ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")}
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps(data))
    out = run_node(FLAT_PAGES, path)
    assert [text.split("·")[0].strip() for text in out["zh"]["decisions"]] == ["最近决定：重铺", "最近决定：被风控拦下", "最近决定：暂不操作"]
    assert "价格离区间中心太远，重铺" in out["zh"]["decisions"][0] and "槽已停（槽级总账线），等你确认放行" in out["zh"]["decisions"][1]
    assert "价格出了区间，先等一等再决定要不要重铺" in out["zh"]["decisions"][2]
    assert "Price moved too far from the range center" in out["en"]["decisions"][0] and "Slot stopped (slot loss line)" in out["en"]["decisions"][1]
    assert "Last decision: No action this time" in out["en"]["decisions"][2]
    for lang in ("zh", "en"):
        joined = " ".join(out[lang]["decisions"])
        assert "tick-centre" not in joined and "logical slot" not in joined and "out of range" not in joined, joined
    assert decision({"action": "hold", "reason": "something new from lpbot"})["plain"] == "详情见日志"
    assert decision({"action": "restore_quote", "reason": ""})["label"] == "其他操作"
    assert decision({"action": "blocked", "reason": "kill level weird"})["plain"] == "详情见日志"


def test_slot_cards_share_rows_on_wide_screens():
    css = (STATIC / "style.css").read_text()
    wide = re.search(r"@media \(min-width: 1100px\) \{\s*\.slot-grid \{([^}]*)\}", css).group(1)
    assert "grid-template-rows: subgrid" in wide and "grid-row: span 7" in wide
    assert re.search(r"\.slot-card > \.slot-fill \{ display: none; \}", css), "empty rows take no space in one column"


# ---------- R4 review: ledger refusals on the legacy path ----------

def test_rejected_outcomes_are_not_shown_as_done(tmp_path):
    # lpbot paper/ledger.py returns open_rejected / remint_rejected / reenter_rejected and paper/engine.py writes them as
    # the outcome; main and stock (no management) take this path. Nothing happened, so it must not read 重铺 / 开仓.
    store = flat_inputs(tmp_path)
    status = json.loads(store.paths.status.read_text())
    examples = {"main": {"action": "remint", "reason": "out of range: remint", "outcome": "remint_rejected", "ts": 1792822000},
                "satellite": {"action": "open", "reason": "no position: open", "outcome": "open_rejected", "ts": 1792822000},
                "stock": {"action": "open", "reason": "no position: open", "outcome": "reenter_rejected", "ts": 1792822000}}
    for slot, raw in examples.items():
        status["slots"][slot]["last_decision"] = raw
    store.paths.status.write_text(json.dumps(status))
    data = {route: getattr(store, route)() for route in ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")}
    path = tmp_path / "rejected.json"
    path.write_text(json.dumps(data))
    out = run_node(FLAT_PAGES, path)
    for text in out["zh"]["decisions"]:
        assert "最近决定：暂不操作" in text and "执行被拒（状态未变）" in text, text
        assert "重铺" not in text and "开仓" not in text, text
    for text in out["en"]["decisions"]:
        assert "Last decision: No action this time" in text and "Execution was rejected (nothing changed)" in text, text
        assert "opened" not in text.lower() and "range reset" not in text.lower(), text


@pytest.mark.parametrize("row", [{"why": {}, "iso": "2026-10-24T06:40:00Z"}, {"why": "halted", "iso": []}, {"why": "halted"}])
def test_malformed_exit_row_warns(tmp_path, row):
    store = flat_inputs(tmp_path)
    log = store.paths.live_alerts_path
    log.write_text(log.read_text() + json.dumps({"kind": "live_exit", "ts": 1792823000, **row}) + "\n")
    live = store.live()
    assert live["available"] and any(w == "最近一次真钱撤出记录格式不对，原因或时间按未知处理" for w in live["warnings"])
    assert live["data"]["exit"]["why"] == ("other" if row.get("why") == {} else "halted")


def test_well_formed_exit_row_has_no_warning(tmp_path):
    assert not any("撤出" in w for w in flat_inputs(tmp_path).live()["warnings"])
