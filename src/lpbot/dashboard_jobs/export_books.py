"""Daily, offline book export from a disposable, consistent paper-state snapshot."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile

STAT_FIELDS = ("net_pct", "fee_pct", "cost_pct", "hodl_pct", "total_pct", "net", "fees", "costs", "equity_a")
POOL_KEY = re.compile(r"[a-zA-Z0-9_-]+:0x[0-9a-fA-F]{40}\b")
EXPORT_FILE = re.compile(r"(?:books|names)_(\d{4}-\d{2}-\d{2})\.json\Z")


def snapshot_live(live: Path, dst: Path) -> None:
    """cf_daily.snapshot_live order: state, complete journal lines, snapshots, then a read-only SQLite backup."""
    dst.mkdir(parents=True)
    shutil.copy2(live / "runner_state.json", dst / "runner_state.json")
    lines = (live / "journal.jsonl").read_bytes().splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        lines = lines[:-1]
    (dst / "journal.jsonl").write_bytes(b"".join(lines))
    shutil.copytree(live / "snapshots", dst / "snapshots")
    uri = (live / "lpbot.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as src:
        with closing(sqlite3.connect(dst / "lpbot.sqlite")) as out:
            with out:
                src.backup(out)


@contextmanager
def replay_engine(lpbot: Path, snapshot: Path):
    """Only rebuild the copied state; close its store before deleting it. No bytecode writes under --lpbot."""
    src = lpbot / "src"
    if not (src / "lpbot").is_dir():
        raise FileNotFoundError(f"缺少 lpbot 源码目录：{src / 'lpbot'}")
    old_path, old_bytecode = sys.path[:], sys.dont_write_bytecode
    runner = None
    sys.path.insert(0, str(src))
    sys.dont_write_bytecode = True
    try:
        from lpbot.ops.runner import PaperRunner
        from lpbot.paper.ledger import window_stats

        runner = PaperRunner(snapshot)
        yield runner.build_engine(), window_stats
    finally:
        try:
            if runner is not None and runner.store is not None:
                runner.store.close()
        finally:
            sys.path[:] = old_path
            sys.dont_write_bytecode = old_bytecode


def export_rows(engine, window_stats) -> list[dict]:
    """Same fields and first/last stored-mark statistics as reports/edge/dump_books.py."""
    rows = []
    for key, book in engine.ledger.books.items():
        if not book.marks:
            continue
        first, last = book.marks[0], book.marks[-1]
        stats = window_stats(first, last)
        meta = engine.ctx[key.pool].meta
        rows.append({"slot": key.slot, "pool": key.pool, "arm": key.arm, "scale": key.scale,
                     "pair": f"{getattr(meta, 'sym0', '?')}/{getattr(meta, 'sym1', '?')}",
                     "fee_tier": getattr(meta, "fee", None), "t0": first.ts, "t1": last.ts,
                     "days": (last.ts - first.ts) / 86400, "state": book.state,
                     "n_remint": book.n_remint, "n_exit": book.n_exit,
                     **{field: stats[field] for field in STAT_FIELDS}})
    return rows


def load_names(lpbot: Path, live: Path) -> dict[str, str]:
    """First usable name wins: targets comments, pool_added, satellite rotation, then active slots."""
    names = {}

    def add(pool, name):
        if isinstance(pool, str) and POOL_KEY.fullmatch(pool) and isinstance(name, str) and name.strip():
            names.setdefault(pool.lower(), name.strip())

    for line in (lpbot / "config" / "targets.yaml").read_text(encoding="utf-8").splitlines():
        content, separator, comment = line.partition("#")
        match = POOL_KEY.search(content)
        if separator and match:
            # Retain the pair and fee tier, leaving deployment/review notes out of the display name.
            fee_name = re.match(r"(.+?\d+(?:\.\d+)?%)(?:\s|$)", comment.strip())
            add(match.group(), fee_name[1] if fee_name else comment)
    alerts = live / "alerts.log"
    if alerts.exists():
        with alerts.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(row, dict) and row.get("kind") == "pool_added":
                    add(row.get("pool"), row.get("name"))
    try:
        status = json.loads((live / "status.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        status = {}
    except (ValueError, UnicodeError):
        print("警告：status.json 格式错误，名称使用其他来源", file=sys.stderr)
        status = {}
    if isinstance(status, dict):
        rotation = status.get("rotation")
        satellite = rotation.get("satellite") if isinstance(rotation, dict) else None
        pools = satellite.get("pools") if isinstance(satellite, dict) else None
        if isinstance(pools, dict):
            entries = pools.items()
        elif isinstance(pools, list):
            entries = ((row.get("pool"), row) for row in pools if isinstance(row, dict))
        else:
            entries = ()
        for pool, row in entries:
            if isinstance(row, dict):
                add(pool, row.get("pair"))
        slots = status.get("slots") or {}
        entries = slots.values() if isinstance(slots, dict) else slots if isinstance(slots, list) else ()
        for row in entries:
            if isinstance(row, dict):
                add(row.get("active_pool"), row.get("pair"))
    return names


def atomic_json(path: Path, value) -> None:
    """Publish a complete UTF-8 JSON file with a same-filesystem rename."""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, default=str, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def prune_exports(out: Path, keep: int) -> None:
    """Group strictly dated books/names files by UTC day; never delete other files or directories."""
    if keep < 1:
        raise ValueError("keep 必须至少为 1")
    groups = {}
    for path in out.iterdir():
        match = EXPORT_FILE.fullmatch(path.name)
        if match and path.is_file():
            try:
                date.fromisoformat(match[1])
            except ValueError:
                continue
            groups.setdefault(match[1], []).append(path)
    for day in sorted(groups, reverse=True)[keep:]:
        for path in groups[day]:
            path.unlink()


def run_export(lpbot: Path, live: Path, out: Path, keep: int = 7) -> dict:
    lpbot, live, out = (Path(path).resolve() for path in (lpbot, live, out))
    if keep < 1:
        raise ValueError("keep 必须至少为 1")
    if out.is_relative_to(live) or out.is_relative_to(lpbot):
        raise ValueError("输出目录不得位于 live state 或 lpbot 源码目录内")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out, prefix=".export-books-") as work:
        snapshot = Path(work) / "state"
        snapshot_live(live, snapshot)
        names = load_names(lpbot, live)
        with replay_engine(lpbot, snapshot) as (engine, window_stats):
            rows = export_rows(engine, window_stats)
        day = datetime.now(UTC).date().isoformat()
        books_path, names_path = out / f"books_{day}.json", out / f"names_{day}.json"
        atomic_json(names_path, names)
        atomic_json(books_path, rows)
    prune_exports(out, keep)
    return {"date": day, "books": len(rows), "names": len(names),
            "books_file": str(books_path), "names_file": str(names_path)}


def positive_int(value):
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("必须至少为 1")
    return parsed


def parser():
    cli = argparse.ArgumentParser(description="从只读一致性快照离线导出逐池累计数据；只向 --out 写入")
    cli.add_argument("--lpbot", type=Path, required=True, help="lpbot 仓库根目录（读取 src 和 config）")
    cli.add_argument("--live-state", type=Path, required=True, help="只读的 paper_state 目录")
    cli.add_argument("--out", type=Path, required=True, help="每日 JSON 与临时快照的输出目录")
    cli.add_argument("--keep", type=positive_int, default=7, help="保留最新 UTC 日期组数（默认 7）")
    return cli


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        result = run_export(args.lpbot, args.live_state, args.out, args.keep)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"逐池导出失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
