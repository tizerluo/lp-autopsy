from contextlib import closing, contextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import sys
from types import ModuleType, SimpleNamespace as NS

import pytest

from lpbot.dashboard_jobs import export_books as job

POOL = "bsc:0x" + "aa" * 20
OTHER = "bsc:0x" + "bb" * 20
ROTATION = "robinhood:0x" + "cc" * 20
SLOT = "bsc:0x" + "dd" * 20


@pytest.fixture
def inputs(tmp_path):
    lpbot, live, out = (tmp_path / part for part in ("lpbot", "live ?#", "out"))
    (lpbot / "config").mkdir(parents=True)
    (lpbot / "config/targets.yaml").write_text(f"active: {POOL} # 首选/USD 1% Uniswap v3\n")
    (live / "snapshots").mkdir(parents=True)
    (live / "runner_state.json").write_text('{"engine_now": 30}')
    (live / "journal.jsonl").write_bytes(b'{"t": 10}\n{"t": 20}\n{"t":')
    (live / "snapshots/pool.json").write_text('{"state": "synthetic"}')
    with closing(sqlite3.connect(live / "lpbot.sqlite")) as connection:
        connection.execute("CREATE TABLE test_state (value)")
        connection.execute("INSERT INTO test_state VALUES (42)")
        connection.commit()
    return lpbot, live, out


def fake_engine():
    marks = [NS(ts=100), NS(ts=100 + 86400), NS(ts=100 + 2 * 86400)]
    key = NS(slot="satellite", pool=POOL, arm="primary", scale="k1000")
    # The real keys are hashable named tuples; identity-hashable NS-like keys suffice for the fake ledger.
    key = type("Key", (), vars(key))()
    skipped = type("Key", (), dict(slot="main", pool=OTHER, arm="k2", scale="dust"))()
    book = NS(marks=marks, state="idle", n_remint=3, n_exit=2)
    engine = NS(ledger=NS(books={key: book, skipped: NS(marks=[])}),
                ctx={POOL: NS(meta=NS(sym0="TEST", sym1="USD", fee=10000))})
    stats = dict(zip(job.STAT_FIELDS, [2.5, 4.0, 1.5, -5.0, -2.5, 25.0, 40.0, 15.0, 1000.0]))
    calls = []

    def window_stats(first, last):
        calls.append((first, last))
        return stats

    return engine, window_stats, calls


def test_exact_legacy_fields_and_first_last_mark_statistics():
    engine, stats, calls = fake_engine()
    rows = job.export_rows(engine, stats)
    assert len(rows) == 1
    assert rows[0] == {
        "slot": "satellite", "pool": POOL, "arm": "primary", "scale": "k1000", "pair": "TEST/USD",
        "fee_tier": 10000, "t0": 100, "t1": 172900, "days": 2, "state": "idle", "n_remint": 3, "n_exit": 2,
        "net_pct": 2.5, "fee_pct": 4.0, "cost_pct": 1.5, "hodl_pct": -5.0, "total_pct": -2.5,
        "net": 25.0, "fees": 40.0, "costs": 15.0, "equity_a": 1000.0,
    }
    book = next(iter(engine.ledger.books.values()))
    assert calls == [(book.marks[0], book.marks[-1])]
    engine.ctx[POOL].meta = NS()
    assert job.export_rows(engine, stats)[0]["pair"] == "?/?"
    assert job.export_rows(engine, stats)[0]["fee_tier"] is None


@pytest.mark.parametrize("pool_shape", ["mapping", "list"])
def test_names_first_source_and_first_occurrence_win(inputs, pool_shape):
    lpbot, live, _ = inputs
    with (lpbot / "config/targets.yaml").open("a") as stream:
        stream.write(f"- {POOL} # 次选/USD 0.3%\n")
    added = [{"kind": "pool_added", "pool": POOL, "name": "alert must lose"},
             {"kind": "pool_added", "pool": OTHER.upper().replace("BSC:0X", "bsc:0x"), "name": "旧告警/USD"},
             {"kind": "pool_added", "pool": OTHER, "name": "新告警/USD"},
             {"kind": "pool_added", "pool": SLOT, "name": " "},
             {"kind": "other", "pool": SLOT, "name": "wrong kind"}, []]
    (live / "alerts.log").write_text("\n".join(json.dumps(row) for row in added) + '\n{"unfinished":')
    pools = {POOL: {"pair": "rotation must lose"}, OTHER: {"pair": "also lose"}, ROTATION: {"pair": "轮换/USD"}}
    if pool_shape == "list":
        pools = [{"pool": pool, **row} for pool, row in pools.items()]
    (live / "status.json").write_text(json.dumps({
        "rotation": {"satellite": {"pools": pools}},
        "slots": {"satellite": {"active_pool": ROTATION, "pair": "slot must lose"},
                  "main": {"active_pool": SLOT, "pair": "主槽/USD"}},
    }))
    assert job.load_names(lpbot, live) == {POOL: "首选/USD 1%", OTHER: "旧告警/USD", ROTATION: "轮换/USD", SLOT: "主槽/USD"}


@pytest.mark.parametrize("status", [None, "{broken", "[]", '{"rotation": 1, "slots": "bad"}'])
def test_optional_name_sources_cannot_block_targets(inputs, status):
    lpbot, live, _ = inputs
    if status is not None:
        (live / "status.json").write_text(status)
    assert job.load_names(lpbot, live) == {POOL: "首选/USD 1%"}


def test_snapshot_order_readonly_uri_and_complete_journal(inputs, monkeypatch):
    _, live, out = inputs
    events = []
    copy_file, copy_tree, connect = job.shutil.copy2, job.shutil.copytree, sqlite3.connect
    read_bytes = Path.read_bytes
    before = {path.relative_to(live): path.read_bytes() for path in live.rglob("*") if path.is_file()}

    def file_copy(src, dst):
        events.append("runner_state")
        return copy_file(src, dst)

    def journal_read(path):
        if path == live / "journal.jsonl":
            events.append("journal")
        return read_bytes(path)

    def tree_copy(src, dst):
        events.append("snapshots")
        return copy_tree(src, dst)

    def checked_connect(path, **kwargs):
        if kwargs.get("uri"):
            events.append("sqlite")
            assert path == (live / "lpbot.sqlite").as_uri() + "?mode=ro"
            connection = connect(path, **kwargs)
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                connection.execute("INSERT INTO test_state VALUES (99)")
            return connection
        return connect(path, **kwargs)

    monkeypatch.setattr(job.shutil, "copy2", file_copy)
    monkeypatch.setattr(job.shutil, "copytree", tree_copy)
    monkeypatch.setattr(Path, "read_bytes", journal_read)
    monkeypatch.setattr(job.sqlite3, "connect", checked_connect)
    job.snapshot_live(live, out / "state")
    assert events == ["runner_state", "journal", "snapshots", "sqlite"]
    assert (out / "state/journal.jsonl").read_bytes() == b'{"t": 10}\n{"t": 20}\n'
    assert (out / "state/snapshots/pool.json").read_bytes() == before[Path("snapshots/pool.json")]
    with closing(connect(out / "state/lpbot.sqlite")) as connection:
        assert connection.execute("SELECT value FROM test_state").fetchall() == [(42,)]
    assert {path.relative_to(live): path.read_bytes() for path in live.rglob("*") if path.is_file()} == before


def test_snapshot_includes_committed_uncheckpointed_wal(inputs):
    _, live, out = inputs
    with closing(sqlite3.connect(live / "lpbot.sqlite")) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO test_state VALUES (43)")
        writer.commit()
        assert (live / "lpbot.sqlite-wal").stat().st_size > 0
        job.snapshot_live(live, out / "state")
        with closing(sqlite3.connect(out / "state/lpbot.sqlite")) as connection:
            assert connection.execute("SELECT value FROM test_state ORDER BY value").fetchall() == [(42,), (43,)]


def test_atomic_json_only_replaces_after_complete_file(inputs, monkeypatch):
    _, _, out = inputs
    out.mkdir()
    target = out / "books_2026-10-22.json"
    target.write_text('["old"]')
    replace = job.os.replace
    calls = []

    def publish(src, dst):
        calls.append((src, dst))
        assert Path(src).parent == target.parent
        assert json.loads(Path(src).read_text()) == [{"pair": "测试/USD"}]
        assert target.read_text() == '["old"]'
        replace(src, dst)

    monkeypatch.setattr(job.os, "replace", publish)
    job.atomic_json(target, [{"pair": "测试/USD"}])
    assert len(calls) == 1
    assert json.loads(target.read_text()) == [{"pair": "测试/USD"}]
    assert list(out.iterdir()) == [target]


@pytest.mark.parametrize("failure", ["serialize", "rename"])
def test_failed_atomic_write_preserves_old_file_and_removes_temp(inputs, monkeypatch, failure):
    _, _, out = inputs
    out.mkdir()
    target = out / "names_2026-10-22.json"
    target.write_text('{"old": true}')
    value = float("nan") if failure == "serialize" else {"new": True}
    if failure == "rename":
        def fail_replace(*args):
            raise OSError("rename failed")
        monkeypatch.setattr(job.os, "replace", fail_replace)
    with pytest.raises((ValueError, OSError)):
        job.atomic_json(target, value)
    assert target.read_text() == '{"old": true}'
    assert list(out.iterdir()) == [target]


def test_retention_groups_by_date_and_only_removes_matching_files(inputs):
    _, _, out = inputs
    out.mkdir()
    for day in ("2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22"):
        for kind in ("books", "names"):
            (out / f"{kind}_{day}.json").write_text("[]")
    untouched = ["books.json", "names_2026-10-01.json.bak", "books_2026-10-02.tmp", "notes.md",
                 "names_2026-99-99.json", ".books_2026-10-01.json.tmp"]
    for name in untouched:
        (out / name).write_text("keep")
    (out / "books_2026-10-18.json").mkdir()
    job.prune_exports(out, 2)
    assert all((out / name).exists() for name in untouched)
    assert (out / "books_2026-10-18.json").is_dir()
    assert sorted(path.name for path in out.glob("*_2026-10-??.json") if path.is_file()) == [
        "books_2026-10-21.json", "books_2026-10-22.json", "names_2026-10-21.json", "names_2026-10-22.json"]


@pytest.mark.parametrize("failure", ["snapshot", "engine", "rows", "publish", None])
def test_run_export_always_cleans_snapshot_and_uses_fake_engine(inputs, monkeypatch, failure):
    lpbot, live, out = inputs
    original_snapshot = job.snapshot_live
    seen = []

    def snapshot(src, dst):
        seen.append(dst)
        assert src == live and dst.is_relative_to(out)
        if failure == "snapshot":
            dst.mkdir()
            (dst / "partial").write_text("partial")
            raise OSError("snapshot failed")
        original_snapshot(src, dst)

    @contextmanager
    def replay(root, state):
        assert root == lpbot and state == seen[0] and state.exists()
        if failure == "engine":
            raise RuntimeError("build failed")
        engine, stats, _ = fake_engine()
        if failure == "rows":
            engine.ctx.clear()
        yield engine, stats

    monkeypatch.setattr(job, "snapshot_live", snapshot)
    monkeypatch.setattr(job, "replay_engine", replay)
    if failure == "publish":
        def fail_publish(*args):
            raise OSError("publish failed")
        monkeypatch.setattr(job, "atomic_json", fail_publish)
    if failure:
        with pytest.raises((OSError, RuntimeError, KeyError)):
            job.run_export(lpbot, live, out)
        assert list(out.iterdir()) == []
    else:
        result = job.run_export(lpbot, live, out)
        assert result["date"] == datetime.now(UTC).date().isoformat()
        assert result["books"] == result["names"] == 1
        assert json.loads(Path(result["books_file"]).read_text())[0]["net"] == 25
        assert json.loads(Path(result["names_file"]).read_text()) == {POOL: "首选/USD 1%"}
        assert sorted(path.name for path in out.iterdir()) == [f"books_{result['date']}.json", f"names_{result['date']}.json"]
    assert seen and not seen[0].parent.exists()


@pytest.mark.parametrize("failure", [False, True])
def test_replay_loader_uses_requested_src_and_closes_store_without_real_lpbot(inputs, monkeypatch, failure):
    lpbot, _, out = inputs
    (lpbot / "src/lpbot").mkdir(parents=True)
    snapshot = out / "state"
    old_path, old_flag = sys.path[:], sys.dont_write_bytecode
    closed = []
    sentinel = object()

    class FakeRunner:
        def __init__(self, state):
            assert state == snapshot
            assert sys.path[0] == str(lpbot / "src") and sys.dont_write_bytecode
            self.store = NS(close=lambda: closed.append(True))

        def build_engine(self):
            if failure:
                raise RuntimeError("fake build failed")
            return sentinel

    for name in ("lpbot", "lpbot.ops", "lpbot.ops.runner", "lpbot.paper", "lpbot.paper.ledger"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    sys.modules["lpbot.ops.runner"].PaperRunner = FakeRunner
    sys.modules["lpbot.paper.ledger"].window_stats = sentinel
    if failure:
        with pytest.raises(RuntimeError):
            with job.replay_engine(lpbot, snapshot):
                pytest.fail("failed build cannot yield")
    else:
        with job.replay_engine(lpbot, snapshot) as result:
            assert result == (sentinel, sentinel)
    assert closed == [True]
    assert sys.path == old_path and sys.dont_write_bytecode == old_flag


@pytest.mark.parametrize("destination", ["live", "lpbot"])
def test_output_cannot_write_inside_input_roots(inputs, destination):
    lpbot, live, _ = inputs
    out = (live if destination == "live" else lpbot) / "export"
    with pytest.raises(ValueError, match="输出目录"):
        job.run_export(lpbot, live, out)
    assert not out.exists()


def test_cli_flags_default_retention_and_rejects_zero(inputs):
    lpbot, live, out = inputs
    flags = ["--lpbot", str(lpbot), "--live-state", str(live), "--out", str(out)]
    args = job.parser().parse_args(flags)
    assert (args.lpbot, args.live_state, args.out, args.keep) == (lpbot, live, out, 7)
    with pytest.raises(SystemExit):
        job.parser().parse_args(flags + ["--keep", "0"])
    with pytest.raises(ValueError):
        job.run_export(lpbot, live, out, keep=0)
    assert not out.exists()
