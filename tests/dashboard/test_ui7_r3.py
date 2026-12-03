"""UI-T7 rounds 3–4 review: rule terms say what lpbot does, for which slot and since when.

These tests recompute the worked examples written in the glossary with a local copy of the rule as lpbot implemented it
when this was written (read-only sources cited per test). They catch wording that contradicts those rules; they cannot
notice when lpbot itself changes a rule upstream — that is covered by the deploy checklist item「核对术语表」
(docs/copy-guide.md §8). Also: popover focus survives a deferred redraw on the same slot.
"""

import json
import math
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lpbot.dashboard.server import STATIC

ROOT = Path(__file__).resolve().parents[2]
SHIM = Path(__file__).with_name("dom_shim.mjs")
RULE_TERMS = ("primary", "k0.5", "k2", "strict", "satellite", "oor_wait", "payback", "usd_stop", "slot_line", "week_loss",
              "halt_all", "cooldown", "live_drawdown", "drawdown_alert")


def run_node(script, *args):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed; frontend checks need it")
    result = subprocess.run([node, "--input-type=module", "-e", script, str(SHIM), "file://" + str(STATIC), *map(str, args)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def g():
    return run_node(r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const { GLOSSARY } = await import(base + "/js/glossary.js");
console.log(JSON.stringify(GLOSSARY));
""")


def text(entry):
    return entry["body"] + " " + entry.get("applies", "")


def test_rule_terms_say_which_slot_and_since_when(g):
    for key in RULE_TERMS:
        assert g[key].get("applies"), f"{key}: rule terms need 适用（哪个槽、从哪天起）"
    # management since 10-23 04:40Z (satellite); slots.main enabled since 11-04 14:00Z; stock disabled (strategy.yaml:21-38)
    for key in ("oor_wait", "payback", "usd_stop", "slot_line"):
        applies = g[key]["applies"]
        assert "卫星槽 10-23 起" in applies and "主槽 11-04 UTC 14:00 起" in applies and "股票槽不用" in applies, key
        assert "只有卫星槽" not in applies, key


def test_main_slot_management_numbers(g):
    # slots.main.remint {oor_wait_s: 7200, payback_max_h: 24}; default remint {oor_wait_s: 1800, payback_max_h: 6};
    # both payback_window_h 24 (strategy.yaml:27, :37). The short line must not carry only one slot's number.
    oor, pay = g["oor_wait"], g["payback"]
    assert "主槽等 2 小时，卫星槽等 30 分钟" in oor["body"]
    assert "（2 小时）" in oor["applies"] and "（30 分钟）" in oor["applies"] and "每 5 分钟" in oor["applies"]
    assert "主槽 24 小时以内、卫星槽 6 小时以内才铺" in pay["body"] and "过去 24 小时" in pay["body"]
    assert "（24 小时）" in pay["applies"] and "（6 小时）" in pay["applies"]
    for entry in (oor, pay):
        assert not re.search(r"\d", entry["short"]), entry["short"]


def test_glossary_has_no_stale_main_slot_facts(g):
    # Main pool is FXIon/USDT since 10-29; main has usd_stop and slot_ledger_line since 11-04 14:00Z.
    everything = json.dumps(g, ensure_ascii=False)
    assert "FXIon/WBNB" not in everything and "WBNB" not in g["main"]["body"]
    assert "11-04 UTC 14:00" in g["main"]["body"] and "管仓规则" in g["main"]["body"]
    for key in ("usd_stop", "slot_line"):
        assert not re.search(r"主槽[^；。]*(未启用|还没启用|没启用)", text(g[key])), key
    for key, entry in g.items():
        assert not re.search(r"主槽[和、]股票槽每天", text(entry)), key


def lazy_remint(lo, hi, tick, lazy_frac=0.5):
    # lpbot/src/lpbot/strategy/daily_reset.py:68-77 (primary lazy_frac 0.5, config/strategy.yaml:2)
    if not lo <= tick < hi:
        return True
    centre, half = (lo + hi) / 2, (hi - lo) / 2
    return abs(tick - centre) > lazy_frac * half


def test_primary_example_matches_the_lazy_rule(g):
    body = g["primary"]["body"]
    assert "中心到边界距离的一半" in body and "四分之一个区间宽" in body and "半个区间宽度" not in body
    lo, hi, offset = map(int, re.search(r"\[(-?\d+), (-?\d+)\]，价格偏到 (\d+)", body).groups())
    assert lazy_remint(lo, hi, (lo + hi) // 2 + offset) is True and "会重铺" in body
    assert lazy_remint(lo, hi, (lo + hi) // 2 + 40) is False  # 40 ≤ 50: hold
    # Which slots: main / stock daily at UTC 0; satellite lazy 1.0 from 10-17, management from 10-23 (strategy.yaml:12, :21).
    assert "股票槽（主槽在 11-04 UTC 14:00 之前也是）每天 UTC 0 点" in body and "10-17" in body and "10-23" in body
    assert "主槽 11-04 UTC 14:00 起也由管仓规则接管" in body


def test_shadow_widths_are_targets_snapped_to_ticks(g):
    # lpbot/src/lpbot/strategy/ranges.py:25-29: at least one tick spacing each side, snapped to the grid.
    for key in ("k0.5", "k2"):
        assert "目标" in g[key]["body"] and "对齐刻度" in g[key]["body"], key
    assert "一样宽" in g["k0.5"]["body"]


def test_strict_is_overridden_on_the_satellite(g):
    # management in_range_lazy_frac null -> 1.0 for every arm of the slot (management.py:566-567, engine.py:981-983)
    body = g["strict"]["body"]
    assert "卫星槽 10-23 起、主槽 11-04 UTC 14:00 起" in body and "不重铺" in body and "一律" not in body
    assert body.startswith("对照方案：股票槽每天检查时")


def net_per_hour(fee_per_hour, notional, sigma_daily, lo, hi):
    # lpbot/src/lpbot/paper/management.py:95-125 (divergence_loss_per_hour, estimate_payback)
    fraction = -math.expm1(-(hi - lo) * math.log(1.0001) / 4)
    return fee_per_hour - notional * sigma_daily ** 2 / (192 * fraction)


def test_payback_example_deducts_expected_range_loss(g):
    body = g["payback"]["body"]
    # lpbot subtracts a NON-NEGATIVE expected loss; the signed range P&L (usually negative) must not be "subtracted".
    assert "扣除预计的区间损耗（按正数计）" in body and "区间损益" not in body and "6 小时以内才铺" in body
    # Review counterexample: $1/h fees, $5 cost looks like 5 h, but the expected range loss makes net negative.
    net = net_per_hour(1.0, 1000, 0.1, -200, 200)
    assert net == pytest.approx(-4.23, abs=0.01)
    hours = 5.0 / net if net > 0 else None
    assert hours is None and "手续费每小时 $1、重铺成本 $5" in body and "区间损耗每小时比 $1 还多" in body and "就不铺" in body
    assert net_per_hour(1.0, 1000, 0.1, -200, 200) + 2 * 5.2346788129 == pytest.approx(6.2346788129, abs=1e-6)  # sign flip


def usd_stop_line(principal, peak, x=0.10, z=0.20, a=0.10):
    # risk usd_stop {x: .10, z: .20, a: .10, confirm_checks: 2} (config/strategy.yaml:28)
    line = principal * (1 - x)
    if peak >= principal * (1 + a):
        line = max(line, peak * (1 - z))
    return line


def test_usd_stop_example_matches_the_config(g):
    body = g["usd_stop"]["body"]
    assert usd_stop_line(1000, 1050) == pytest.approx(900) and "没达到 $1100 时线是 $900" in body
    assert usd_stop_line(1000, 1100) == pytest.approx(900)  # reaching 110 % arms the peak line (>=): max(900, 880)
    assert "达到入池价值的 110%" in body and "涨过" not in body and "本金的 90%" not in body
    assert usd_stop_line(1000, 1200) == pytest.approx(960) and "涨到 $1200 后，线变成 $960" in body
    assert "连续两次检查" in body


def test_usd_stop_baseline_is_the_entry_value_and_exit_only_cools_down(g):
    # Episode baseline: open -> capital_usd, reenter -> value then (management.py:330-339); main positions open at the
    # takeover get their value at 11-04 14:00Z (management.py:357-370). Exit: trigger_exit(pool, …) with the defaults
    # cooldown=True, hold=False (management.py:476, killswitch.py:291-300): no release needed.
    zh, en = g["usd_stop"]["body"], dicts_en()["usd_stop"]["body"]
    assert "这一次入池时的价值" in zh and "新开仓用投入的金额" in zh and "重新进场用当时的价值" in zh
    assert "主槽 11-04 UTC 14:00 接管时已开着的仓位用那一刻的价值" in zh
    assert "冷却 72 小时，不用你放行" in zh
    assert "value at this entry" in en and "cools down for 72 hours with no release needed" in en


def test_slot_line_baseline_is_the_takeover_value(g):
    # line.principal: satellite is not deferred, so it is tracked from the engine start (10-15, management.py:254-257) and
    # takes the first deployment's baseline = the principal put in (:341-344), never changed later;
    # main = _slot_equity at the 11-04 14:00Z takeover (management.py:370). Exit holds the slot (hold=True, :458).
    zh, en = g["slot_line"]["body"], dicts_en()["slot_line"]["body"]
    assert "最初的本金" not in zh and "original principal" not in en.lower()
    assert "卫星槽是 10-15 开跑时投入的本金（10-23 起才真正执行这条线）" in zh
    assert "主槽是 11-04 UTC 14:00 接管那一刻的槽价值，不一定等于投入的本金" in zh and zh.count("不一定等于") == 1
    assert "10-23 管仓开始时的价值" not in zh and "when management started" not in en
    assert "principal put in when it started on 10-15" in en and en.count("need not equal") == 1
    assert "比如基准是 $1000，槽价值跌到 $800 就会停住" in zh and "放行" in zh
    assert "at the 11-04 14:00 UTC takeover" in en and "baseline of $1000" in en


def dicts_en():
    return run_node(r"""
const [shim, base] = process.argv.slice(1);
await import(shim);
const { GLOSSARY_EN } = await import(base + "/js/glossary.js");
console.log(JSON.stringify(GLOSSARY_EN));
""")


def test_slot_rules_are_not_called_global(g):
    # management.slots: main enabled: true since 11-04 14:00Z (strategy.yaml:35-36), stock enabled: false
    # (strategy.yaml:38); satellite on the defaults since 10-23 (:24); shared portfolio guards (killswitch.py:404-434)
    assert "互不影响" not in g["slot"]["body"] and "组合风控" in g["slot"]["body"]
    assert "8%" in g["slot"]["body"] and "12%" in g["slot"]["body"]
    data = json.loads((ROOT / "fixtures/dashboard_data/tournament.json").read_text())
    # UI-T8: texts are {zh, en}; the English must say the same (UI-T12 R2: Satellite 10-23, Main 11-04, not Stock).
    findings = " ".join(item["zh"] for item in data["findings"])
    assert "卫星槽 10-23 起启用，主槽 11-04 UTC 14:00 起启用，股票槽没有启用" in findings
    # UI-T12 R3: release only goes with the slot loss line; the dollar stop-loss only exits the pool and cools it down
    # (killswitch.py:291-300 cooldown=True, hold=False).
    for sentence in re.split(r"(?<=。)", findings):
        if "放行" in sentence:
            assert "槽级总账线" in sentence and "美元止损" not in sentence.replace("槽级总账线和美元止损", ""), sentence
    assert "美元止损只撤出那一个池，这个池 72 小时内不会再被选中，不需要人工确认" in findings
    assert not re.search(r"(已经|已)在所有槽启用", findings)
    setup = data["setup"]["zh"]
    assert "后来真正启用它的是卫星槽（10-23 起）和主槽（11-04 UTC 14:00 起），股票槽没有启用" in setup
    for zh_text in (findings, setup):
        assert "只对卫星槽启用" not in zh_text and "只有卫星槽" not in zh_text and "还没启用" not in zh_text
    english = " ".join(item["en"] for item in data["findings"])
    assert "on for the Satellite slot since 10-23 and for the Main slot since 11-04 14:00 UTC, not on for the Stock slot" in english
    assert "all slots" not in english.lower() and "only for the Satellite slot" not in english
    for sentence in re.split(r"(?<=[.;])\s+", english):
        if "releases" in sentence:
            assert "slot loss line" in sentence and "dollar stop-loss" not in sentence, sentence
    assert "The dollar stop-loss exits only that one pool, which is then not picked again for 72 hours" in english
    assert "later the Satellite slot (since 10-23) and the Main slot (since 11-04 14:00 UTC) actually turned it on" in data["setup"]["en"]
    assert "today only the Satellite slot" not in data["setup"]["en"]


def test_week_loss_pauses_reminting_and_keeps_the_position(g):
    # NO_REMINT until next Monday UTC 0 (killswitch.py:420-427), on k1000 primary dollar equity (engine.py:267, :539)
    body, applies = g["week_loss"]["body"], g["week_loss"]["applies"]
    assert "暂停开仓和重铺" in body and "现有仓位保留" in body and "下周一 UTC 0 点" in body and "自动解除它自己的限制" in body
    assert "其他还在生效的风控照样有效" in body
    for key in ("week_loss", "halt_all"):
        a = g[key]["applies"]
        assert "标准规模（k1000）在用方案" in a and "美元权益" in a and "切换规模或策略臂不影响风控" in a, key
    assert "不是「相对拿着不动」" in applies


def test_cooldown_only_after_a_risk_exit(g):
    # 72 h starts on EXIT_SLOT (killswitch.py:223-225); rotation uses noback_h 48 x2 (strategy.yaml:36-38, engine.py:101-106)
    body = g["cooldown"]["body"]
    assert "因为风控" in body and "72 小时" in body and "48 小时" in body and "多一倍" in body


def rotate(dwell_ok, decaying, gain, cost, recently_left=False, cost_mult=2.0, decay_cost_mult=1.0, noback_mult=2.0):
    # lpbot/src/lpbot/paper/engine.py:83-108 rotation_decision (one candidate)
    if not dwell_ok and not decaying:
        return False
    need = (decay_cost_mult if decaying else cost_mult) * cost * (noback_mult if recently_left else 1.0)
    return gain >= need


def test_satellite_rotation_mentions_dwell_cost_and_the_decay_exception(g):
    body = g["satellite"]["body"]
    assert "通常要在当前池待满 6 小时" in body and "两倍换池成本" in body and "48 小时" in body
    # Review case: not dwelled, decaying, gain 1.5 vs cost 1 -> switches (decay threshold is one switching cost).
    assert rotate(dwell_ok=False, decaying=True, gain=1.5, cost=1) is True
    assert rotate(dwell_ok=False, decaying=False, gain=1.5, cost=1) is False
    assert "衰退" in body and "可以提前换" in body and "一倍换池成本" in body
    assert "减去区间损耗" in g["satellite"]["applies"] and "区间损益" not in g["satellite"]["applies"]


def test_fee_apr_is_not_claimed_comparable(g):
    # advertised APR = fee x vol24 / TVL x 365 (rotation/universe.py:93): different window and denominator
    body = g["fee_apr"]["body"]
    assert "不能直接拿来比" in body and "同一个算法" not in body and "24 小时" in body


def test_control_group_is_the_old_rule(g):
    assert "旧规则" in g["control"]["body"] and "现在正在用" not in g["control"]["body"]
    data = json.loads((ROOT / "fixtures/dashboard_data/tournament.json").read_text())
    zh = lambda value: value["zh"] if isinstance(value, dict) else value  # noqa: E731  (UI-T8: texts may be {zh, en})
    assert {zh(s["control"]["label"]) for s in data["slots"]} == {"旧规则（每天 UTC 0 点检查一次）"}
    assert "对照组是做实验时的旧规则" in zh(data["setup"])
    # UI-T8: the row title lives in the dictionary; the page refers to it by key.
    assert 'armRow(t("research.control")' in (STATIC / "js/pages/research.js").read_text()
    assert '"research.control": "对照组（旧规则）"' in (STATIC / "js/i18n/zh.js").read_text()


def test_figures_explain_segments_projection_states_and_residuals(g):
    # hodl summed per active-pool tenure (engine.slot_window, ops/lifetime.py:7-9); range P&L is a residual
    assert "每一段" in g["net"]["body"] and "每一段" in g["hodl"]["body"]
    # ledger.py:325 / deploy():494 keep the deposit basket on re-lay; live recon basket is set at the first open only.
    for key in ("net", "hodl"):
        assert "或重铺" not in g[key]["body"] and "重铺不会重新" in g[key]["body"] and "真钱" in g[key]["body"], key
    assert "零头误差" in g["range_pnl"]["body"]
    body = g["projection"]["body"]
    assert "最近 7 天" in body and "按全部 N 天平均估算" in body and "36 小时" in body


def test_freeze_and_backup_wording(g):
    assert "撤出仍会执行" in g["freeze"]["body"]
    assert "暂停参选" in g["backup"]["body"] and "拿掉" not in g["backup"]["body"]


APP = r"""
const [shim, base, appFile, payloadFile] = process.argv.slice(1);
const { setReducedMotion, Element } = await import(shim);
setReducedMotion(true);
const payloads = JSON.parse((await import("node:fs")).readFileSync(payloadFile, "utf8"));
let current = payloads.before;
const ids = Object.fromEntries(["freshness", "theme", "refresh", "nav", "view"].map((id) => [id, new Element(id === "view" ? "main" : "div")]));
Object.assign(globalThis.document, { getElementById: (id) => ids[id], documentElement: new Element("html"), title: "" });
Object.assign(globalThis.window, { addEventListener() {}, scrollTo() {}, scrollY: 0 });
globalThis.location = { hash: "#/positions" };
globalThis.setInterval = () => 0;
globalThis.fetch = async (url) => ({ ok: true, json: async () => JSON.parse(JSON.stringify(current[url.replace("/api/", "")])) });
const tick = () => new Promise((r) => setTimeout(r, 30));
await import(appFile);
await tick();
const triggers = () => ids.view.querySelectorAll(".pop-trigger").filter((b) => b.dataset.pop === "相对拿着不动");
const ctxOf = (node) => { for (let up = node; up; up = up.parentNode) if (up.dataset && up.dataset.ctx) return up.dataset.ctx; return null; };
const count = triggers().length;
const sat = triggers().find((b) => ctxOf(b) === "slot:satellite");
sat.dispatch("click");
current = payloads.after;
ids.refresh.dispatch("click");
await tick();
sat.parentNode.children[1].dispatch("keydown", { key: "Escape" });
await tick();
const now = triggers();
console.log(JSON.stringify({ count, after: now.length, focusCtx: ctxOf(document.activeElement), isTrigger: now.includes(document.activeElement),
  replaced: document.activeElement !== sat }));
"""


@pytest.mark.parametrize("main_disappears", [False, True])
def test_repeated_titles_restore_focus_to_the_same_slot(store, tmp_path, main_disappears):
    routes = ("overview", "slots", "pools", "alerts", "decisions", "tournament", "controls")
    before = {route: getattr(store, route)() for route in routes}
    after = json.loads(json.dumps(before))
    after["slots"]["data"]["items"][1]["data"]["scales"]["k1000"]["wtd_net_usd"] += 7
    if main_disappears:
        # Review R4: main becomes unavailable, so the satellite's trigger moves from 2nd to 1st place.
        after["slots"]["data"]["items"][0] = {"slot": "main", "available": False, "data": None, "error": "数据不可用：测试", "warnings": []}
    payloads = tmp_path / "payloads.json"
    payloads.write_text(json.dumps({"before": before, "after": after}))
    app = tmp_path / "app.mjs"
    app.write_text((STATIC / "app.js").read_text().replace('"/static/', f'"{STATIC.as_uri()}/'))
    out = run_node(APP, app.as_uri(), payloads)
    assert out["count"] == 3 and out["after"] == (2 if main_disappears else 3), out
    assert out["replaced"] is True and out["isTrigger"] is True and out["focusCtx"] == "slot:satellite", out
