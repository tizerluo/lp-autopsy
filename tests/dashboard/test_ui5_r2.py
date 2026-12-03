"""UI-T5 round 2 review: legend never shows pool equity as slot equity, alert badge AA, roll never flips sign.

The DOM checks render the real page modules in Node with tests/dom_shim.mjs, fed by the store's own API output.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lpbot.dashboard.server import STATIC
from .test_ui5 import CSS, DARK, LIGHT, contrast

SHIM = Path(__file__).with_name("dom_shim.mjs")
POOL_EQUITY = 1019.7364330505205

HOME = r"""
const [shim, base, file] = process.argv.slice(1);
await import(shim);
const { render } = await import(base + "/js/pages/home.js");
const data = JSON.parse((await import("node:fs")).readFileSync(file, "utf8"));
const root = document.createElement("main");
root.append(...render(data, { rerender() {} }));
const overview = root.querySelector(".overview");
console.log(JSON.stringify({
  legend: overview.querySelectorAll(".ov-legend li").map((li) => li.textContent),
  donut: overview.querySelectorAll(".donut text").map((t) => t.textContent),
  table: root.querySelectorAll(".t-row").map((row) => row.textContent),
}));
"""

ROLL = r"""
const [shim, base] = process.argv.slice(1);
const { runFrames, setReducedMotion } = await import(shim);
const ui = await import(base + "/js/ui.js");
const roll = (from, to, kind = "pct") => {
  const box = ui.el("div", {}, [ui.delta(to, kind, { arrow: true, roll: "x" })]);
  ui.rollNumbers(box, { x: from });
  const first = box.textContent;
  runFrames([200]);
  const middle = box.textContent;
  runFrames([1000]);
  return { first, middle, last: box.textContent };
};
const out = { cross: roll(1, -2), crossUsd: roll(-5, 3, "usd"), same: roll(-1, -2), fresh: roll(undefined, -2) };
setReducedMotion(true);
out.reduced = roll(1, -2);
console.log(JSON.stringify(out));
"""


def run_node(script, *args):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; DOM checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", script, str(SHIM), "file://" + str(STATIC), *map(str, args)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def home_data(store, tmp_path, main_slot_equity="keep"):
    data = {route: getattr(store, route)() for route in ("overview", "slots", "controls", "decisions", "alerts")}
    main = next(item for item in data["slots"]["data"]["items"] if item["slot"] == "main")
    if main_slot_equity != "keep":
        # Since UI-T6 the slot list prefers lpbot's lifetime figures; drop main's so the list's fallback path is exercised.
        main["data"]["scales"]["k1000"].update(slot_equity=main_slot_equity, equity=POOL_EQUITY, lifetime=None)
    path = tmp_path / "home.json"
    path.write_text(json.dumps(data))
    return path


# ---------- P1: legend must not show the pool fallback as the slot's equity ----------

def test_p1_legend_hides_pool_equity_when_slot_equity_missing(store, tmp_path):
    out = run_node(HOME, home_data(store, tmp_path, main_slot_equity=None))
    main = next(text for text in out["legend"] if text.startswith("主槽"))
    assert "1,019.74" not in main and "槽权益未知" in main and "—" in main, main
    # Other slots keep their own figures; no share or total is computed from a mixed set.
    assert all(re.search(r"\$\d", text) for text in out["legend"] if not text.startswith("主槽"))
    assert all(text.rstrip().endswith("—") for text in out["legend"] if not text.startswith("主槽"))
    assert out["donut"] == ["—", "槽权益不全"]
    # The slot list below names the fallback for what it is.
    row = next(text for text in out["table"] if text.startswith("主槽"))
    assert "当前池权益" in row and "1,019.74" in row


def test_p1_legend_with_all_slot_equity_shows_values_and_shares(store, tmp_path):
    out = run_node(HOME, home_data(store, tmp_path))
    assert len(out["legend"]) == 3 and all(re.search(r"\$\d.*\d+%$", text) for text in out["legend"]), out["legend"]
    assert not any("槽权益未知" in text for text in out["legend"])
    assert out["donut"][1] == "三槽合计" and out["donut"][0].startswith("$")


# ---------- P2: the alert badge is real text and must pass AA in both themes ----------

def test_p2_nav_badge_uses_theme_tokens_that_pass_aa():
    rule = re.search(r"\.nav \.count \{([^}]*)\}", CSS).group(1)
    assert "background: var(--neg)" in rule and "color: var(--on-neg)" in rule
    for mode, t in (("dark", DARK), ("light", LIGHT)):
        assert contrast(t["on-neg"], t["neg"]) >= 4.5, mode


def test_p2_no_colour_literals_outside_token_blocks():
    # A hard-coded colour (like the old #fff badge text) escapes the token AA checks; colours live in tokens only.
    rest = re.sub(r':root(?::not\(\[data-theme="dark"\]\))?(?:\[data-theme="light"\])? \{[^}]*\}', "", CSS)
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(|(?<![\w-])(?:white|black)(?![\w-])", rest)


# ---------- P3: a roll never shows the opposite sign of its final value ----------

def test_p3_roll_never_crosses_sign():
    out = run_node(ROLL)
    for case in ("cross", "crossUsd"):
        frames = out[case]
        final_sign = "−" if "−" in frames["last"] else "+"
        other = "+" if final_sign == "−" else "−"
        assert other not in frames["first"] and other not in frames["middle"], (case, frames)
    assert out["cross"]["first"] == "▼0.00%" and out["cross"]["last"] == "▼−2.00%"
    assert out["crossUsd"]["last"] == "▲+$3.00"
    assert out["same"]["first"] == "▼−1.00%" and out["same"]["last"] == "▼−2.00%"
    assert out["fresh"]["first"] == "▼0.00%"
    assert out["reduced"] == {"first": "▼−2.00%", "middle": "▼−2.00%", "last": "▼−2.00%"}
