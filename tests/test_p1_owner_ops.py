"""P1-T4: real paper replay and filesystem queue, with all network surfaces disabled."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json

import pytest
import yaml

from lpbot.ops import cli
from lpbot.ops.owner import request_action, write_json
from lpbot.ops.runner import PaperRunner, _snap_to_json
from test_c100_mint_exit_cap import POOL, T0
from test_p1_management import managed_engine


class Clock:
    def __init__(self, ts=T0 + 1):
        self.t = ts

    def __call__(self):
        return self.t


def runner_case(tmp_path, *, line=False, management=True, halt=False):
    seed = managed_engine(tmp_path / "seed", rules={"slot_ledger_line": {"enabled": line, "y": .00001}})
    if not management:
        strategy = seed.strategy_cfg
        strategy["management"]["since"] = None
        (seed.cfg_dir / "strategy.yaml").write_text(yaml.safe_dump(strategy))
    if halt:
        risk = seed.risk_cfg
        risk["kill"]["portfolio_drawdown_halt"] = .00001
        (seed.cfg_dir / "risk.yaml").write_text(yaml.safe_dump(risk))
    state = tmp_path / "state"
    (state / "snapshots").mkdir(parents=True)
    (state / "snapshots" / f"{POOL.replace(':', '_')}.json").write_text(json.dumps(
        _snap_to_json(seed.source.meta(POOL), seed.source.initial_snapshot(POOL))))
    return new_runner(state, seed.cfg_dir, Clock())


def new_runner(state, cfg, clock):
    def offline(*args, **kwargs):
        pytest.fail("owner operations must not make network calls")
    run = PaperRunner(state, cfg_dir=cfg, clock=clock, rpc_factory=offline, status_every_s=10 ** 20,
                      risk_refresh_s=10 ** 20, engine_kwargs={"scales": {"k1000": 1000}, "arms": ["primary"],
                          "check_every": 300, "mark_every": 300, "kill_every": 300,
                          "sigma_fallback": {POOL: .01}, "apply_static_caps": False})
    run._poll = lambda now: []
    run._safe_target = lambda: int(clock())
    run._universe_tick = run._coverage_tick = lambda now: None
    run._inject_feed_obs = lambda: None
    return run


def queue(run, action="resume_slot", target="main", request_id="request-1", note="owner reviewed", wall=None):
    return request_action(run.dir, action, target, note, request_id=request_id,
                          clock=run.clock if wall is None else lambda: wall)


def owner_alerts(run):
    path = run.dir / "alerts.log"
    return [row for row in map(json.loads, path.read_text().splitlines()) if row["kind"] == "owner_action"]


def hold_slot(run):
    run.step()
    run.clock.t = T0 + 300
    run.step()
    assert run.engine.ks.is_held("main") and run.engine._management.lines["main"].held


def test_request_applies_at_engine_time_and_rebuild_restores_disarmed_slot(tmp_path):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    principal = run.engine._management.lines["main"].principal
    queue(run, wall=T0 + 9000)
    run.clock.t = T0 + 600
    result = run.step()
    record = run._journal()[-1]
    assert record["kind"] == "owner" and record["t"] == T0 + 600 and record["requested_wall"] == T0 + 9000
    assert record["by"] == "owner" and record["outcome"] == "applied"
    assert result["owner"][0]["outcome"] == "applied"
    assert not run.engine.ks.is_held("main")
    line = run.engine._management.lines["main"]
    assert not line.held and not line.armed and line.principal == principal
    assert owner_alerts(run)[0]["engine_ts"] == T0 + 600
    assert not list((run.dir / "owner_requests" / "pending").glob("*.json"))
    fingerprint = deepcopy(run.engine.fingerprint())
    assert run.build_engine().fingerprint() == fingerprint
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.step()
    assert restarted.engine.fingerprint() == fingerprint
    assert not restarted.engine.ks.is_held("main") and not restarted.engine._management.lines["main"].armed
    assert len(owner_alerts(restarted)) == 1
    restarted.close()


def test_cli_queues_while_stopped_without_constructing_runner(tmp_path, monkeypatch, capsys):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    run.close()
    def forbidden(*args, **kwargs):
        pytest.fail("CLI owner must only queue, even while the runner is stopped")
    monkeypatch.setattr(cli, "_runner", forbidden)
    assert cli.main(["--state-dir", str(run.dir), "owner", "resume-slot", "main", "--note", "checked", "--request-id", "stopped"]) == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "queued"
    assert not [row for row in run._journal() if row.get("kind") == "owner"]
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted._safe_target = lambda: None  # no fresh feed is needed to operate on the saved engine time
    restarted.step()
    assert not restarted.engine.ks.is_held("main")
    assert restarted._journal()[-1]["id"] == "stopped" and restarted._journal()[-1]["t"] == T0 + 300
    restarted.close()


def test_idempotency_in_queue_after_completion_and_after_restart(tmp_path):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda _: queue(run), range(8)))
    assert all(result["id"] == "request-1" for result in results)
    assert len(list((run.dir / "owner_requests" / "pending").glob("*.json"))) == 1
    run.step()
    fingerprint, journal = deepcopy(run.engine.fingerprint()), run._journal()
    assert queue(run)["outcome"] == "applied"
    assert run.step().get("owner") is None
    assert run.engine.fingerprint() == fingerprint and run._journal() == journal
    with pytest.raises(ValueError, match="different"):
        queue(run, note="different instruction")
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    assert queue(restarted)["outcome"] == "applied"
    restarted.step()
    assert restarted.engine.fingerprint() == fingerprint and restarted._journal() == journal
    assert len(owner_alerts(restarted)) == 1
    restarted.close()


@pytest.mark.parametrize("action,target", [("resume_slot", "unknown"), ("resume_pool", "bsc:0x" + "99" * 20)])
def test_invalid_target_is_rejected_alerted_and_not_applied(tmp_path, action, target):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    before = deepcopy(run.engine._management.lines), run.engine.ks.is_held("main")
    queue(run, action, target)
    result = run.step()["owner"][0]
    assert result["outcome"] == "rejected" and "unknown" in result["reason"]
    assert (run.engine._management.lines, run.engine.ks.is_held("main")) == before
    assert owner_alerts(run)[0]["outcome"] == "rejected"
    assert queue(run, action, target)["outcome"] == "rejected"
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    run.close()


def test_pool_release_preserves_cooldown_and_observation_order(tmp_path):
    run = runner_case(tmp_path)
    run.step()
    run._inject(POOL, paused=True)
    run.clock.t = T0 + 300
    run.step()
    assert run.engine.ks.is_held(POOL)
    cooldown = run.engine.ks.cooldown_until(POOL)
    run._inject(POOL, paused=False)
    run.clock.t = T0 + 600
    run.step()
    queue(run, "resume_pool", POOL)
    run.step()
    assert not run.engine.ks.is_held(POOL) and run.engine.ks.cooldown_until(POOL) == cooldown
    assert not run.engine.ks.can_open(POOL, run.engine.now)
    run._inject(POOL, paused=True)  # same engine time but AFTER the owner operation in the journal
    run.clock.t = T0 + 900
    run.step()
    assert run.engine.ks.is_held(POOL)
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    run.close()


def test_halt_reset_is_persistent_and_does_not_clear_pool_holds(tmp_path):
    run = runner_case(tmp_path, halt=True)
    run.step()
    run._inject(POOL, paused=True)
    run.clock.t = T0 + 300
    run.step()
    assert run.engine.ks.is_held(POOL)
    run._inject(POOL, paused=False)
    run.clock.t = T0 + 600
    run.step()
    assert run.engine.ks.halted
    queue(run, "reset_halt", None)
    run.step()
    assert not run.engine.ks.halted and run.engine.ks.is_held(POOL)
    rebuilt = run.build_engine()
    assert not rebuilt.ks.halted and rebuilt.ks.is_held(POOL)
    assert rebuilt.fingerprint() == run.engine.fingerprint()
    run.close()


@pytest.mark.parametrize("point", ["journal", "apply", "alert"])
def test_crash_recovery_commits_once_without_duplicate_action_or_alert(tmp_path, monkeypatch, point):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    if point == "journal":
        original = run._commit_owner
        def interrupted(record):
            original(record)
            raise OSError("crash after journal commit, before apply")
        monkeypatch.setattr(run, "_commit_owner", interrupted)
    else:
        original = run._complete_owner
        if point == "apply":
            def interrupted(*args):
                raise OSError("crash after apply, before completion")
        else:
            original_alert = run._alert
            def interrupted_alert(kind, **fields):
                result = original_alert(kind, **fields)
                if kind == "owner_action":
                    raise OSError("crash after alert, before receipt")
                return result
            monkeypatch.setattr(run, "_alert", interrupted_alert)
            interrupted = original
        monkeypatch.setattr(run, "_complete_owner", interrupted)
    with pytest.raises(OSError, match="crash"):
        run.step()
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.step()
    assert not restarted.engine.ks.is_held("main") and not restarted.engine._management.lines["main"].armed
    assert len([row for row in restarted._journal() if row.get("kind") == "owner"]) == 1
    assert len([row for row in restarted.engine.decisions if row["action"] == "slot_line_disarmed"]) == 1
    assert len(owner_alerts(restarted)) == 1
    assert restarted.build_engine().fingerprint() == restarted.engine.fingerprint()
    restarted.close()


def test_status_json_and_markdown_show_required_owner_actions(tmp_path):
    run = runner_case(tmp_path, line=True, halt=True)
    hold_slot(run)
    run._inject(POOL, paused=True)
    run.clock.t = T0 + 600
    run.step()
    status = run.write_status()
    owner = status["owner_controls"]
    assert owner["halted"] and "reset-halt" in owner["release_halt"]
    assert "resume-slot main" in owner["held_slots"]["main"]["release"]
    assert "resume-pool " + POOL in owner["held_pools"][POOL]["release"]
    assert json.loads((run.dir / "status.json").read_text())["owner_controls"] == owner
    markdown = (run.dir / "status.md").read_text()
    assert "Owner holds" in markdown and "resume-slot main" in markdown and "reset-halt" in markdown
    run.close()


def test_no_owner_requests_matches_independent_master_fingerprint_and_journal(smoke_run, tmp_path):
    import hashlib
    from lpbot.paper import BookKey
    from test_wp8_ops import make_runner, Clock as FixtureClock, BASE, STEP_TIMES, drive
    run = make_runner(smoke_run, tmp_path, FixtureClock(BASE + 1290))
    run.init()
    drive(run, run.clock, STEP_TIMES)
    # Generated with git archive cf160e7 src+config and the same recorded fixture scenario.
    assert hashlib.sha256(repr(run.engine.fingerprint()).encode()).hexdigest() == "ee8df1d366da5669aefd0fbffd997bdbdd2d1beb134b3c40653a0929f0cb74bd"
    assert hashlib.sha256((run.dir / "journal.jsonl").read_bytes()).hexdigest() == "baf1791e05549707d9fa4d6f1ecd2ec5400bf6093d87420093cd2c910aed1b50"
    status = json.loads((run.dir / "status.json").read_text())
    status.pop("lifetime")  # P1-T7 and LOGS-FB add only their declared fields; prior status retains golden bytes.
    assert status["feeds"]["bsc"].pop("logs_source") == "publicnode"
    assert isinstance(status["feeds"]["bsc"].pop("logs_source_since"), int)
    assert status["feeds"]["bsc"].pop("hyper_calls") == 0
    for slot_name, slot in status["slots"].items():
        for scale, values in slot["scales"].items():
            book = run.engine.ledger.books[BookKey(slot_name, slot["active_pool"], "primary", scale)]
            position = values.pop("position")
            assert (position["tick_lower"], position["tick_upper"], position["liquidity"]) == (
                book.position.tick_lower, book.position.tick_upper, book.position.liquidity)
            assert values.pop("in_range") == (position["tick_lower"] <= slot["tick"] < position["tick_upper"])
            assert values.pop("last_decision")["key"] == [slot_name, slot["active_pool"], "primary", scale]
    assert hashlib.sha256(json.dumps(status, indent=1, default=str).encode()).hexdigest() == "680cacb235b0e19712260e0707e3a0c5abf784140e7dcdf492c3a61959b9a589"
    assert not hasattr(run.engine, "_owner_request_ids")
    run.close()


@pytest.mark.parametrize("payload", [{}, [], {"id": "invalid", "action": "resume_slot", "target": "main", "by": "bot", "note": "no owner", "wall": 0},
                                     {"id": "invalid", "action": [], "target": "main", "by": "owner", "note": "bad action", "wall": 0}])
def test_malformed_requests_are_rejected_once_without_releasing_hold(tmp_path, payload):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    write_json(run.dir / "owner_requests" / "pending" / "invalid.json", payload)
    run.step()
    assert run.engine.ks.is_held("main")
    assert owner_alerts(run)[0]["outcome"] == "rejected"
    assert len(run.step().get("owner", [])) == 0
    assert len(owner_alerts(run)) == 1
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    run.close()


def test_duplicate_id_in_journal_and_lost_receipt_does_not_apply_twice(tmp_path):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    run.step()
    record = run._journal()[-1]
    run._commit_owner(record)  # replay tolerates an identical duplicate commit, never a conflicting id
    fp = run.engine.fingerprint()
    assert run.build_engine().fingerprint() == fp
    (run.dir / "owner_requests" / "results" / "request-1.json").unlink()
    queue(run)  # completed journal remains authoritative even without the result receipt
    run.step()
    assert run.engine.fingerprint() == fp and len(owner_alerts(run)) == 1
    run.close()


def test_order_of_multiple_requests_is_wall_then_id_not_filename_or_action_type(tmp_path):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run, "reset_halt", None, request_id="a-later", wall=20)
    queue(run, request_id="z-earlier", wall=10)
    queue(run, request_id="b-same-time", wall=20)
    run.step()
    records = [row for row in run._journal() if row.get("kind") == "owner"]
    assert [row["id"] for row in records] == ["z-earlier", "a-later", "b-same-time"]
    assert {row["t"] for row in records} == {T0 + 300}
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    run.close()


def test_early_pending_request_drains_initial_timers_before_same_time_observations(tmp_path):
    run = runner_case(tmp_path, line=True)
    run.clock.t = T0
    queue(run, request_id="before-first-step")
    original_inject = run._inject_feed_obs
    run._inject_feed_obs = lambda: run._inject(POOL, paused=True)
    run.step()
    run._inject_feed_obs = original_inject
    assert [row.get("kind", "observation") for row in run._journal()] == ["observation", "owner"]
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    run.close()


@pytest.mark.parametrize("args", [["resume-slot", "main", "--note", "   "], ["reset-halt", "--note", "okay", "--request-id", "../bad"],
                                 ["resume-pool", "not-a-pool", "--note", "okay"]])
def test_cli_rejects_invalid_envelopes_before_queueing(tmp_path, args, capsys):
    assert cli.main(["--state-dir", str(tmp_path), "owner", *args]) == 2
    assert not (tmp_path / "owner_requests").exists()


def test_same_process_retry_after_alert_failure_does_not_reapply_or_realert(tmp_path, monkeypatch):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    original = run._alert
    def interrupted(kind, **fields):
        result = original(kind, **fields)
        if kind == "owner_action":
            raise OSError("completion failed after alert")
        return result
    monkeypatch.setattr(run, "_alert", interrupted)
    with pytest.raises(OSError):
        run.step()
    monkeypatch.setattr(run, "_alert", original)
    run.step()
    assert len(owner_alerts(run)) == 1 and not run.engine.ks.is_held("main")
    assert len([row for row in run._journal() if row.get("kind") == "owner"]) == 1
    assert len([row for row in run.engine.decisions if row["action"] == "slot_line_disarmed"]) == 1
    run.close()


def test_healthy_reset_is_noop_instead_of_rebasing_drawdown_peak(tmp_path):
    run = runner_case(tmp_path)
    run.step()
    run.clock.t = T0 + 300
    run.step()
    before = run.engine.ks._peak
    queue(run, "reset_halt", None)
    run.step()
    assert not run.engine.ks.halted and run.engine.ks._peak == before
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    run.close()


def test_cli_pool_and_halt_spellings_and_queued_receipts(tmp_path, capsys):
    for index, args in enumerate((["resume-pool", POOL.upper().replace("BSC", "bsc")], ["reset-halt"])):
        assert cli.main(["--state-dir", str(tmp_path), "owner", *args, "--note", "checked", "--request-id", f"cli-{index}"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["request"]["action"] == args[0].replace("-", "_")
        assert result["request"]["target"] == (POOL if index == 0 else None)


def test_request_waits_even_before_first_initialisation(tmp_path):
    state = tmp_path / "state"
    queued = request_action(state, "resume_slot", "main", "before init", request_id="early", clock=lambda: T0 - 1)
    run = runner_case(tmp_path)
    run.step()
    assert run._journal()[-1]["id"] == queued["id"] and run._journal()[-1]["outcome"] == "applied"
    assert owner_alerts(run)[0]["request_id"] == "early"
    run.close()


def test_retry_racing_pending_completion_does_not_apply_twice(tmp_path, monkeypatch):
    from pathlib import Path
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queued = queue(run)
    original = Path.read_text
    pending = run.dir / "owner_requests" / "pending" / "request-1.json"
    raced = False
    def concurrent_completion(path, *args, **kwargs):
        nonlocal raced
        if path == pending and not raced:
            raced = True
            with monkeypatch.context() as restore:
                restore.setattr(Path, "read_text", original)
                run.step()  # pending is completed between the retry's result lookup and pending read
            raise FileNotFoundError(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", concurrent_completion)
    assert queue(run)["id"] == queued["id"] and raced
    run.step()  # if the retry requeued, journal idempotency consumes it without applying again
    assert len([row for row in run._journal() if row.get("kind") == "owner"]) == 1
    assert len(owner_alerts(run)) == 1 and not run.engine.ks.is_held("main")
    run.close()
