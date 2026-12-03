"""P1-R1: drawdown boundaries, logical holds, sticky alerts and journal replay."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest
import yaml
from eth_abi import encode

from lpbot.chain import abi
from lpbot.ops.owner import apply_owner
from lpbot.paper import PaperEngine
from lpbot.risk import KillSwitch, Observations, PortfolioObs
from lpbot.types import KillLevel
from lpbot.v3math import get_sqrt_ratio_at_tick
from test_c100_mint_exit_cap import POOL, T0, iso
from test_p1_management import managed_engine, move, primary
from test_p1_owner_ops import new_runner, queue, runner_case
from test_wp5_risk import cfg_with


def layered(**overrides):
    return cfg_with(risk_layers_since=iso(T0), live_slot="main", live_slot_drawdown_exit=.12, **overrides)


def portfolio(ks, t, points):
    return ks.evaluate(t, Observations(portfolio=PortfolioObs(equity=points)))


@pytest.mark.parametrize("value,exit", [(880.1, False), (880, True), (879.9, True)])
def test_live_threshold_is_inclusive_and_has_no_new_cooldown(value, exit):
    ks = KillSwitch(layered())
    assert ks.observe_live_slot("main", T0, 1000) is None
    event = ks.observe_live_slot("main", T0 + 1, value)
    assert (event is not None) is exit
    assert ks.is_held("main") is exit
    assert ks.cooldown_until("main") == 0
    if exit:
        assert event.trigger == "live_slot_drawdown_exit" and event.level == KillLevel.EXIT_SLOT
        assert len(ks.log) == 1
        assert ks.observe_live_slot("main", T0 + 2, 800) is None
        ks.resume_slot("main", "owner")
        assert ks._live_peak == 800
        assert ks.observe_live_slot("main", T0 + 3, 799) is None


@pytest.mark.parametrize("since,halt", [(None, True), (T0 + 1, True), (T0, False), (T0 - 1, False)])
def test_activation_boundary_preserves_old_halt(since, halt):
    cfg = layered()
    cfg["kill"]["risk_layers_since"] = None if since is None else iso(since)
    ks = KillSwitch(cfg)
    events = portfolio(ks, T0, [(T0 - 1, 1000), (T0, 880)])
    assert ks.halted is halt
    assert events[0].trigger == ("portfolio_drawdown_halt" if halt else "portfolio_drawdown_alert")
    assert (ks.observe_live_slot("main", T0, 1000) is None)
    assert (ks._live_peak is None) is halt


def test_portfolio_alert_survives_recovery_and_ack_rebases_despite_old_history():
    ks = KillSwitch(layered())
    points = [(T0, 2500), (T0 + 1, 2200)]
    assert portfolio(ks, T0, points) == []
    events = portfolio(ks, T0 + 1, points)
    assert events[0].trigger == "portfolio_drawdown_alert"
    assert events[0].level == KillLevel.NONE and events[0].detail.startswith("ALERT:")
    assert ks.can_open("main") and not ks.halted
    marker = ks.drawdown_alert
    assert portfolio(ks, T0 + 2, points + [(T0 + 2, 2600)]) == []
    assert ks.drawdown_alert == marker
    # Rebase below the old peak, with full historical points supplied again on every evaluation.
    portfolio(ks, T0 + 3, points + [(T0 + 3, 2100)])
    ks.reset_halt("owner")
    assert ks._peak == 2100 and ks.drawdown_alert is None
    assert ks.log[-1].detail.startswith("CLEARED:")
    events = portfolio(ks, T0 + 4, points + [(T0 + 4, 2099)])
    assert ks.drawdown_alert is None and not ks.halted and ks._peak == 2100
    assert events == []
    # Crossing again at the very next evaluation must emit a new alert, not retain the old active key.
    events = portfolio(ks, T0 + 5, points + [(T0 + 5, 1800)])
    assert any(e.trigger == "portfolio_drawdown_alert" and e.detail.startswith("ALERT:") for e in events)


def make_engine(tmp_path, since=T0, *, backups=1, satellite=False, start=True):
    seed = managed_engine(tmp_path, backups=backups, rules={"since": None})
    cfg = deepcopy(seed.risk_cfg)
    cfg["kill"].update(risk_layers_since=None if since is None else iso(since), live_slot="main",
                        live_slot_drawdown_exit=.12)
    # Isolate the new equity gate from per-token price exits while retaining the satellite weekly rule.
    cfg["kill"]["stock"].update(drop_24h=.99, drop_from_7d_high=.99)
    (seed.cfg_dir / "risk.yaml").write_text(yaml.safe_dump(cfg))
    targets = deepcopy(seed.targets_cfg)
    targets["slots"]["main"]["class"] = "stock"
    if satellite:
        targets["slots"]["main"]["cap_share"] = .5
        targets["slots"]["satellite"] = {**targets["slots"]["main"], "active": targets["slots"]["main"]["backups"][0],
                                          "backups": [], "class": "meme"}
        targets["slots"]["main"]["backups"] = []
    (seed.cfg_dir / "targets.yaml").write_text(yaml.safe_dump(targets))
    eng = PaperEngine(seed.cfg_dir, seed.source, scales={"k1000": 1000, "dust": 50}, arms=["primary"],
                      sigma_fallback={p: .01 for p in seed.slot_pools}, apply_static_caps=False, check_every=300)
    if start:
        eng.run_until(T0 + 900)
    return eng


def test_actual_main_price_loss_exits_active_pool_and_cannot_switch_or_reenter(tmp_path):
    eng = make_engine(tmp_path)
    backup = eng.members["main"][1]
    assert primary(eng, backup).state == "open"
    move(eng, -1600, T0 + 901)
    eng.run_until(T0 + 1800)
    events = [e for e in eng.kill_log if e.trigger == "live_slot_drawdown_exit"]
    assert len(events) == 1 and events[0].slot == "main"
    assert eng.ks.is_held("main") and not eng.ks.halted
    assert primary(eng).state != "open" and primary(eng, arm="primary", scale="dust").state != "open"
    assert primary(eng, backup).state == "open"  # shadow pool is not withdrawn by the main hard gate
    eng.switch_slot("main", backup, T0 + 1800, "owner")
    eng.run_until(T0 + 3600)
    assert eng.active_pool("main") == POOL and primary(eng).state != "open"
    assert eng.slot_level("main", POOL, eng.now) == KillLevel.EXIT_SLOT
    eng.resume_slot("main")
    assert eng.ks._live_peak == pytest.approx(eng._slot_equity("main", "k1000", "primary", eng.now))


def test_satellite_loss_only_alerts_keeps_main_and_stock_rules(tmp_path):
    eng = make_engine(tmp_path, satellite=True)
    sat = eng.active_pool("satellite")
    move(eng, -4000, T0 + 901, pool=sat)
    eng.run_until(T0 + 1800)
    assert eng.ks.drawdown_alert is not None and not eng.ks.halted
    assert not eng.ks.is_held("main") and primary(eng).state == "open"
    assert not [e for e in eng.kill_exits if e["key"][0] == "main"]
    assert any(e.trigger == "portfolio_week_loss_satellite_stop" for e in eng.kill_log)
    assert not [e for e in eng.kill_log if e.trigger == "live_slot_drawdown_exit"]
    # A later normal main-slot re-entry is still allowed; these flags constrain manual approvals only.
    eng._exit_pool(POOL, eng.now, "test_exit")
    eng._check_pool("main", POOL, eng.now + 1)
    assert primary(eng).state == "open"
    assert eng.ks.drawdown_alert is not None


@pytest.mark.parametrize("operation", ["pending", "reenter", "remint", "switch"])
def test_advisory_alert_keeps_main_actions_and_live_target_identical(tmp_path, operation):
    from lpbot.ops.runner import PaperRunner

    plain = make_engine(tmp_path, start=operation != "pending")
    if operation in ("reenter", "switch"):
        plain._exit_pool(POOL, plain.now, "test_exit")
    elif operation == "remint":
        move(plain, 300, plain.now)
    alerted = deepcopy(plain)
    portfolio(alerted.ks, alerted.now, [(T0 - 1, 1000), (alerted.now, 800)])
    assert alerted.ks.drawdown_alert is not None and not alerted.ks.is_held("main")
    assert alerted.ks.level(POOL) == KillLevel.NONE

    targets, entries, decisions = [], [], []
    run = PaperRunner(tmp_path / "report-only", cfg_dir=plain.cfg_dir, clock=lambda: plain.now + 1)
    for eng in (plain, alerted):
        eng.now += 1
        if operation == "switch":
            backup = eng.members["main"][1]
            eng.switch_slot("main", backup, eng.now, "test_switch")
            assert eng.active_pool("main") == backup
        else:
            eng._check_pool("main", POOL, eng.now)
            assert primary(eng).state == "open"
            if operation == "remint":
                assert primary(eng).n_remint > 0
        run.engine = eng
        targets.append(run.live_target())
        entries.append(deepcopy(eng.ledger.entries))
        decisions.append(deepcopy(eng.decisions))
    assert entries[0] == entries[1] and decisions[0] == decisions[1]
    assert targets[0] == targets[1] and not targets[1]["flat"]
    assert alerted.ks.drawdown_alert is not None
    controls = run._owner_status()["portfolio_drawdown_alert"]
    assert controls["no_live_increase"] is True and controls["no_new_live_slot"] is True


def test_switch_offset_is_included_in_live_gate(tmp_path):
    eng = make_engine(tmp_path)
    peak = eng.ks._live_peak
    eng._slot_off["main"] -= peak * .12
    eng.run_until(T0 + 1800)
    assert eng.ks.is_held("main")
    assert any(e.trigger == "live_slot_drawdown_exit" for e in eng.kill_log)


@pytest.mark.parametrize("since", [None, T0 + 3601])
def test_disabled_and_future_history_are_identical(tmp_path, since):
    baseline = make_engine(tmp_path / "old", since=None)
    candidate = make_engine(tmp_path / "new", since=since)
    for eng in (baseline, candidate):
        move(eng, -1600, T0 + 901)
        eng.run_until(T0 + 3600)
    assert baseline.fingerprint() == candidate.fingerprint()


def test_hold_alert_owner_actions_and_restart_replay_are_identical(tmp_path):
    run = runner_case(tmp_path, management=False)
    risk = yaml.safe_load((run.cfg_dir / "risk.yaml").read_text())
    risk["kill"].update(risk_layers_since=iso(T0), live_slot="main", live_slot_drawdown_exit=.12)
    (run.cfg_dir / "risk.yaml").write_text(yaml.safe_dump(risk))
    run.engine_kwargs["scales"] = {"k1000": 1000, "dust": 50}
    run.step()
    run.clock.t = T0 + 300
    run.step()
    ctx = run.engine.ctx[POOL]
    tick = -1600
    state = replace(ctx.rp.state, block=2, ts=T0 + 301, tick=tick, sqrt_price_x96=get_sqrt_ratio_at_tick(tick))
    run.store.insert_state("bsc", ctx.meta.address, state)
    raw = {"address": ctx.meta.address, "blockNumber": "0x2", "logIndex": "0x0", "blockHash": "0x" + "12" * 32,
           "transactionHash": "0x" + "34" * 32, "topics": [abi.T_SWAP_UNI, "0x" + "00" * 32, "0x" + "00" * 32],
           "data": "0x" + encode(["int256", "int256", "uint160", "uint128", "int24"],
                                  [1, -1, state.sqrt_price_x96, state.liquidity, tick]).hex()}
    run.store.insert_logs("bsc", ctx.meta.address, [raw])
    run.clock.t = T0 + 600
    run.step()
    assert run.engine.ks.is_held("main") and run.engine.ks.drawdown_alert is not None
    assert run.live_target()["flat"] and not run.live_target()["halted"]
    status = run.write_status()["owner_controls"]
    assert "resume-slot main" in status["held_slots"]["main"]["release"]
    assert "reset-halt" in status["portfolio_drawdown_alert"]["acknowledge"]
    alerts = [json.loads(r) for r in (run.dir / "alerts.log").read_text().splitlines()]
    assert {"live_slot_drawdown_exit", "portfolio_drawdown_alert"} <= {r.get("trigger") for r in alerts}
    fingerprint = deepcopy(run.engine.fingerprint())
    assert run.build_engine().fingerprint() == fingerprint
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.engine_kwargs = deepcopy(run.engine_kwargs)
    restarted.step()
    assert restarted.engine.fingerprint() == fingerprint
    queue(restarted, "reset_halt", None, request_id="ack")
    queue(restarted, "resume_slot", "main", request_id="resume")
    restarted.step()
    assert not restarted.engine.ks.is_held("main") and restarted.engine.ks.drawdown_alert is None
    fp = deepcopy(restarted.engine.fingerprint())
    assert restarted.build_engine().fingerprint() == fp
    # Redundant acknowledgement must not silently rebase a healthy peak.
    peak = restarted.engine.ks._peak
    apply_owner(restarted.engine, {"id": "redundant", "action": "reset_halt", "target": None,
                                  "by": "owner", "note": "duplicate", "wall": 1})
    assert restarted.engine.ks._peak == peak
    restarted.close()


@pytest.mark.parametrize("threshold", [0, 1, -1, True, float("nan"), "0.12"])
def test_invalid_live_threshold_is_rejected(threshold):
    cfg = layered()
    cfg["kill"]["live_slot_drawdown_exit"] = threshold
    with pytest.raises(ValueError, match="fraction"):
        KillSwitch(cfg)


@pytest.mark.parametrize("since", [None, T0 + 100, T0])
def test_owner_reset_never_restores_old_peak_and_fresh_halt_always_emits(since, tmp_path):
    cfg = layered()
    cfg["kill"]["risk_layers_since"] = None if since is None else iso(since)
    ks = KillSwitch(cfg)
    points = [(T0 - 1, 1000), (T0, 800)]
    first = portfolio(ks, T0, points)
    layered_now = since == T0
    assert ks.halted is not layered_now
    ks.reset_halt("owner")
    assert ks.level("main") == KillLevel.NONE
    # Lower equity after acknowledgement, still far above the NEW 12% threshold.
    assert not [e for e in portfolio(ks, T0 + 1, points + [(T0 + 1, 799)]) if e.level == KillLevel.HALT_ALL]
    assert not ks.halted and ks._peak == 800
    # Then a real new >= 12% drawdown must trigger normally.
    again = portfolio(ks, T0 + 2, points + [(T0 + 2, 704)])
    assert any(e.level == (KillLevel.NONE if layered_now else KillLevel.HALT_ALL) and
               e.detail.startswith("ALERT:" if layered_now else "drawdown") for e in again)
    if not layered_now:
        ks.reset_halt("owner")
        # No intervening clear evaluation: the old active key MUST NOT suppress a new halt/alert row.
        immediate = portfolio(ks, T0 + 3, points + [(T0 + 2, 704), (T0 + 3, 619.52)])
        assert [e.trigger for e in immediate if e.level == KillLevel.HALT_ALL] == ["portfolio_drawdown_halt"]
        assert len([e for e in ks.log if e.level == KillLevel.HALT_ALL]) == 3
        # Exercise the real alerts.log writer, including its persisted cursor and halt deduplication flag.
        from types import SimpleNamespace
        run = runner_case(tmp_path, management=False)
        run.engine = SimpleNamespace(kill_log=ks.log, slot_active_history=[], ctx={}, ks=ks, now=T0 + 3)
        run.state.update(kill_alerted=0, switch_alerted=0, halt_alerted=True)
        run._engine_alerts()
        run._engine_alerts()  # a second drain must not duplicate any of the three halt episodes
        rows = [json.loads(r) for r in (run.dir / "alerts.log").read_text().splitlines()]
        assert len([r for r in rows if r["kind"] == "kill_event" and r["level"] == "halt_all"]) == 3
