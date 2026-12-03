"""Offline FLASH measurement on one SQLite .backup and disposable state clones.

Run `freeze` once, then `run --variant null|history|current|master`.
For master, use PYTHONPATH=.flash/master/src with the same script/interpreter.
First extract `git archive d500f86 src fixtures/m1/pools` into .flash/master;
the archived sigma seeds must accompany the independent baseline source.
Only accounting.flash_fees_since differs between the three candidate runs.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

import yaml

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / ".flash"


def offline_audit(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}:
        raise PermissionError("FLASH forbids network access")
    if event == "subprocess.Popen" and Path(str(args[0])).name == "security":
        raise PermissionError("FLASH forbids Keychain access")


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def write(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n")


def canonical(value):
    if isinstance(value, dict):
        items = [(canonical(k), canonical(v)) for k, v in value.items()]
        return ["dict", sorted(items, key=lambda item: json.dumps(item[0], default=str))]
    if isinstance(value, (list, tuple)):
        return [type(value).__name__, [canonical(v) for v in value]]
    return value


def digest(value):
    return hashlib.sha256(json.dumps(canonical(value), default=str, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def freeze():
    live = ROOT.parent / "m4/paper_state"
    target = PRIVATE / "source"
    target.mkdir(parents=True, exist_ok=False)
    # Freeze the saved time and complete journal prefix before copying snapshots and backing up the database.
    shutil.copy2(live / "runner_state.json", target / "runner_state.json")
    state = json.loads((target / "runner_state.json").read_text())
    lines = (live / "journal.jsonl").read_bytes().splitlines(keepends=True)
    partial = bool(lines and not lines[-1].endswith(b"\n"))
    complete = [line for line in lines if line.endswith(b"\n")]
    kept = [line for line in complete if json.loads(line)["t"] <= state["engine_now"]]
    (target / "journal.jsonl").write_bytes(b"".join(kept))
    shutil.copytree(live / "snapshots", target / "snapshots")
    # sqlite3 opens the live URI read-only; only the destination receives writes, including WAL contents.
    destination = str(target / "lpbot.sqlite").replace("'", "''")
    # Pin a read snapshot so the live writer cannot make a multi-GB backup restart repeatedly.
    subprocess.run(["sqlite3", "-bail", (live / "lpbot.sqlite").as_uri() + "?mode=ro"],
                   input=f"BEGIN;\nSELECT count(*) FROM sqlite_schema;\n.backup '{destination}'\nROLLBACK;\n",
                   text=True, capture_output=True, check=True, timeout=120)
    barrier = live / "owner_requests/initial_barrier.json"
    if barrier.exists():
        (target / "owner_requests").mkdir()
        shutil.copy2(barrier, target / "owner_requests/initial_barrier.json")
    shutil.copytree(ROOT / "config", PRIVATE / "config-base")
    metadata = {"frozen_at": utc(int(time.time())), "current_since": utc(int(time.time())),
                "start_ts": state["start_ts"], "engine_now": state["engine_now"],
                "journal_lines": len(kept), "partial_tail_dropped": partial,
                "journal_lines_after_cutoff_dropped": len(complete) - len(kept),
                "sqlite_bytes": (target / "lpbot.sqlite").stat().st_size,
                "files_sha256": {name: hashlib.sha256((target / name).read_bytes()).hexdigest()
                                 for name in ("runner_state.json", "journal.jsonl")}}
    write(PRIVATE / "source.json", metadata)
    print(json.dumps(metadata), flush=True)


def run(variant):
    import lpbot
    from lpbot.accounting.replay import FlashEvent
    from lpbot.ops import runner as module
    from lpbot.paper.engine import SWITCH_RULE, WEEK
    from lpbot.paper.ledger import window_stats
    from lpbot.paper.weekly import week_start_of

    metadata = json.loads((PRIVATE / "source.json").read_text())
    folder = PRIVATE / "runs" / variant
    folder.mkdir(parents=True, exist_ok=False)
    state, cfg = folder / "state", folder / "config"
    subprocess.run(["cp", "-cR", str(PRIVATE / "source"), str(state)], check=True)
    shutil.copytree(PRIVATE / "config-base", cfg)
    strategy = yaml.safe_load((cfg / "strategy.yaml").read_text())
    since = {"null": None, "history": utc(metadata["start_ts"]),
             "current": metadata["current_since"], "master": None}[variant]
    if variant == "master":
        strategy.pop("accounting", None)
    else:
        strategy["accounting"] = {"flash_fees_since": since}
    (cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy))
    if variant == "current":
        assert datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp() > metadata["engine_now"]
    flash = defaultdict(lambda: [0, 0, 0.0, 0])
    active_flash = defaultdict(float)
    weekly = []
    targets = []
    original = module.PaperEngine

    class MeasurementEngine(original):
        def _apply_event(self, pool, ev):
            if not isinstance(ev, FlashEvent):
                return super()._apply_event(pool, ev)
            before = {key: (book.fees_raw0, book.fees_raw1, book.fees_usd)
                      for key, book in self.ledger.books.items() if key.pool == pool}
            super()._apply_event(pool, ev)
            for key, (f0, f1, usd) in before.items():
                book = self.ledger.books[key]
                row = flash[key]
                row[0] += book.fees_raw0 - f0
                row[1] += book.fees_raw1 - f1
                row[2] += book.fees_usd - usd
                row[3] += (book.fees_raw0, book.fees_raw1) != (f0, f1)
                if key.arm == "primary" and getattr(self, "_active", {}).get(key.slot) == pool:
                    active_flash[(key.slot, key.scale)] += book.fees_usd - usd

        def _on_week(self, t):
            # These are the exact two completed weeks and the actual risk-scale primary books used by _on_week.
            w1 = week_start_of(t)
            w0, w00 = w1 - WEEK, w1 - 2 * WEEK
            main = self.slot_by_name["main"]
            if "main" not in self.rotation and len(self.members["main"]) >= 2 and not self._slot_blocked("main", t):
                scores = {}
                for pool in self.members["main"]:
                    book = self._book("main", pool, "primary", self.risk_scale)
                    scores[pool] = [None if book is None or not book.marks or book.marks[0].ts > a
                                    else window_stats(book.mark_at(a), book.mark_at(b))["net_pct"]
                                    for a, b in ((w00, w0), (w0, w1))]
                weekly.append({"ts": t, "active": self._active[main.name], "scores": scores})
            return super()._on_week(t)

        def run_until(self, t):
            super().run_until(t)
            runner.engine = self
            value = runner.live_target()
            if not targets or targets[-1]["value"] != value:
                targets.append({"at": t, "value": value})

    module.PaperEngine = MeasurementEngine
    runner = module.PaperRunner(state, cfg_dir=cfg, clock=lambda: metadata["engine_now"])
    began = time.monotonic()
    try:
        eng = runner.build_engine(until=metadata["engine_now"])
        runner.engine = eng
        assert eng.now == metadata["engine_now"]
        summaries = []
        for key, book in eng.ledger.books.items():
            if key.arm != "primary":
                continue
            ctx = eng.ctx[key.pool]
            mark = eng.book_mark(key)
            summaries.append({"key": list(key), "pool_name": f"{ctx.meta.token0.symbol}/{ctx.meta.token1.symbol}",
                "capital": book.capital, "flash": flash[key], "fees_usd": book.fees_usd,
                "mark": None if mark is None else asdict(mark),
                "window": eng.window(key, eng.start_ts, eng.now),
                "counts": {k: getattr(book, k) for k in ("n_open", "n_remint", "n_exit", "n_rejected")}})
        main_decisions = [d for d in eng.decisions if d["key"][0] == "main"]
        main_entries = [(e.ts, list(e.key), e.kind, e.data) for e in eng.ledger.entries if e.key.slot == "main"]
        result = {"variant": variant, "lpbot_file": lpbot.__file__, "since": since,
            "seconds": time.monotonic() - began, "start_ts": eng.start_ts, "now": eng.now,
            "n_events": eng.n_events, "fingerprint": digest(eng.fingerprint()),
            "swap_log_hash": digest(eng.swap_log),
            "virtual_hash": digest({pool: {pid: asdict(v) for pid, v in ctx.rp._virtual.items()}
                                    for pool, ctx in eng.ctx.items()}),
            "books": summaries, "weekly_rule": SWITCH_RULE, "main_weekly_scores": weekly,
            "active_flash_usd": {"|".join(key): value for key, value in active_flash.items()},
            "main_management_enabled": bool(eng._management and eng._management.enabled("main")),
            "main_rotation_enabled": "main" in eng.rotation,
            "main_decisions": main_decisions, "main_decisions_hash": digest(main_decisions),
            "main_entries": main_entries, "main_switches": [r for r in eng.slot_active_history if r["slot"] == "main"],
            "target_trace": targets, "live_target": runner.live_target(),
            "slot_windows": {slot.name: {scale: eng.slot_window(slot.name, "primary", scale, eng.start_ts, eng.now)
                                        for scale in eng.scales} for slot in eng.slots},
            "management_diagnostics": list(eng.management_stats.samples),
            "management_counts": dict(eng.management_stats.counts),
            "decision_hash": digest(eng.decisions), "decision_outcomes": dict(Counter(d.get("outcome", d["action"]) for d in eng.decisions))}
        write(folder / "result.json", result)
        print(json.dumps({k: result[k] for k in ("variant", "seconds", "n_events", "fingerprint", "main_decisions_hash")}), flush=True)
    finally:
        runner.close()
        module.PaperEngine = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "run"))
    parser.add_argument("--variant", choices=("master", "null", "history", "current"))
    args = parser.parse_args()
    sys.addaudithook(offline_audit)
    if args.action == "freeze":
        freeze()
    else:
        if args.variant is None:
            parser.error("run requires --variant")
        run(args.variant)


if __name__ == "__main__":
    main()
