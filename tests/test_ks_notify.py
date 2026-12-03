"""KS R1 notifier candidate: apply the out-of-tree patch, then test its real queue path.

The production notifier lives outside this worktree and is deliberately read-only
for KS.  This test copies it into pytest's temporary directory, applies the
reviewable patch, and replaces all file paths plus send() before invoking main().
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "lpbot" / "notify" / "notifier.py"
PATCH = ROOT / "patches" / "ks-notifier.patch"


def patched_notifier(tmp_path):
    if not SOURCE.exists():
        import pytest
        pytest.skip("the read-only notifier source is not present beside this worktree")
    candidate = tmp_path / "notifier.py"
    shutil.copy2(SOURCE, candidate)
    if "SOFT_POOL_DROP_TITLES" not in SOURCE.read_text():   # deployed 11-02: notify/ already carries the patch
        result = subprocess.run(["patch", "-p1", "-i", str(PATCH)], cwd=tmp_path, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    spec = importlib.util.spec_from_file_location("ks_candidate_notifier", candidate)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def original_notifier():
    legacy = SOURCE.with_name("notifier.py.bak-pre-ks")   # pre-patch copy kept at deploy
    path = legacy if legacy.exists() else SOURCE
    spec = importlib.util.spec_from_file_location(
        "ks_original_notifier", path, loader=importlib.machinery.SourceFileLoader("ks_original_notifier", str(path)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def configure(module, tmp_path, clock, sent):
    alerts = tmp_path / "alerts.log"
    alerts.write_text("")
    module.SOURCES = {"paper": alerts, "live": tmp_path / "absent-live.log"}
    module.STATE, module.EVENTS = tmp_path / "state.json", tmp_path / "events.jsonl"
    module.STATUS, module.LIVE_STATUS = tmp_path / "status.json", tmp_path / "live.json"
    module.active_pools = lambda: {}
    module.health = lambda state: []
    module.now = lambda: clock[0]
    module.send = lambda subject, body: sent.append((subject, body)) or True
    return alerts


def test_r1_soft_alert_and_clear_are_each_mailed_once_by_real_immediate_path_without_raw_fields(tmp_path):
    module = patched_notifier(tmp_path)
    clock, sent = [1_800_000_000], []
    alerts = configure(module, tmp_path, clock, sent)
    assert module.main() == 0  # establishes the normal first-run tail offset

    start = {"kind": "kill_event", "level": "none", "trigger": "liquidity_drop", "ts": clock[0],
             "iso": "2026-10-30T12:00:00Z", "pool": "robinhood:0xsecret", "detail": "ALERT: pool_drop_soft liquidity_drop; https://secret.invalid/a"}
    clear = {"kind": "kill_event", "level": "none", "trigger": "liquidity_drop", "ts": clock[0] + 1,
             "iso": "2026-10-30T12:01:00Z", "pool": "robinhood:0xsecret", "detail": "CLEARED: ALERT: pool_drop_soft liquidity_drop"}
    with alerts.open("a") as fh:
        fh.write(json.dumps(start) + "\n")
    clock[0] += 1
    assert module.main() == 0
    assert len(sent) == 1 and "【紧急】" not in sent[0][0]
    with alerts.open("a") as fh:
        fh.write(json.dumps(start) + "\n")
    assert module.main() == 0
    assert len(sent) == 1
    with alerts.open("a") as fh:
        fh.write(json.dumps(clear) + "\n")
    clock[0] += 1
    assert module.main() == 0
    assert len(sent) == 2
    with alerts.open("a") as fh:
        fh.write(json.dumps(clear) + "\n")
    assert module.main() == 0
    assert len(sent) == 2
    body = "\n".join(message[1] for message in sent)
    assert "股票池流动性提醒：暂停换进" in sent[0][1]
    assert "股票池流动性提醒：此项已解除" in sent[1][1]
    assert "本提醒本身不触发撤出或限制重铺" in sent[0][1]
    assert "此项提醒已解除，其他换进限制仍以风控状态为准" in sent[1][1]
    assert "0xsecret" not in body and "pool_drop_soft" not in body and "secret.invalid" not in body
    events = [json.loads(line) for line in module.EVENTS.read_text().splitlines()]
    assert [event["severity"] for event in events] == ["notice_now"] * 4
    assert all("0xsecret" not in event["detail"] for event in events)


def test_only_exact_r1_markers_are_reclassified(tmp_path):
    module = patched_notifier(tmp_path)
    base = {"kind": "kill_event", "level": "none", "trigger": "liquidity_drop", "iso": "2026-10-30T12:00:00Z"}
    assert module.classify("paper", {**base, "detail": "CLEARED: liquidity_drop"}, {}) is None
    assert module.classify("paper", {**base, "detail": "ALERT: liquidity_drop"}, {}) is None
    assert module.classify("paper", {**base, "trigger": "drop_24h", "detail": "ALERT: pool_drop_soft drop_24h"}, {}) is None
    got = module.classify("paper", {**base, "trigger": "tvl_drop_24h", "pool": "robinhood:0xtest",
                                     "detail": "ALERT: pool_drop_soft tvl_drop_24h; 44%"}, {})
    assert got and got[0] == "notice_now" and got[2] == "股票池TVL提醒：暂停换进"


def test_same_run_start_and_clear_still_produce_two_separate_notice_messages(tmp_path):
    module = patched_notifier(tmp_path)
    clock, sent = [1_800_000_000], []
    alerts = configure(module, tmp_path, clock, sent)
    module.main()
    start = {"kind": "kill_event", "level": "none", "trigger": "tvl_drop_24h", "ts": clock[0],
             "iso": "2026-10-30T12:00:00Z", "pool": "robinhood:0xtest", "detail": "ALERT: pool_drop_soft tvl_drop_24h; 41%"}
    clear = {**start, "ts": clock[0] + 1, "detail": "CLEARED: ALERT: pool_drop_soft tvl_drop_24h"}
    with alerts.open("a") as fh:
        fh.write(json.dumps(start) + "\n" + json.dumps(clear) + "\n")
    clock[0] += 1
    module.main()
    assert len(sent) == 2
    assert "暂停换进" in sent[0][1] and "此项提醒已解除" in sent[1][1]


def test_existing_exit_no_remint_and_freeze_classification_is_byte_for_byte_unchanged(tmp_path):
    candidate, original = patched_notifier(tmp_path), original_notifier()
    active = {"bsc:0xpool": "main"}
    for level in ("exit_slot", "no_remint", "freeze"):
        row = {"kind": "kill_event", "level": level, "trigger": "drop_24h", "pool": "bsc:0xpool",
               "iso": "2026-10-30T12:00:00Z", "detail": "ordinary structured detail", "value": .1, "threshold": .08}
        assert candidate.classify("paper", row, active) == original.classify("paper", row, active)


@pytest.mark.parametrize("remaining", ["tvl", "price_exit", "no_remint", "calendar_exit", "old_cooldown"])
def test_one_soft_clear_never_announces_entry_or_remint_permission_under_other_limits(tmp_path, remaining):
    """Review P2: real KS stays blocked while the real mail path reports one clear."""
    from copy import deepcopy
    from datetime import datetime, timezone

    from lpbot import config
    from lpbot.risk import KillSwitch, Observations, SlotObs

    module = patched_notifier(tmp_path)
    at = 1_793_217_600  # E33 event day, 20:00Z; synthetic observations only
    pool = "robinhood:0x" + "11" * 20
    risk = deepcopy(config.load("risk"))
    risk["kill"]["pool_drop_soft"]["since"] = datetime.fromtimestamp(at - 3600, timezone.utc).isoformat()
    if remaining == "calendar_exit":
        risk["kill"]["event_calendar"].update(
            since=risk["kill"]["pool_drop_soft"]["since"],
            events=[{"pool": pool, "ts_utc": at + 900, "kind": "earnings", "source": "synthetic"}])
    ks = KillSwitch(risk)
    if remaining == "old_cooldown":
        ks.trigger_exit(pool, at - 1, "drop_24h", .1, .08)

    def observations(now, restored=False):
        prices = [(at - 86400, 100.), (now, 90.)] if remaining == "price_exit" else []
        tvl = [(at - 86400, 100.), (now, 50.)] if remaining == "tvl" else []
        liquidity = [(at - 86400, 100.), (at - 900, 40.), (at, 40.)]
        if restored:
            liquidity.append((now, 100.))
        return Observations({pool: SlotObs(pool, "stock", "robinhood", prices=prices, tvl=tvl,
            active_liq=liquidity, exit_cost_bps=200. if remaining == "no_remint" else None)})

    starts = [e for e in ks.evaluate(at, observations(at)) if e.detail.startswith("ALERT: pool_drop_soft ")]
    assert len(starts) == (2 if remaining == "tvl" else 1)
    if remaining != "tvl":
        assert not ks.can_remint(pool, at)  # an unconditional start-mail guarantee is false here
    clears = [e for e in ks.evaluate(at + 1, observations(at + 1, restored=True))
              if e.detail.startswith("CLEARED: ALERT: pool_drop_soft ")]
    assert len(clears) == 1 and clears[0].trigger == "liquidity_drop"
    assert not ks.can_enter(pool, at + 1)

    clock, sent = [at], []
    alerts = configure(module, tmp_path, clock, sent)
    module.main()
    for events in (starts, clears, clears):  # duplicate clear must not add a mail
        with alerts.open("a") as fh:
            for e in events:
                fh.write(json.dumps({"kind": "kill_event", "pool": e.slot, "trigger": e.trigger,
                    "level": e.level.value, "ts": e.ts, "detail": e.detail}) + "\n")
        clock[0] += 1
        assert module.main() == 0
    assert len(sent) == len(starts) + 1
    for subject, body in sent[:-1]:
        assert "本提醒本身不触发撤出或限制重铺" in body
        assert "其他风控仍照常生效" in body
        assert "已有仓位不撤出，仍可重铺" not in body
    subject, body = sent[-1]
    assert "此项提醒已解除，其他换进限制仍以风控状态为准" in body
    assert "恢复换进" not in subject + body
    assert "可再次作为换进目标" not in body


def test_stale_replay_events_suppress_non_urgent_mail_but_keep_state_and_urgent_with_engine_time(tmp_path):
    module = patched_notifier(tmp_path)
    clock, sent = [1_800_000_000], []
    alerts = configure(module, tmp_path, clock, sent)
    module.active_pools = lambda: {"bsc:0xmain": "main"}
    assert module.main() == 0

    old_engine_ts = clock[0] - 86400 * 5  # 5 days ago (catchup replay)
    stale_start = {"kind": "kill_event", "level": "none", "trigger": "liquidity_drop", "ts": clock[0],
                   "engine_ts": old_engine_ts, "iso": "2026-12-02T15:18:25Z", "pool": "robinhood:0xtest",
                   "detail": "ALERT: pool_drop_soft liquidity_drop; 55%"}
    stale_clear = {**stale_start, "engine_ts": old_engine_ts + 3600,
                   "detail": "CLEARED: ALERT: pool_drop_soft liquidity_drop"}
    stale_notice = {"kind": "kill_event", "level": "no_remint", "trigger": "anchor_deviation", "ts": clock[0],
                    "engine_ts": old_engine_ts + 7200, "iso": "2026-12-02T15:18:25Z", "pool": "bsc:0xmain",
                    "value": 0.03, "threshold": 0.02, "detail": "anchor"}
    stale_urgent = {"kind": "kill_event", "level": "none", "trigger": "portfolio_drawdown_alert", "ts": clock[0],
                    "engine_ts": old_engine_ts + 10800, "iso": "2026-12-02T15:18:25Z", "pool": None,
                    "value": 0.125, "threshold": 0.12, "detail": "drawdown"}
    with alerts.open("a") as fh:
        for row in (stale_start, stale_clear, stale_notice, stale_urgent):
            fh.write(json.dumps(row) + "\n")
    clock[0] += 1
    assert module.main() == 0

    # Only the durable urgent alert is mailed, annotated with its true engine_ts; all 3 stale notices are suppressed.
    assert len(sent) == 1
    assert "组合回撤提醒" in sent[0][0]
    assert "历史重放追认" in sent[0][1]
    state = json.loads(module.STATE.read_text())
    assert state.get("pending_notice", []) == []
    assert state.get("pending_notice_now", []) == []
    # Soft episode state still tracked accurately so a future live start fires normally.
    assert list(state["soft_pool_drop_episodes"].values()) == ["cleared"]
    events = [json.loads(line) for line in module.EVENTS.read_text().splitlines()]
    assert [e.get("muted", False) for e in events] == [True, True, True, False]
