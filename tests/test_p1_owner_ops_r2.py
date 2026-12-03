"""P1-T4 R2: mid-step arrivals, conflicting ids and durable independent alert rows."""
from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

from lpbot.ops import owner as owner_ops
from test_c100_mint_exit_cap import POOL, T0
from test_p1_owner_ops import hold_slot, new_runner, owner_alerts, queue, runner_case


@pytest.mark.parametrize("next_time", [T0, T0 + 300])
def test_mid_step_request_waits_for_next_snapshot_and_replay_keeps_main_cooldown(tmp_path, next_time):
    run = runner_case(tmp_path)
    run.engine_kwargs["scales"] = {"k1000": 1000, "dust": 50}
    run.clock.t = T0
    arrived = False
    def observation_and_late_cli():
        nonlocal arrived
        if not arrived:
            run._inject(POOL, paused=True)
            queue(run, "resume_pool", POOL)
            arrived = True
    run._inject_feed_obs = observation_and_late_cli
    first = run.step()
    assert not first.get("owner")  # The request appeared after the step's only queue snapshot.
    assert not [row for row in run._journal() if row.get("kind") == "owner"]
    run.clock.t = next_time
    second = run.step()
    assert second["owner"][0]["outcome"] == "applied"
    assert run.engine.ks.cooldown_until(POOL) == T0 + 72 * 3600
    assert run.live_target()["flat"] and all(book.position is None for book in run.engine.ledger.books.values())
    fingerprint, target = deepcopy(run.engine.fingerprint()), run.live_target()
    run.engine = run.build_engine()
    assert run.engine.fingerprint() == fingerprint
    assert run.live_target() == target and run.engine.ks.cooldown_until(POOL) == T0 + 72 * 3600
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.engine_kwargs = deepcopy(run.engine_kwargs)
    restarted.step()
    assert restarted.engine.fingerprint() == fingerprint and restarted.live_target() == target
    assert restarted.engine.ks.cooldown_until(POOL) == T0 + 72 * 3600
    restarted.close()


def test_conflicting_retry_during_completion_is_rejected_before_publication(tmp_path, monkeypatch):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    read = Path.read_text
    pending = run.dir / "owner_requests" / "pending" / "request-1.json"
    raced = False
    def completion(path, *args, **kwargs):
        nonlocal raced
        if path == pending and not raced:
            raced = True
            with monkeypatch.context() as context:
                context.setattr(Path, "read_text", read)
                run.step()
            raise FileNotFoundError(path)
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", completion)
    with pytest.raises(ValueError, match="different"):
        queue(run, note="conflicting second instruction")
    assert raced and not pending.exists()
    assert queue(run)["outcome"] == "applied"
    assert len(owner_alerts(run)) == 1
    run.close()


def test_conflicting_pending_is_quarantined_without_blocking_or_overwriting_commit(tmp_path):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    original = queue(run)["request"]
    run.step()
    journal, receipt = run._journal()[0], (run.dir / "owner_requests" / "results" / "request-1.json").read_bytes()
    conflicting = {**original, "note": "conflicting note"}
    pending = run.dir / "owner_requests" / "pending" / "request-1.json"
    owner_ops.write_json(pending, conflicting)
    queue(run, "reset_halt", None, request_id="followup")
    result = run.step()
    assert {entry["outcome"] for entry in result["owner"]} == {"applied", "rejected"}
    assert not pending.exists() and run._journal()[0] == journal
    assert (run.dir / "owner_requests" / "results" / "request-1.json").read_bytes() == receipt
    quarantined = list((run.dir / "owner_requests" / "rejected").glob("*.json"))
    assert len(quarantined) == 1 and json.loads(quarantined[0].read_text())["request"] == conflicting
    assert any(alert["outcome"] == "rejected" and alert["request_id"] == "request-1" for alert in owner_alerts(run))
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    assert json.loads((run.dir / "live_target.json").read_text())["engine_now"] == run.engine.now
    assert (run.dir / "status.json").exists() and not run.step().get("owner")
    run.close()


@pytest.mark.parametrize("restart", [False, True])
def test_partial_owner_alert_tail_is_isolated_before_recovery_append(tmp_path, monkeypatch, restart):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    original = run._alert
    half = b'{"kind":"owner_action","request_id":'
    def partial(kind, **fields):
        if kind == "owner_action":
            with (run.dir / "alerts.log").open("ab") as handle:
                handle.write(half)
            raise OSError("interrupted partial alert")
        return original(kind, **fields)
    monkeypatch.setattr(run, "_alert", partial)
    with pytest.raises(OSError, match="partial"):
        run.step()
    if restart:
        run.close()
        run = new_runner(run.dir, run.cfg_dir, run.clock)
    else:
        monkeypatch.setattr(run, "_alert", original)
    run.step()
    assert len(owner_alerts(run)) == 1
    assert not list((run.dir / "owner_requests" / "pending").glob("*.json"))
    tails = list((run.dir / "owner_requests" / "recovery").glob("*.bin"))
    assert len(tails) == 1 and tails[0].read_bytes() == half
    assert (run.dir / "alerts.log").read_bytes().endswith(b"\n")
    run.close()


@pytest.mark.parametrize("restart", [False, True])
def test_complete_alert_with_failed_fsync_must_sync_again_before_receipt(tmp_path, monkeypatch, restart):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    sync, write = os.fsync, owner_ops.write_json
    alert_syncs = 0
    def injected_sync(fd):
        nonlocal alert_syncs
        path = run.dir / "alerts.log"
        if path.exists() and os.fstat(fd).st_ino == path.stat().st_ino:
            alert_syncs += 1
            if alert_syncs == 1:
                raise OSError("alert append completed but fsync failed")
        return sync(fd)
    def gated_receipt(path, record, **kwargs):
        if path.parent.name == "results":
            assert alert_syncs >= 2, "completion skipped the alert durability barrier"
        return write(path, record, **kwargs)
    monkeypatch.setattr(os, "fsync", injected_sync)
    monkeypatch.setattr(owner_ops, "write_json", gated_receipt)
    with pytest.raises(OSError, match="fsync failed"):
        run.step()
    assert not (run.dir / "owner_requests" / "results" / "request-1.json").exists()
    if restart:
        run.close()
        run = new_runner(run.dir, run.cfg_dir, run.clock)
    run.step()
    assert alert_syncs >= 2 and len(owner_alerts(run)) == 1
    assert (run.dir / "owner_requests" / "results" / "request-1.json").exists()
    run.close()


@pytest.mark.parametrize("conflict", [False, True])
def test_publisher_rechecks_result_after_atomic_publication(tmp_path, monkeypatch, conflict):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    run.step()
    receipt = run.dir / "owner_requests" / "results" / "request-1.json"
    before = receipt.read_bytes(), run._journal()
    original = Path.read_text
    reads = 0
    def stale_receipt_lookup(path, *args, **kwargs):
        nonlocal reads
        if path == receipt:
            reads += 1
            if reads <= 2:
                raise FileNotFoundError(path)  # both lookups before publication race with completion
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", stale_receipt_lookup)
    if conflict:
        with pytest.raises(ValueError, match="different"):
            queue(run, note="different intent")
    else:
        assert queue(run)["outcome"] == "applied"
    assert reads >= 3 and not list((run.dir / "owner_requests" / "pending").glob("*.json"))
    assert (receipt.read_bytes(), run._journal()) == before
    run.close()


def test_conflict_alert_recovers_without_replacing_the_committed_result(tmp_path, monkeypatch):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    envelope = queue(run)["request"]
    run.step()
    original_receipt = (run.dir / "owner_requests" / "results" / "request-1.json").read_bytes()
    pending = run.dir / "owner_requests" / "pending" / "request-1.json"
    owner_ops.write_json(pending, {**envelope, "note": "conflict"})
    emit = run._alert
    def interrupted(kind, **fields):
        result = emit(kind, **fields)
        if kind == "owner_action" and fields["outcome"] == "rejected":
            raise OSError("conflict alert interrupted before durable completion")
        return result
    monkeypatch.setattr(run, "_alert", interrupted)
    with pytest.raises(OSError, match="conflict alert"):
        run.step()
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    queue(restarted, "reset_halt", None, request_id="healthy-next")
    restarted.step()
    assert not pending.exists()
    assert len([row for row in owner_alerts(restarted) if row["outcome"] == "rejected"]) == 1
    assert len([row for row in restarted._journal() if row.get("kind") == "owner"]) == 2
    assert (run.dir / "owner_requests" / "results" / "request-1.json").read_bytes() == original_receipt
    restarted.close()


@pytest.mark.parametrize("complete_json", [False, True])
def test_new_nonowner_alert_cannot_concatenate_to_torn_owner_tail(tmp_path, monkeypatch, complete_json):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run)
    emit = run._alert
    def torn(kind, **fields):
        if kind != "owner_action":
            return emit(kind, **fields)
        row = {"kind": kind, **fields}
        payload = json.dumps(row).encode() if complete_json else b'{"kind":"owner_action"'
        with (run.dir / "alerts.log").open("ab") as handle:
            handle.write(payload)  # no newline; simulate an interruption even after a complete JSON value
        raise OSError("torn alert")
    monkeypatch.setattr(run, "_alert", torn)
    with pytest.raises(OSError):
        run.step()
    monkeypatch.setattr(run, "_alert", emit)
    run._alert("feed_recovered", chain="bsc")  # could come from a background alert before the next owner retry
    run.step()
    assert len(owner_alerts(run)) == 1
    parsed = list(map(json.loads, (run.dir / "alerts.log").read_text().splitlines()))
    assert any(row["kind"] == "feed_recovered" for row in parsed)
    assert not list((run.dir / "owner_requests" / "pending").glob("*.json"))
    run.close()


def test_late_arrival_after_owner_batch_snapshot_never_joins_that_batch(tmp_path):
    run = runner_case(tmp_path, line=True)
    hold_slot(run)
    queue(run, request_id="first")
    def late():
        queue(run, "reset_halt", None, request_id="late")
    run._inject_feed_obs = late
    result = run.step()
    assert [row["id"] for row in result["owner"]] == ["first"]
    run._inject_feed_obs = lambda: None
    assert [row["id"] for row in run.step()["owner"]] == ["late"]
    assert run.build_engine().fingerprint() == run.engine.fingerprint()
    run.close()
