"""R3: preserve the initial timer provenance BEFORE the first owner journal commit."""
from copy import deepcopy
import json

import pytest

from test_c100_mint_exit_cap import POOL, T0
from test_p1_owner_ops import new_runner, queue, runner_case


@pytest.mark.parametrize("next_time", [T0, T0 + 300, None])
def test_restart_between_late_request_arrival_and_first_owner_commit_matches_continuous_run(tmp_path, next_time):
    results = []
    for restart in (False, True):
        run = runner_case(tmp_path / str(restart))
        run.engine_kwargs["scales"] = {"k1000": 1000, "dust": 50}
        run.clock.t = T0
        def late():
            run._inject(POOL, paused=True)
            queue(run, "resume_pool", POOL)
        run._inject_feed_obs = late
        first = run.step()
        assert not first.get("owner")
        assert len(run._journal()) == 1 and "kind" not in run._journal()[0]
        assert len(list((run.dir / "owner_requests" / "pending").glob("*.json"))) == 1
        assert run.state["engine_now"] is None
        assert all(book.position is None for book in run.engine.ledger.books.values())
        kwargs = deepcopy(run.engine_kwargs)
        run._inject_feed_obs = lambda: None
        if restart:
            run.close()
            run = new_runner(run.dir, run.cfg_dir, run.clock)
            run.engine_kwargs = kwargs
        if next_time is None:
            run._safe_target = lambda: None  # the saved engine can process pending even during a feed outage
        else:
            run.clock.t = next_time
        applied = run.step()
        assert applied["owner"][0]["outcome"] == "applied"
        results.append((run.engine.ks.cooldown_until(POOL), deepcopy(run.engine.fingerprint()), run.live_target()))
        run.close()
    assert results[0] == results[1]
    assert results[0][0] == T0 + 72 * 3600 and results[0][2]["flat"]


def test_initial_barrier_is_durable_before_any_observation_or_request_and_before_timers(tmp_path, monkeypatch):
    run = runner_case(tmp_path)
    run.clock.t = T0
    checkpoint = run.dir / "owner_requests" / "initial_barrier.json"
    seen = []
    def observe():
        payload = json.loads(checkpoint.read_text())
        assert payload == {"version": 1, "start_ts": T0, "status": "pending", "prefix": None}
        assert run._journal() == []
        run._inject(POOL, paused=True)
        seen.append(payload)
    run._inject_feed_obs = observe
    run.step()
    assert len(seen) == 1 and json.loads(checkpoint.read_text())["status"] == "pending"
    run._inject_feed_obs = lambda: None
    original = run.engine.run_until
    def drain(ts):
        payload = json.loads(checkpoint.read_text())
        assert payload["status"] == "drained" and payload["prefix"] == 1
        return original(ts)
    monkeypatch.setattr(run.engine, "run_until", drain)
    queue(run, "resume_pool", POOL)
    run.step()
    assert run._journal()[-1]["initial_journal_prefix"] == 1
    run.close()


def test_drained_checkpoint_before_timer_execution_restarts_at_the_committed_barrier(tmp_path, monkeypatch):
    run = runner_case(tmp_path)
    run.clock.t = T0
    run._inject_feed_obs = lambda: run._inject(POOL, paused=True)
    run.step()
    run._inject_feed_obs = lambda: None
    queue(run, "resume_pool", POOL)
    def crash(ts):
        raise OSError("crash after checkpoint, before initial timers")
    monkeypatch.setattr(run.engine, "run_until", crash)
    with pytest.raises(OSError, match="before initial timers"):
        run.step()
    payload = json.loads((run.dir / "owner_requests" / "initial_barrier.json").read_text())
    assert payload["status"] == "drained" and payload["prefix"] == 1
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.step()
    assert restarted.engine.ks.cooldown_until(POOL) == T0 + 72 * 3600
    assert restarted.live_target()["flat"] and restarted.build_engine().fingerprint() == restarted.engine.fingerprint()
    restarted.close()


def test_pending_barrier_recovers_even_if_first_step_crashes_before_saving_runner_state(tmp_path, monkeypatch):
    run = runner_case(tmp_path)
    run.clock.t = T0
    def late():
        run._inject(POOL, paused=True)
        queue(run, "resume_pool", POOL)
    run._inject_feed_obs = late
    def crash():
        raise OSError("crash before runner_state save")
    monkeypatch.setattr(run, "_save_state", crash)
    with pytest.raises(OSError, match="runner_state save"):
        run.step()
    assert not (run.dir / "runner_state.json").exists()
    assert json.loads((run.dir / "owner_requests" / "initial_barrier.json").read_text())["status"] == "pending"
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.step()
    assert restarted.engine.ks.cooldown_until(POOL) == T0 + 72 * 3600 and restarted.live_target()["flat"]
    assert restarted._journal()[-1]["initial_journal_prefix"] == 1
    restarted.close()


@pytest.mark.parametrize("prefix", [0, 1])
def test_running_engine_rejects_sidecar_corruption_before_first_owner_commit(tmp_path, prefix):
    run = runner_case(tmp_path)
    run.step()
    path = run.dir / "owner_requests" / "initial_barrier.json"
    payload = json.loads(path.read_text())
    assert payload["status"] == "drained"
    if prefix:
        payload["prefix"] = 1000
    else:
        payload["status"] = "corrupt"
    path.write_text(json.dumps(payload))
    queue(run)
    before = deepcopy(run.engine.fingerprint())
    with pytest.raises(ValueError, match="initial barrier checkpoint"):
        run.step()
    assert run.engine.fingerprint() == before and not run._journal()
    run.close()


def test_legacy_multistep_state_without_sidecar_restarts_and_commits_first_owner(tmp_path):
    run = runner_case(tmp_path, line=True)
    run.engine_kwargs["scales"] = {"k1000": 1000, "dust": 50}
    run._inject_feed_obs = lambda: run._inject(POOL, paused=False)
    for index in range(120):
        run.clock.t = T0 + 1 + index * 3600
        run.step()
    assert run.engine.ks.is_held("main") and len(run._journal()) == 120
    checkpoint = run.dir / "owner_requests" / "initial_barrier.json"
    checkpoint.unlink()  # simulate a pre-P1-T4 state directory that has already advanced many times
    before, state = deepcopy(run.engine.fingerprint()), (run.dir / "runner_state.json").read_bytes()
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.engine_kwargs = deepcopy(run.engine_kwargs)
    restarted.step()
    assert restarted.engine.fingerprint() == before
    assert not checkpoint.exists()
    assert "initial_barrier" not in json.loads(state)
    queue(restarted, "resume_slot", "main")
    restarted.step()
    assert restarted._journal()[-1]["initial_journal_prefix"] == 0
    assert not restarted.engine.ks.is_held("main") and not restarted.engine._management.lines["main"].armed
    fingerprint, target = deepcopy(restarted.engine.fingerprint()), restarted.live_target()
    restarted.close()
    final = new_runner(run.dir, run.cfg_dir, run.clock)
    final.engine_kwargs = deepcopy(run.engine_kwargs)
    final.step()
    assert final.engine.fingerprint() == fingerprint and final.live_target() == target
    final.close()


@pytest.mark.parametrize("damage", ["json", "start", "prefix", "status", "missing_prefix", "future_journal", "owner_mismatch"])
def test_invalid_or_conflicting_sidecar_stops_before_owner_action(tmp_path, damage):
    run = runner_case(tmp_path)
    run.clock.t = T0
    run._inject_feed_obs = lambda: run._inject(POOL, paused=True)
    run.step()
    checkpoint = run.dir / "owner_requests" / "initial_barrier.json"
    payload = json.loads(checkpoint.read_text())
    if damage == "json":
        checkpoint.write_text("{bad JSON")
    else:
        if damage == "start":
            payload["start_ts"] += 1
        elif damage == "prefix":
            payload.update(status="drained", prefix=1000)
        elif damage == "status":
            payload["status"] = "unknown"
        elif damage == "missing_prefix":
            payload.pop("prefix")
        elif damage == "future_journal":
            with run._journal_path().open("a") as handle:
                handle.write(json.dumps({"t": T0 + 1, "pool": POOL, "fields": {"paused": False}}) + "\n")
        else:
            run._inject_feed_obs = lambda: None
            queue(run, "resume_pool", POOL, request_id="first")
            run.step()
            payload = json.loads(checkpoint.read_text())
            assert payload["prefix"] == 1
            payload["prefix"] = 0
        checkpoint.write_text(json.dumps(payload))
    journal, receipt_files = run._journal_path().read_bytes(), list((run.dir / "owner_requests" / "results").glob("*.json"))
    queue(run, "resume_pool", POOL, request_id="pending")
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    with pytest.raises(ValueError, match="initial barrier checkpoint"):
        restarted.step()
    assert restarted._journal_path().read_bytes() == journal
    assert list((run.dir / "owner_requests" / "results").glob("*.json")) == receipt_files
    assert (run.dir / "owner_requests" / "pending" / "pending.json").exists()
    restarted.close()


def test_no_owner_startup_artifacts_including_runner_state_are_byte_identical_to_r2(tmp_path):
    import hashlib
    from lpbot.paper import BookKey
    run = runner_case(tmp_path)
    # This golden binds the historical R2 CONFIG as well as its runner: three
    # new null opt-ins change cfg_hash bytes, not the legacy engine behavior.
    # Keep the old fixture config here instead of replacing historical hashes.
    # The actual null-key upgrade/config_changed path is covered by KS tests.
    import yaml
    path = run.cfg_dir / "risk.yaml"
    risk = yaml.safe_load(path.read_text())
    for key in ("pool_drop_soft", "event_calendar", "price_clear_hysteresis"):
        risk["kill"].pop(key, None)   # deployed config carries real since keys; the golden predates them
    path.write_text(yaml.safe_dump(risk))
    run._inject_feed_obs = lambda: run._inject(POOL, paused=False)
    # Independently generated from git show 4a076b3:src/lpbot/ops/runner.py on the same deterministic snapshots.
    expected = [
        ("a491d532aef69ac1aa2774cb731a84d03bb0d6d49f609bc24cb6f8f4f5edf01f",
         "f76fa9daef0558da578aea656ac0319d1c9c3d9ec157208393e96d793783d225",
         "e9418e14e1b35c7623354cf58f0967913d2aa57339159e280007e2750ab35b62",
         "21b42f7b72c3308fd011332340d61fc92be8b96e6101125e3fce2143d7b7b642"),
        ("34ddf0578aa2eb181e7269567fd3c8abd94e0cecbcada7d8a68afca5478408be",
         "1d63047fb8d35444bf353ba028a1c18136b6753cacf525749fef9b811b12ee3d",
         "e751e323d7ab46b0f3ffa0dd978df3e27c118c135d5effe89100f896050f1fcd",
         "937b15f2cf95664e6519cfa1ba94c0ce8798bf164a29db6fbf14187c0ba174fa")]
    for ts, hashes in zip((T0, T0 + 300), expected):
        run.clock.t = ts
        run.step()
        run.write_status()
        contents = []
        for name in ("runner_state.json", "journal.jsonl", "status.json", "live_target.json"):
            raw = (run.dir / name).read_bytes()
            if name == "status.json":
                status = json.loads(raw)
                status.pop("lifetime")  # Keep prior golden fields, asserting only the declared additive telemetry.
                assert status["feeds"]["bsc"].pop("logs_source") == "publicnode"
                assert isinstance(status["feeds"]["bsc"].pop("logs_source_since"), int)
                assert status["feeds"]["bsc"].pop("hyper_calls") == 0
                for slot_name, slot in status["slots"].items():
                    for scale, values in slot["scales"].items():
                        book = run.engine.ledger.books[BookKey(slot_name, slot["active_pool"], "primary", scale)]
                        position = values.pop("position")
                        if book.position is None:
                            assert position is None and values.pop("in_range") is None
                        else:
                            assert (position["tick_lower"], position["tick_upper"], position["liquidity"]) == (
                                book.position.tick_lower, book.position.tick_upper, book.position.liquidity)
                            assert values.pop("in_range") == (position["tick_lower"] <= slot["tick"] < position["tick_upper"])
                        decision = values.pop("last_decision")
                        expected_decision = next((d for d in reversed(run.engine.decisions) if tuple(d["key"]) == book.key), None)
                        assert decision == json.loads(json.dumps(expected_decision))
                raw = json.dumps(status, indent=1, default=str).encode()
            contents.append(hashlib.sha256(raw).hexdigest())
        assert tuple(contents) == hashes
        assert not [row for row in run._journal() if row.get("kind") == "owner"]
    run.close()
