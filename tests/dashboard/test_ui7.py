"""UI-T7: glossary (single source), term popovers on every page, plain copy (no internal codes or field names)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lpbot.dashboard.server import STATIC

ROOT = Path(__file__).resolve().parents[2]
SHIM = Path(__file__).with_name("dom_shim.mjs")
PAGES = ("home", "positions", "inbox", "research")


def run_node(script, *args):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", script, str(SHIM), "file://" + str(STATIC), *map(str, args)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


GLOSSARY = r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const { GLOSSARY } = await import(base + "/js/glossary.js");
console.log(JSON.stringify(GLOSSARY));
"""


@pytest.fixture(scope="module")
def glossary():
    return run_node(GLOSSARY)


def test_every_glossary_entry_is_complete(glossary):
    assert len(glossary) >= 40
    for key, entry in glossary.items():
        assert set(entry) in ({"name", "short", "body"}, {"name", "short", "body", "applies"}), key
        assert entry["name"] and entry["short"] and entry["body"], key
        assert len(entry["short"]) <= 20, (key, entry["short"])
        sentences = [s for s in re.split(r"[。！？]", entry["body"]) if s.strip()]
        assert 2 <= len(sentences) <= 4, (key, len(sentences))
    assert len({entry["name"] for entry in glossary.values()}) == len(glossary), "one name per concept"


def test_copy_guide_lists_the_glossary(glossary):
    guide = (ROOT / "docs/dashboard/copy-guide.md").read_text()
    rows = dict(re.findall(r"^\| `([\w.]+)` \| ([^|]+?) \|", guide, re.M))
    assert rows == {key: entry["name"] for key, entry in glossary.items()}


RENDER = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const out = {};
for (const page of ["home", "positions", "inbox", "research"]) {
  const { render } = await import(`${base}/js/pages/${page}.js`);
  const root = document.createElement("main");
  root.append(...render(data, { rerender() {} }));
  const text = (node, skip) => node.nodeType === 3 ? node.data : skip(node) ? "" : node.childNodes.map((c) => text(c, skip)).join(" ");
  out[page] = {
    all: text(root, (n) => n.className.split(" ").includes("cmd")),
    visible: text(root, (n) => ["cmd", "popover"].some((c) => n.className.split(" ").includes(c))),
    terms: root.querySelectorAll("[data-term]").flatMap((n) => n.dataset.term.split(" ")),
  };
}
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    from .conftest import NOW  # noqa: F401  (same clock as the store fixture)
    from lpbot.dashboard.loaders import Paths, Store
    tmp = tmp_path_factory.mktemp("ui7")
    for path in (ROOT / "fixtures/dashboard").iterdir():
        shutil.copyfile(path, tmp / path.name)
    shutil.copyfile(ROOT / "fixtures/dashboard_data/tournament.json", tmp / "tournament.json")
    (tmp / "decisions.json").write_text(json.dumps({"updated": "2026-10-22T22:00:00Z", "items": [
        {"id": "C1", "kind": "已上线", "title": "示例事项", "note": "示例说明", "owner_action": False},
        {"id": "D1", "kind": "待业主", "title": "示例待决", "note": "示例说明", "owner_action": True}]}))
    store = Store(Paths(status=tmp / "status.json", alerts=tmp / "alerts.log", live_status=tmp / "live_status.json",
                        recon=tmp / "recon_daily.jsonl", books_dir=tmp, decisions=tmp / "decisions.json",
                        tournament=tmp / "tournament.json", portfolio_daily=tmp / "portfolio_daily.jsonl"))
    data = {route: getattr(store, route)() for route in ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")}
    path = tmp / "data.json"
    path.write_text(json.dumps(data))
    return run_node(RENDER, path)


# Internal codes, field names and words the copy guide bans (docs/copy-guide.md §1).
BANNED = [r"\bP\d+-T\d+\b", r"\b[CDN]\d{1,3}\b", r"\bUI-T\d\b",
          r"\b(?:total_pct|net_pct|net|hodl|wtd_\w+|no_remint|exit_slot|halt_all|freeze|kill_event|slot_switch|kill_level)\b",
          r"\b(?:budget_usd|capital_usd|principal_usd|equity_a|lifetime|eval)\b", r"\w+\.jsonl?\b", r"\bstatus\.json\b",
          r"\b(?:main|satellite|stock)\b", r"口径", r"推算", r"反推", r"重铸", r"\bP1\b"]
CODES = r"\b(?:k1000|dust|primary|strict|k0\.5|k2)\b"


@pytest.mark.parametrize("page", PAGES)
def test_rendered_copy_has_no_internal_codes(pages, page):
    text = pages[page]["all"]
    for pattern in BANNED:
        assert not re.search(pattern, text), (page, pattern, re.search(pattern, text) and text[max(0, re.search(pattern, text).start() - 30):re.search(pattern, text).end() + 30])
    for match in re.finditer(CODES, text):
        around = text[match.start() - 1:match.end() + 1]
        assert around == f"（{match.group()}）", (page, text[max(0, match.start() - 20):match.end() + 20])


# Terms that must have an「i」on any page where they appear (visible text, outside popovers).
MUST_EXPLAIN = {
    "k1000": r"k1000|标准规模", "dust": r"dust|小额规模", "primary": r"primary", "k0.5": r"k0\.5", "k2": r"\(k2\)|（k2）", "strict": r"strict",
    "no_remint": r"暂停重铺", "exit_slot": r"退出槽位", "freeze": r"冻结操作", "halt_all": r"全局停机", "cooldown": r"冷却",
    "week_loss": r"组合周亏止损", "usd_stop": r"美元止损", "slot_line": r"槽级总账线", "net": r"相对拿着不动",
    "range_pnl": r"区间损益", "deviation": r"与纸面偏差", "arena": r"擂台", "recommended": r"推荐组", "control": r"对照组",
    "best": r"37 组里最佳", "max_drawdown": r"最大回撤", "stability": r"稳定性", "backup": r"备选池",
    "live_drawdown": r"真钱跟随槽回撤止损", "drawdown_alert": r"组合回撤提醒",
    "engine_lag": r"纸面程序(?:落后|停在|变慢|停住)", "feed_down": r"数据源中断|(?:BSC|Robinhood) 中断",
    "feed_unknown": r"(?:BSC|Robinhood) 状态未知|数据源状态未知", "feed_slow": r"(?:BSC|Robinhood) 变慢|数据源变慢",
}


@pytest.mark.parametrize("page", PAGES)
def test_terms_on_a_page_have_explanations(pages, page):
    visible, terms = pages[page]["visible"], set(pages[page]["terms"])
    missing = [key for key, pattern in MUST_EXPLAIN.items() if re.search(pattern, visible) and key not in terms]
    assert not missing, (page, missing)


def test_owner_requested_popovers_exist(pages):
    # Owner: the pool ledger's scale / arm row and every slot card on the research page need explanations.
    assert {"k1000", "dust", "arm", "primary", "k0.5", "k2", "strict", "main", "satellite", "stock"} <= set(pages["positions"]["terms"])
    assert {"main", "satellite", "stock", "arena", "control", "recommended", "best", "max_drawdown", "stability", "overfit"} <= set(pages["research"]["terms"])


def test_glossary_builds_dom_without_html_strings():
    text = (STATIC / "js/glossary.js").read_text()
    assert not re.search(r"\.(innerHTML|outerHTML)\b|insertAdjacentHTML", text)
    for page in PAGES:
        source = (STATIC / f"js/pages/{page}.js").read_text()
        assert "暂停重铸" not in source and "已退出\"" not in source, page


TERM = r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const { term, GLOSSARY } = await import(base + "/js/glossary.js");
const node = term("k1000");
const [button, panel] = node.children;
button.dispatch("click");
console.log(JSON.stringify({ label: button.getAttribute("aria-label"), key: button.dataset.term, open: !panel.hidden,
  text: panel.textContent, expected: GLOSSARY.k1000 }));
"""


def test_term_popover_shows_glossary_text_and_is_labelled():
    out = run_node(TERM)
    assert out["label"] == "什么是「标准规模（k1000）」" and out["key"] == "k1000" and out["open"] is True
    assert out["expected"]["short"] in out["text"] and out["expected"]["body"] in out["text"]
