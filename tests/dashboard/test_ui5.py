"""UI-T5 exchange-style redesign: colour tokens (AA, teal vs gain green), shared helpers, motion rules."""

import colorsys
import json
import re
import shutil
import subprocess

import pytest

from lpbot.dashboard.server import STATIC

CSS = (STATIC / "style.css").read_text()


def tokens(block):
    return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", block))


DARK = tokens(re.search(r":root \{(.*?)\}", CSS, re.S).group(1))
LIGHT = tokens(re.search(r':root\[data-theme="light"\] \{(.*?)\}', CSS, re.S).group(1))


def rgb(hex_colour):
    return [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]


def luminance(hex_colour):
    channel = lambda v: v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = map(channel, rgb(hex_colour))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def tint(fg, bg, alpha):
    return "#" + "".join(f"{round((f * alpha + b * (1 - alpha)) * 255):02x}" for f, b in zip(rgb(fg), rgb(bg)))


def hue(hex_colour):
    return colorsys.rgb_to_hls(*rgb(hex_colour))[0] * 360


def test_light_tokens_are_identical_for_system_and_manual_switch():
    system = tokens(re.search(r'@media \(prefers-color-scheme: light\) \{\s*:root:not\(\[data-theme="dark"\]\) \{(.*?)\}', CSS, re.S).group(1))
    assert system == LIGHT and set(LIGHT) == set(DARK)


@pytest.mark.parametrize("mode,t", [("dark", DARK), ("light", LIGHT)])
def test_text_tokens_pass_aa_on_every_surface_and_pill(mode, t):
    surfaces = [t["bg"], t["surface"], t["surface-2"]]
    for name in ("text", "muted", "faint", "accent", "pos", "neg", "warn"):
        for surface in surfaces:
            assert contrast(t[name], surface) >= 4.5, (mode, name, surface)
    assert contrast(t["on-accent"], t["accent-fill"]) >= 4.5, mode


# Every translucent tint (style.css `--*-soft`: colour, fill token, alpha) with the text colour drawn on it.
SOFT = {"pos-soft": ("pos", "pos", .14), "neg-soft": ("neg", "neg", .14), "warn-soft": ("warn", "warn", .15), "accent-soft": ("accent", "accent-fill", .14)}


def test_soft_tints_are_the_ones_listed_here():
    # Keeps SOFT in step with style.css: same tints, same fill token, same alpha.
    declared = {name: (fill, int(pct)) for name, fill, pct in
                re.findall(r"--([\w-]+-soft): color-mix\(in srgb, var\(--([\w-]+)\) (\d+)%, transparent\)", CSS)}
    assert declared == {name: (fill, round(alpha * 100)) for name, (_, fill, alpha) in SOFT.items()}


@pytest.mark.parametrize("mode,t", [("dark", DARK), ("light", LIGHT)])
@pytest.mark.parametrize("carrier", ["bg", "surface", "surface-2"])
@pytest.mark.parametrize("soft", sorted(SOFT))
def test_tinted_labels_pass_aa_on_every_carrier(mode, t, carrier, soft):
    # A tint is transparent, so its real colour depends on what it sits on: chips and notices appear on the page
    # (bg), in cards (surface) and inside decision boxes / chart wells (surface-2). R3: 「稳定」 on surface-2.
    text, fill, alpha = SOFT[soft]
    assert contrast(t[text], tint(t[fill], t[carrier], alpha)) >= 4.5, (mode, soft, carrier)


def test_r3_stability_chips_on_decision_box_light():
    # The direct counterexample: chip.good / chip.warn inside .decision (surface-2) in light mode, 11.5px text.
    assert "background: var(--surface-2)" in re.search(r"\.decision \{([^}]*)\}", CSS).group(1)
    for text, alpha in (("pos", .14), ("warn", .15)):
        assert contrast(LIGHT[text], tint(LIGHT[text], LIGHT["surface-2"], alpha)) >= 4.5, text


@pytest.mark.parametrize("mode,t", [("dark", DARK), ("light", LIGHT)])
def test_teal_and_gain_green_are_far_apart(mode, t):
    # Owner rule: teal is brand / links / tabs only; gains stay green and must not read as teal.
    for teal in (t["accent"], t["accent-fill"]):
        assert abs(hue(teal) - hue(t["pos"])) >= 50, (mode, teal, t["pos"])
    assert 100 <= hue(t["pos"]) <= 140, "gain green leans yellow-green, away from teal"


def test_no_neumorphic_shadows_or_old_palettes_left():
    assert "--raise" not in CSS and "--inset" not in CSS and "data-palette" not in CSS
    assert not re.search(r"#(7a4fe0|3a5ce6|e9b949)", CSS, re.I), "blue-purple / gold leftovers"


def test_motion_respects_reduced_motion():
    assert re.search(r"@media \(prefers-reduced-motion: reduce\) \{ \* \{ animation: none !important; transition: none !important; \} \}", CSS)
    ui = (STATIC / "js/ui.js").read_text()
    assert 'matchMedia("(prefers-reduced-motion: reduce)")' in ui and "ms = 400" in ui


def test_numbers_roll_only_on_first_load_or_manual_refresh():
    app = (STATIC / "app.js").read_text()
    assert "rollNext = manual || !rendered;" in app
    assert 'addEventListener("click", () => refresh(true))' in app and "setInterval(() => refresh(false), 60_000)" in app


def test_skeleton_is_static_first_load_markup_only():
    html = (STATIC / "index.html").read_text()
    assert 'class="skeleton" aria-hidden="true"' in html and 'role="status">正在读取本地快照' in html
    assert "skeleton" not in (STATIC / "app.js").read_text(), "refreshes must never put the skeleton back"


NODE = r"""
const base = process.argv[1];
const model = await import(base + "/js/model.js");
globalThis.document = undefined;
const charts = await import(base + "/js/charts.js");
const ui = await import(base + "/js/ui.js");
const slot = (name, k) => ({ slot: name, available: true, data: { scales: { k1000: k } } });
const full = model.slotShares([slot("main", { slot_equity: 600, equity: 610 }), slot("satellite", { slot_equity: 300 }), slot("stock", { slot_equity: 100 })]);
const mixed = model.slotShares([slot("main", { slot_equity: 600 }), slot("satellite", { slot_equity: null, equity: 300 }), { slot: "stock", available: false }]);
const icons = Object.fromEntries(Object.entries(ui.ICONS).map(([k, v]) => [k, Array.isArray(v) && v.length > 0 && v.every((n) => typeof n[0] === "string" && typeof n[1] === "object")]));
const ys = [10, 40, 40, 5, 20], coords = ys.map((y, i) => [i * 10, y]);
const path = charts.smoothPath(coords);
console.log(JSON.stringify({ full, mixed, icons, path, coords }));
"""


@pytest.fixture(scope="module")
def frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend logic checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", NODE, "file://" + str(STATIC)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_slot_shares_only_when_every_slot_has_its_own_equity(frontend):
    assert frontend["full"]["total"] == pytest.approx(1000)
    assert [row["share"] for row in frontend["full"]["rows"]] == pytest.approx([0.6, 0.3, 0.1])
    mixed = frontend["mixed"]
    assert mixed["total"] is None and all(row["share"] is None for row in mixed["rows"])
    assert [row["label"] for row in mixed["rows"]] == ["槽当前权益", "当前池权益", "槽权益未知"]


def test_every_icon_resolves_to_vendored_nodes(frontend):
    assert frontend["icons"] and all(frontend["icons"].values()), frontend["icons"]
    for name in re.findall(r'icon\("(\w+)"', "".join(p.read_text() for p in (STATIC / "js").rglob("*.js")) + (STATIC / "app.js").read_text()):
        assert name in frontend["icons"], name


def test_smooth_curve_never_overshoots_its_points(frontend):
    # Each cubic segment's control points stay between its two end values: no invented peak or dip.
    numbers = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", frontend["path"])]
    segments = numbers[2:]
    ys = [y for _, y in frontend["coords"]]
    for i in range(len(ys) - 1):
        _, c1y, _, c2y, _, _ = segments[i * 6:(i + 1) * 6]
        lo, hi = min(ys[i], ys[i + 1]), max(ys[i], ys[i + 1])
        assert lo - 1e-6 <= c1y <= hi + 1e-6 and lo - 1e-6 <= c2y <= hi + 1e-6, (i, c1y, c2y)
