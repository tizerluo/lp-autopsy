"""R4: publish a cross-file checkpoint only after its journal dependency is durable."""
import json
import os

import pytest

from lpbot.ops import owner as owner_ops
from test_c100_mint_exit_cap import POOL, T0
from test_p1_owner_ops import new_runner, queue, runner_case


def initial_observation(run, *, request=True):
    run.clock.t = T0
    def late():
        run._inject(POOL, paused=True)
        if request:
            queue(run, "resume_pool", POOL)
    run._inject_feed_obs = late
    run.step()
    run._inject_feed_obs = lambda: None
    assert len(run._journal()) == 1


def is_file(fd, path):
    return path.exists() and (os.fstat(fd).st_dev, os.fstat(fd).st_ino) == (path.stat().st_dev, path.stat().st_ino)


@pytest.mark.parametrize("status", ["pending", "drained"])
def test_referenced_journal_and_directory_sync_precede_checkpoint_publication(tmp_path, monkeypatch, status):
    run = runner_case(tmp_path)
    initial_observation(run)
    journal = run._journal_path()
    checkpoint = run.dir / "owner_requests" / "initial_barrier.json"
    sync, write = os.fsync, owner_ops.write_json
    events = []
    def tracked(fd):
        sync(fd)
        if is_file(fd, journal):
            events.append("journal")
        elif is_file(fd, run.dir):
            events.append("journal-directory")
    def publish(path, record, **kwargs):
        if path == checkpoint:
            assert events[:2] == ["journal", "journal-directory"], "checkpoint precedes durable journal dependency"
            events.append("checkpoint")
        return write(path, record, **kwargs)
    monkeypatch.setattr(os, "fsync", tracked)
    monkeypatch.setattr(owner_ops, "write_json", publish)
    if status == "pending":
        checkpoint.unlink()
        run._checkpoint_initial_barrier()
    else:
        run.step()
    assert json.loads(checkpoint.read_text())["status"] == status
    run.close()


@pytest.mark.parametrize("loss", ["unsynced-tail", "unsynced-directory-entry"])
def test_power_loss_may_discard_unsynced_journal_but_retains_published_checkpoint(tmp_path, monkeypatch, loss):
    run = runner_case(tmp_path)
    run.engine_kwargs["scales"] = {"k1000": 1000, "dust": 50}
    initial_observation(run)
    journal = run._journal_path()
    checkpoint = run.dir / "owner_requests" / "initial_barrier.json"
    sync, write = os.fsync, owner_ops.write_json
    durable_bytes, durable_name = b"", False
    def tracked(fd):
        nonlocal durable_bytes, durable_name
        sync(fd)
        if is_file(fd, journal):
            durable_bytes = journal.read_bytes()
        elif is_file(fd, run.dir):
            durable_name = True
    def interrupted(path, record, **kwargs):
        result = write(path, record, **kwargs)
        if path == checkpoint and record["status"] == "drained":
            raise OSError("power loss after checkpoint publication")
        return result
    with monkeypatch.context() as injected:
        injected.setattr(os, "fsync", tracked)
        injected.setattr(owner_ops, "write_json", interrupted)
        with pytest.raises(OSError, match="power loss"):
            run.step()
    assert json.loads(checkpoint.read_text())["prefix"] == 1
    run.close()
    # The IO model may discard every byte/name not protected by its corresponding successful fsync.
    if loss == "unsynced-directory-entry" and not durable_name:
        journal.unlink()
    else:
        journal.write_bytes(durable_bytes)
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.engine_kwargs = run.engine_kwargs
    restarted.step()
    assert restarted.engine.ks.cooldown_until(POOL) == T0 + 72 * 3600
    assert restarted.live_target()["flat"] and all(book.position is None for book in restarted.engine.ledger.books.values())
    assert restarted.build_engine().fingerprint() == restarted.engine.fingerprint()
    restarted.close()


@pytest.mark.parametrize("failure", ["journal", "directory"])
def test_dependency_sync_failure_cannot_publish_drained_or_execute_owner(tmp_path, monkeypatch, failure):
    run = runner_case(tmp_path)
    initial_observation(run)
    checkpoint = run.dir / "owner_requests" / "initial_barrier.json"
    before = checkpoint.read_bytes()
    sync = os.fsync
    def fail(fd):
        if is_file(fd, run._journal_path() if failure == "journal" else run.dir):
            raise OSError("dependency fsync failed")
        return sync(fd)
    with monkeypatch.context() as injected:
        injected.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="dependency fsync failed"):
            run.step()
    assert checkpoint.read_bytes() == before
    assert not [row for row in run._journal() if row.get("kind") == "owner"]
    assert all(book.position is None for book in run.engine.ledger.books.values())
    run.step()
    assert run.engine.ks.cooldown_until(POOL) == T0 + 72 * 3600
    run.close()


def test_stable_checkpoint_does_not_sync_journal_on_every_step(tmp_path, monkeypatch):
    run = runner_case(tmp_path)
    run.clock.t = T0 + 1
    run._inject_feed_obs = lambda: run._inject(POOL, paused=False)
    run.step()
    checkpoint = run.dir / "owner_requests" / "initial_barrier.json"
    original = checkpoint.read_bytes(), checkpoint.stat().st_mtime_ns
    def unexpected(fd):
        if is_file(fd, run._journal_path()):
            pytest.fail("stable barrier should not add journal fsync work to every step")
    monkeypatch.setattr(os, "fsync", unexpected)
    for offset in (300, 600, 900):
        run.clock.t = T0 + offset
        run.step()
    assert (checkpoint.read_bytes(), checkpoint.stat().st_mtime_ns) == original
    run.close()
