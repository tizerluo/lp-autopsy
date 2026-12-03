"""PAYBACK offline evidence on an already frozen local state copy.

Derived from wide_replay.py; all six arms/scales and every money/risk/target
field are retained. Never opens production state. Inputs must live in this
worktree; outputs must be new directories below tmp/payback. The caller freezes
state with VACUUM INTO and archives the complete baseline including fixtures.
Target history is reconstructed at effective replay boundaries; original wall
clocks and unjournaled runner cadence were never stored.
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from contextlib import contextmanager, nullcontext
from copy import copy, deepcopy
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from enum import Enum
import hashlib
import json
import math
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import traceback


ROOT = Path(__file__).resolve().parents[1]
AREA = ROOT / "tmp" / "payback"
ALL_ARMS = ("primary", "k0.5", "k2", "strict", "k6", "k10")
TIMERS = ("sample", "depth", "mark", "kill", "calendar", "management", "week", "rotate", "check")
SCALE_FIELDS = ("position", "in_range", "last_decision")
POLICY = {
    "arms": ALL_ARMS,
    "target_boundaries": "all original timers/run_until/journal advances and applications/owner applications/final",
    "target_clock": "wall and engine_now are effective replay boundary timestamps",
    "status_projection": "remove only slots[*].scales[*].position/in_range/last_decision; slot fields unchanged",
    "fingerprint_projection": "none; all arms, marks, ledger, decisions, risk and management buffers compare exactly",
    "config_projection": "none; both packages receive byte-identical isolated configuration",
    "passive_archive": "candidate fallback_trails warms before activation; its complete buffers are separately disclosed and never removed from the engine fingerprint comparison",
    "oor_method": "exact pool-event/action/timer intervals of ACTIVE main primary book; remint id changes terminate episodes",
    "limitations": [
        "Original live wall clocks and unjournaled runner cadence cannot be reconstructed.",
        "Replay wall includes instrumentation; instrumentation seconds are disclosed separately.",
        "Research is full financial simulation with isolated configs, not a production setting recommendation.",
    ],
}


def plain(value):
    """Lossless deterministic JSON projection, including tuple-keyed fingerprints."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Enum):
        return plain(value.value)
    if isinstance(value, dict):
        return {(key if isinstance(key, str) else repr(key)): plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, deque)):
        return [plain(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((plain(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, float) and not math.isfinite(value):
        return {"nonfinite_float": repr(value)}
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    return value


def encoded(value):
    return (json.dumps(plain(value), sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode()


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value))


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def manifest(directory):
    out = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"frozen input must not contain symlinks: {path}")
        if path.is_file():
            out[str(path.relative_to(directory))] = {"bytes": path.stat().st_size, "sha256": file_hash(path)}
    return out


def local_path(value, *, area=False):
    path = Path(value).resolve()
    allowed = AREA if area else ROOT
    if not path.is_relative_to(allowed):
        raise ValueError(f"path must be under {allowed}: {path}")
    return path


def clone_tree(source, destination):
    # APFS clone avoids copying the entire immutable SQLite backup again.
    if sys.platform == "darwin":
        subprocess.run(["cp", "-cR", str(source), str(destination)], check=True)
    else:
        import shutil
        shutil.copytree(source, destination)


def all_fingerprint(fp):
    """No arm, money, control-state or retention projection is allowed."""
    return fp


def retention_buffers(fp):
    return {key: {name: value.get(name) for name in ("segments", "fees")}
            for key, value in fp.get("management", {}).get("trails", {}).items()}


def status_old_fields(status):
    result = deepcopy(status)
    for slot in result.get("slots", {}).values():
        for scale in slot.get("scales", {}).values():
            for name in SCALE_FIELDS:
                scale.pop(name, None)
    return result


def full_config(directory):
    import yaml
    return {path.name: yaml.safe_load(path.read_text()) for path in sorted(directory.glob("*.yaml"))}


class OutOfRangeIntervals:
    """Accumulate exact intervals, ending an episode at every replacement/exit.

    observe accepts the state AFTER an event/action at ts. Half-open intervals
    avoid double counting simultaneous events. A replacement at unchanged ticks
    still has a new position identity and terminates the prior episode.
    """
    def __init__(self, start, end):
        self.start, self.end = start, end
        self.current = {}
        self.intervals = []

    def observe(self, scale, ts, identity, outside):
        ts = max(self.start, min(self.end, ts))
        old = self.current.get(scale)
        if old is not None and (not outside or identity != old[0]):
            if ts > old[1]:
                self.intervals.append({"scale": scale, "position": old[0], "start": old[1], "end": ts})
            self.current.pop(scale, None)
        if outside and identity is not None and scale not in self.current and ts < self.end:
            self.current[scale] = (identity, ts)

    def finish(self):
        for scale, (identity, begin) in list(self.current.items()):
            if self.end > begin:
                self.intervals.append({"scale": scale, "position": identity, "start": begin, "end": self.end})
        self.current.clear()
        return {scale: {"total_s": sum(x["end"] - x["start"] for x in self.intervals if x["scale"] == scale),
                        "max_s": max((x["end"] - x["start"] for x in self.intervals if x["scale"] == scale), default=0)}
                for scale in ("dust", "k1000")}


def interval_state(engine, tracker, ts):
    if ts < tracker.start or ts > tracker.end:
        return
    from lpbot.paper.ledger import BookKey
    pool = engine._active.get("main")
    for scale in ("dust", "k1000"):
        book = engine.ledger.books.get(BookKey("main", pool, "primary", scale))
        pos = None if book is None else book.position
        outside = pos is not None and not pos.tick_lower <= engine.ctx[pool].rp.tick < pos.tick_upper
        tracker.observe(scale, ts, None if pos is None else book.pos_id, outside)


def exact_marks(engine, ts):
    from lpbot.paper.ledger import BookKey
    pool = engine._active.get("main")
    result = {}
    for scale in ("dust", "k1000"):
        key = BookKey("main", pool, "primary", scale)
        book = engine.ledger.books.get(key)
        if book is not None and book.state != "pending":
            mark = engine.ledger.valuation(book, engine.ctx[pool], ts, *engine.u_pair(pool, ts))
            result[scale] = (key, mark)
    return result


class ResearchWindow:
    """Endpoint accounting across real active-pool switches; no inserted marks."""
    def __init__(self, start, end):
        self.start, self.end = start, end
        self.oor = OutOfRangeIntervals(start, end)
        self.begin = None
        self.totals = {scale: {"net": 0., "total": 0., "fees": 0., "costs": 0., "hodl": 0.}
                       for scale in ("dust", "k1000")}
        self.remints = Counter()
        self.funding = {}
        self.start_evidence = None

    def prepare_prefix_start(self, engine):
        # now==start does not mean initial timers ran. Defer capture until
        # run_until drains them, so the actual first open/mark is included.
        if engine.now >= self.start and all(ts > self.start for ts in engine._timers.values()):
            self.start_at(engine)

    def start_at(self, engine):
        self.begin = exact_marks(engine, self.start)
        if self.start == engine.start_ts:
            for scale, (key, mark) in list(self.begin.items()):
                entry = next((entry for entry in engine.ledger.entries if entry.key == key and
                              entry.kind == "open" and entry.ts == self.start and entry.data.get("capital_usd", 0) > 0), None)
                if entry is not None:
                    self.funding_at(engine, self.start, entry, mark)
        interval_state(engine, self.oor, self.start)
        management = engine._management
        self.start_evidence = plain({"ts": self.start, "main_marks": self.begin,
            "risk": {"halted": engine.ks.halted, "kill_state": {key: value for key, value in vars(engine.ks).items()
                     if key not in ("k", "log")}, "active": dict(engine._active), "slot_offsets": dict(engine._slot_off),
                     "slot_lines": {} if management is None else management.lines}})

    def account_switch(self, engine, ts, apply):
        """Run the real switch and stitch exact old/new marks around it."""
        previous = engine._active.get("main")
        before = exact_marks(engine, ts)
        value = apply()
        if engine._active.get("main") != previous:
            from lpbot.paper.ledger import window_stats
            for scale, (key, first) in self.begin.items():
                stats = window_stats(first, before[scale][1])
                for field in self.totals[scale]:
                    self.totals[scale][field] += stats[field]
            self.begin = exact_marks(engine, ts)
            interval_state(engine, self.oor, ts)
        return value

    def funding_at(self, engine, ts, entry, mark=None):
        """Include actual funding-to-first-mark costs when no prior book exists."""
        scale, key = entry.key.scale, entry.key
        if self.begin is None or scale in self.funding or entry.kind != "open" or entry.data.get("capital_usd", 0) <= 0:
            return
        if scale in self.begin and not (self.start == engine.start_ts == ts):
            return
        book = engine.ledger.books[key]
        mark = book.mark_at(ts) if mark is None else mark
        if mark is None or mark.ts != ts:
            raise AssertionError("funding has no exact recorded initial mark")
        principal = entry.data["capital_usd"]
        row = self.totals[scale]
        row["net"] += mark.equity - mark.hodl
        row["total"] += mark.equity - principal
        row["fees"] += mark.fees
        row["costs"] += mark.costs
        row["hodl"] += mark.hodl - principal
        self.begin[scale] = (key, mark)
        self.funding[scale] = {"ts": ts, "principal_usd": principal, "recorded_mark": mark,
                               "basis": "actual first successful primary open capital_usd to recorded initial mark"}

    def close_segment(self, engine, ts):
        from lpbot.paper.ledger import window_stats
        end = exact_marks(engine, ts)
        if self.begin is None:
            return
        for scale, (key, first) in self.begin.items():
            if scale not in end or end[scale][0] != key:
                raise AssertionError("active pool changed without segment boundary")
            stats = window_stats(first, end[scale][1])
            for field in self.totals[scale]:
                self.totals[scale][field] += stats[field]

    def finish(self, engine):
        self.close_segment(engine, self.end)
        oor = self.oor.finish()
        for scale, row in self.totals.items():
            costs = sum(c for ts, c in engine.switch_costs.get(("main", "primary", scale), [])
                        if self.start < ts <= self.end)
            row.update(net=row["net"] - costs, total=row["total"] - costs, costs=row["costs"] + costs,
                       remints=self.remints[scale], oor_total_s=oor[scale]["total_s"], oor_max_s=oor[scale]["max_s"])
        return self.totals


def reconcile_research_money(engine, window, actual, tolerance=1e-9):
    """Independent slot_window bridge, including observed initial funding costs."""
    result = {"pass": True, "tolerance_usd": tolerance, "max_abs_difference_usd": 0., "scales": {}}
    for scale in ("dust", "k1000"):
        reference = engine.slot_window("main", "primary", scale, window.start, window.end)
        if reference is None:
            raise AssertionError(f"missing independent slot_window for {scale}")
        adjustment = dict.fromkeys(("net", "total", "fees", "costs", "hodl"), 0.)
        funding = window.funding.get(scale)
        if funding is not None:
            mark, principal = funding["recorded_mark"], funding["principal_usd"]
            adjustment.update(net=mark.equity - mark.hodl, total=mark.equity - principal,
                fees=mark.fees, costs=mark.costs, hodl=mark.hodl - principal)
        expected = {field: reference[field] + adjustment[field] for field in adjustment}
        differences = {field: abs(actual[scale][field] - expected[field]) for field in expected}
        maximum = max(differences.values())
        result["max_abs_difference_usd"] = max(result["max_abs_difference_usd"], maximum)
        passed = all(math.isfinite(value) and value <= tolerance for value in differences.values())
        result["pass"] = result["pass"] and passed
        result["scales"][scale] = {"pass": passed, "slot_window": {field: reference[field] for field in expected},
            "initial_funding_adjustment": adjustment, "expected": expected,
            "actual": {field: actual[scale][field] for field in expected}, "abs_differences": differences}
    return result


def preserve_global_lifecycle(engine, slot):
    """Research-only: preserve an old global slot's passive warm-up lifecycle.

    Moving global management since earlier for hypothetical main management
    requires an explicit original since on satellite. That override alone would
    classify satellite as deferred and trigger a new takeover. Restore only its
    original non-deferred lifecycle; its own actual activation remains intact.
    """
    manager = engine._management
    if manager is None or slot not in manager.config or not manager.enabled(slot):
        raise ValueError(f"cannot preserve missing management slot {slot}")
    manager.deferred.discard(slot)
    manager.next_check[slot] = engine.start_ts
    engine._timers["management"] = min(manager.next_check.values())


def clone_engine(engine):
    """Fork complete simulation state, sharing only the read-only StoreSource.

    PaperEngine queries events by its own cursor each advance; StoreSource holds
    no consuming iterator. Its database/price/snapshot caches are read-only
    market inputs. Financial books, virtual positions, risk, timers, histories,
    management archives and internal aliases must remain separate per variant.
    """
    copied = deepcopy(engine, {id(engine.source): engine.source})
    if digest_bytes(encoded(engine.fingerprint())) != digest_bytes(encoded(copied.fingerprint())):
        raise AssertionError("fork changed full engine fingerprint")
    for name in ("ledger", "ctx", "ks", "_timers", "decisions", "_management"):
        if getattr(engine, name, None) is not None and getattr(copied, name) is getattr(engine, name):
            raise AssertionError(f"fork did not isolate {name}")
    if copied.source is not engine.source:
        raise AssertionError("fork copied the SQLite source")
    if copied._management is not None and copied._management.engine is not copied:
        raise AssertionError("fork management points to another engine")
    for key, book in copied.ledger.books.items():
        if book is engine.ledger.books[key]:
            raise AssertionError("fork shared a financial book")
    return copied


def replay_tail(runner, engine, journal, fork, end, module):
    """Same original journal ordering/application rules after a completed prefix."""
    seeded_ids = set(getattr(engine, "_owner_request_ids", set()))
    owner_seen = {}
    for row in journal:
        if row["t"] <= fork and row.get("kind") == "owner":
            previous = owner_seen.get(row["id"])
            if previous is not None and not module.owner_ops.same_request(previous, row):
                raise ValueError("conflicting owner request id in prefix journal")
            owner_seen.setdefault(row["id"], row)
    if not set(owner_seen).issubset(seeded_ids):
        raise AssertionError("cloned prefix lost committed owner request IDs")
    for row in journal:
        if row["t"] <= fork:
            continue
        module.advance_with_daily(engine, row["t"])
        if row.get("kind") == "owner":
            previous = owner_seen.get(row["id"])
            if previous is not None:
                if not module.owner_ops.same_request(previous, row):
                    raise ValueError("conflicting owner request id in journal")
                continue
            if row["outcome"] == "applied":
                module.owner_ops.apply_owner(engine, row)
            elif row["outcome"] != "rejected":
                raise ValueError("unknown owner journal outcome")
            owner_seen[row["id"]] = row
        elif row.get("kind") == "add_pool":
            engine.add_pool(row["pool"], row["slot"], row["t"], sigma_seed=row.get("sigma"))
        elif row.get("kind") == "retire_pool":
            engine.retire_pool(row["pool"], row["t"])
        elif row.get("kind") == "extend_cov":
            from lpbot.types import TickInfo
            engine.extend_coverage(row["pool"], row["block"], {int(w): v for w, v in row["bitmap"].items()},
                                   {int(t): TickInfo(**v) for t, v in row["ticks"].items()})
        else:
            runner._apply_obs(engine, row["pool"], row["t"], row["fields"])
    if end > engine.now:
        module.advance_with_daily(engine, end)
    if owner_seen or seeded_ids:
        engine._owner_request_ids = seeded_ids | set(owner_seen)


def offline_guard():
    def forbidden(*args, **kwargs):
        raise RuntimeError("PAYBACK offline replay: network/RPC access forbidden")
    # Guard DNS as well as TCP, including connect_ex users.
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden
    socket.create_connection = forbidden
    socket.getaddrinfo = forbidden
    return forbidden


@contextmanager
def deadline(seconds):
    def expired(signum, frame):
        raise TimeoutError(f"PAYBACK replay exceeded {seconds:g} seconds; stop and report")
    old = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


class Streams:
    def __init__(self, output):
        self.output = output
        self.handles = {}
        self.hashes = {}
        self.counts = Counter()
        self.seconds = 0.0

    def append(self, name, value):
        started = time.perf_counter()
        data = encoded(value)
        if name not in self.handles:
            self.handles[name] = (self.output / f"{name}.jsonl").open("wb")
            self.hashes[name] = hashlib.sha256()
        self.handles[name].write(data)
        self.hashes[name].update(data)
        self.counts[name] += 1
        self.seconds += time.perf_counter() - started

    def close(self):
        for handle in self.handles.values():
            handle.close()


def percentile_summary(rows):
    values = sorted(row["seconds"] for row in rows)
    if not values:
        return {"count": 0}
    def at(q):
        return values[min(len(values) - 1, math.ceil(q * len(values)) - 1)]
    return {"count": len(values), "total_s": sum(values), "min_s": values[0],
            "median_s": at(.5), "p95_s": at(.95), "max_s": values[-1]}


def demo_outer_hook(original, current, streams, start, counts):
    """Audit every actual main/primary check, including pre-management KS blocks."""
    def checked(engine, book, ctx, ts, *a, **kw):
        if ts < start or book.key.slot != "main" or book.key.arm != "primary":
            return original(engine, book, ctx, ts, *a, **kw)
        before_decisions = len(engine.decisions)
        before_receipts = current.get("demo_manager_receipts", 0)
        value = original(engine, book, ctx, ts, *a, **kw)
        receipts = current.get("demo_manager_receipts", 0) - before_receipts
        direct = []
        if receipts == 0:
            direct = [row for row in engine.decisions[before_decisions:]
                      if tuple(row.get("key", ())) == tuple(book.key)]
            for row in direct:
                streams.append("main-checkpoints", {**row,
                    "active_pool": engine._active.get("main"), "is_active": book.key.pool == engine._active.get("main"),
                    "source": "engine_direct", "payback": None, "payback_evaluated": False})
        counts["outer_checks"] += 1
        counts["management_receipts"] += receipts
        counts["direct_receipts"] += len(direct)
        missing = receipts + len(direct) == 0
        counts["missing_receipts"] += int(missing)
        streams.append("main-check-audit", {"ts": ts, "key": tuple(book.key),
            "active_pool": engine._active.get("main"), "is_active": book.key.pool == engine._active.get("main"),
            "management_receipts": receipts, "direct_receipts": len(direct), "missing": missing})
        return value
    return checked


def worker(args):
    sys.dont_write_bytecode = True
    source = local_path(args.source, area=True)
    package = local_path(args.package_root)
    config_input = local_path(args.cfg_dir)
    output = local_path(args.output, area=True)
    if output.exists() or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("output must be a NEW directory separate from the frozen source")
    for required in ("lpbot.sqlite", "runner_state.json", "journal.jsonl", "snapshots"):
        if not (source / required).exists():
            raise ValueError(f"incomplete frozen source: missing {required}")
    source_before = manifest(source)
    output.mkdir(parents=True)
    write_json(output / "source-manifest.json", source_before)
    write_json(output / "config-manifest.json", manifest(config_input))
    write_json(output / "full-config.json", full_config(config_input))
    clone_tree(source, output / "state")
    clone_tree(config_input, output / "config")
    state_dir, cfg_dir = output / "state", output / "config"
    saved = json.loads((state_dir / "runner_state.json").read_text())
    frozen_end = int(saved["engine_now"])
    end = frozen_end if args.until is None else min(frozen_end, args.until)
    period_start = None if args.period_start is None else max(args.period_start, int(saved["start_ts"]))
    if period_start is not None and period_start >= end:
        raise ValueError("research interval has no available history")
    journal = [json.loads(line) for line in (state_dir / "journal.jsonl").read_text().splitlines() if line.strip()]
    if any(row["t"] > frozen_end for row in journal):
        raise ValueError("freeze must trim the journal to runner_state.engine_now before either worker starts")
    if args.until is not None:
        journal = [row for row in journal if row["t"] <= end]
        (state_dir / "journal.jsonl").write_bytes(b"".join(encoded(row) for row in journal))
        saved["engine_now"] = end
        write_json(state_dir / "runner_state.json", saved)
    write_json(output / "journal-order.json", journal)
    weekly_before = manifest(state_dir / "weekly") if (state_dir / "weekly").exists() else {}
    write_json(output / "weekly-files-before.json", weekly_before)

    offline = offline_guard()
    sys.path.insert(0, str(package / "src"))
    from lpbot import config as config_module
    from lpbot.ops import runner as module
    from lpbot.paper import engine as engine_module
    from lpbot.paper import weekly
    from lpbot.paper.management import PositionManagement
    from lpbot.ops.lifetime import lifetime
    import lpbot

    if not Path(lpbot.__file__).resolve().is_relative_to(package / "src"):
        raise RuntimeError(f"wrong package imported: {lpbot.__file__}")
    # Constructor fixture seeds are part of replay inputs, even with an explicit cfg_dir.
    seeds = engine_module.m1_sigma_fallback(config_module.FIXTURES_DIR)
    if not seeds:
        raise ValueError("missing baseline/candidate fixtures/m1/pools sigma seeds")
    write_json(output / "sigma-seeds.json", seeds)
    write_json(output / "package-manifest.json", {
        "root": package, "imported": lpbot.__file__,
        "python_files": {str(path.relative_to(package)): file_hash(path)
                         for path in sorted((package / "src" / "lpbot").rglob("*.py"))},
    })

    streams = Streams(output)
    runner = None
    current = {"engine": None, "rotate_t": None, "rotate_slot": None, "in_replay": True}
    timings = []
    startup_alerts = []
    artifacts = {}
    demo_counts = Counter()
    started = time.perf_counter()
    last_progress = started
    research = None if period_start is None else ResearchWindow(period_start, end)
    latest_target = None

    def target_at(engine, ts):
        # book_mark() reads self.now internally. Copying the engine header makes
        # the read causal at ts without changing the actual replay's clock.
        view_engine = copy(engine)
        view_engine.now = int(ts)
        view = object.__new__(module.PaperRunner)
        view.engine = view_engine
        view.clock = lambda: ts
        return view.live_target()

    def risk_at(engine):
        ks = engine.ks
        management = getattr(engine, "_management", None)
        return {"halted": ks.halted, "kill_state": {key: value for key, value in vars(ks).items()
                  if key not in ("k", "log")}, "active": dict(engine._active), "slot_offsets": dict(engine._slot_off),
                "slot_lines": {} if management is None else management.lines}

    def boundary(engine, ts, kind, **detail):
        nonlocal last_progress, latest_target
        stamp = time.perf_counter()
        previous_overhead = streams.seconds
        if research is not None:
            interval_state(engine, research.oor, ts)
        if not args.light_trace or args.demo_from is not None:
            row = {"ts": int(ts), "boundary": kind, **detail, "target": target_at(engine, ts), "risk": risk_at(engine)}
            if not args.light_trace:
                streams.append("target-history", row)
            if args.demo_from is not None and ts >= args.demo_from:
                canonical = {key: value for key, value in row["target"].items() if key not in ("wall", "engine_now")}
                if canonical != latest_target:
                    streams.append("target-transitions", row)
                    latest_target = deepcopy(canonical)
        # Include valuation/projection time in the disclosed instrumentation cost.
        streams.seconds = previous_overhead + time.perf_counter() - stamp
        if stamp - last_progress >= 30:
            print(json.dumps({"phase": "replay", "elapsed_s": stamp - started, "engine_boundary": ts,
                              "events": engine.n_events}), flush=True)
            last_progress = stamp

    base_engine = module.PaperEngine

    class TracedEngine(base_engine):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            if args.preserve_satellite_lifecycle:
                preserve_global_lifecycle(self, "satellite")
            current["engine"] = self

        def run_until(self, ts):
            before_events, before = self.n_events, self.now
            tick = time.perf_counter()
            if research is not None and research.begin is None and before <= research.start <= ts:
                super().run_until(research.start)
                research.start_at(self)
            super().run_until(ts)
            seconds = time.perf_counter() - tick
            if current["in_replay"]:
                timings.append({"from": before, "to": int(ts), "events": self.n_events - before_events,
                                "seconds": seconds})
            boundary(self, self.now, "run_until", requested=int(ts))

    # Hook the original handlers rather than duplicate run_until's event ordering.
    for timer in TIMERS:
        name = f"_on_{timer}"
        original = getattr(base_engine, name)
        def timer_hook(self, ts, _original=original, _timer=timer):
            if _timer == "rotate":
                current["rotate_t"] = ts
            result = _original(self, ts)
            boundary(self, ts, "timer", timer=_timer)
            return result
        setattr(TracedEngine, name, timer_hook)

    for method_name in ("add_pool", "retire_pool", "extend_coverage", "set_external_observations"):
        original = getattr(base_engine, method_name)
        def application_hook(self, *a, _original=original, _name=method_name, **kw):
            result = _original(self, *a, **kw)
            # coverage's second argument is a block, not a timestamp.
            ts = self.now if _name == "extend_coverage" else a[2] if _name == "add_pool" else a[1]
            boundary(self, ts, "journal_application", method=_name, pool=a[0])
            return result
        setattr(TracedEngine, method_name, application_hook)

    original_apply_event = base_engine._apply_event
    def apply_event(self, pool, event):
        value = original_apply_event(self, pool, event)
        if research is not None and pool == getattr(self, "_active", {}).get("main"):
            interval_state(self, research.oor, event.ts)
        return value
    TracedEngine._apply_event = apply_event

    original_switch = base_engine.switch_slot
    def switch_slot(self, slot, pool, ts, reason):
        tracking = research is not None and research.begin is not None and research.start < ts <= research.end and slot == "main"
        if tracking:
            return research.account_switch(self, ts, lambda: original_switch(self, slot, pool, ts, reason))
        return original_switch(self, slot, pool, ts, reason)
    TracedEngine.switch_slot = switch_slot

    from lpbot.paper.ledger import Ledger
    for action_name in (("deploy", "exit", "open_wallet") if research is not None else ("deploy", "exit")):
        original = getattr(Ledger, action_name)
        def ledger_action(self, book, ctx, ts, *a, _original=original, **kw):
            before_remints = book.n_remint
            result = _original(self, book, ctx, ts, *a, **kw)
            engine = current["engine"]
            if research is not None and engine is not None and book.key.slot == "main" and book.key.arm == "primary" and book.key.pool == engine._active.get("main"):
                if research.start < ts <= research.end:
                    research.remints[book.key.scale] += book.n_remint - before_remints
                if research.start <= ts <= research.end and result is not None and result.kind == "open":
                    research.funding_at(engine, ts, result)
                interval_state(engine, research.oor, ts)
            return result
        setattr(Ledger, action_name, ledger_action)

    original_scores = base_engine._rotation_scores
    def scores(self, slot, ts):
        value = original_scores(self, slot, ts)
        current["rotate_slot"] = slot
        if not args.light_trace:
            streams.append("rotation-scores", {"ts": ts, "slot": slot, "scores": value})
        return value
    TracedEngine._rotation_scores = scores
    original_decision = engine_module.rotation_decision
    def rotation_decision(*a, **kw):
        value = original_decision(*a, **kw)
        if not args.light_trace:
            streams.append("rotation-evaluations", {"ts": current["rotate_t"], "slot": current["rotate_slot"],
                                                    "args": a, "kwargs": kw, "result": value})
        return value
    engine_module.rotation_decision = rotation_decision

    original_record = PositionManagement.record
    def management_record(self, kind, ts, **kw):
        value = original_record(self, kind, ts, **kw)
        key = kw.get("key")
        if not args.light_trace:
            streams.append("management-events", {"kind": kind, "ts": ts, **kw})
        return value
    PositionManagement.record = management_record
    original_management_decision = PositionManagement._decision
    def management_decision(self, book, ts, action, trigger, outcome=None, **detail):
        if args.demo_from is not None and ts >= args.demo_from and book.key.slot == "main" and book.key.arm == "primary":
            current["demo_manager_receipts"] = current.get("demo_manager_receipts", 0) + 1
            streams.append("main-checkpoints", {"ts": ts, "key": tuple(book.key),
                "active_pool": self.engine._active.get("main"),
                "is_active": book.key.pool == self.engine._active.get("main"), "action": action,
                "source": "management", "trigger": trigger, "outcome": outcome, "payback": detail.get("payback"),
                "payback_evaluated": detail.get("payback") is not None, **detail})
        return original_management_decision(self, book, ts, action, trigger, outcome, **detail)
    PositionManagement._decision = management_decision
    if args.demo_from is not None:
        TracedEngine._decide_and_act = demo_outer_hook(base_engine._decide_and_act, current, streams, args.demo_from, demo_counts)

    original_owner = module.owner_ops.apply_owner
    def apply_owner(engine, record):
        value = original_owner(engine, record)
        boundary(engine, record["t"], "owner_application", request_id=record["id"])
        return value
    module.owner_ops.apply_owner = apply_owner
    original_advance = module.advance_with_daily
    def advance(engine, ts):
        value = original_advance(engine, ts)
        boundary(engine, ts, "journal_advance")
        return value
    module.advance_with_daily = advance
    module.PaperEngine = TracedEngine

    def artifact(name, value, *, text=False, comparable=True):
        path = output / name
        data = value.encode() if text else encoded(value)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if comparable:
            artifacts[name] = {"sha256": digest_bytes(data), "bytes": len(data)}

    summary = {"outcome": "running", "policy": POLICY, "cutoff": end, "source": source,
               "imported_package": lpbot.__file__, "limit_s": args.max_seconds,
               "source_manifest_sha256": digest_bytes(encoded(source_before)),
               "requested_period_start": args.period_start, "effective_period_start": period_start,
               "journal_rows": len(journal), "pending_owner_files": sorted(
                   path.name for path in (state_dir / "owner_requests" / "pending").glob("*.json"))}
    try:
        with (nullcontext() if args.threshold_grid else deadline(args.max_seconds)):
            runner = module.PaperRunner(state_dir, cfg_dir=cfg_dir, clock=lambda: end,
                                        rpc_factory=offline, hyper_rpc_factory=offline)
            def alert(kind, **data):
                row = {"ts": end, "iso": module._iso(end), "kind": kind, **data}
                startup_alerts.append(row)
                runner.alerts_tail.append(row)
                return row
            runner._alert = alert
            replay_started = time.perf_counter()
            if args.threshold_grid:
                import gc
                import yaml
                # Original build_engine preloads snapshots/metas from the FULL journal.
                # Keep that same read-only catalogue before causal prefix filtering.
                runner._open()
                fork = max(period_start - 1, int(saved["start_ts"]))
                prefix_rows = [row for row in journal if row["t"] <= fork]
                initial_prefix = next((row.get("initial_journal_prefix", 0) for row in journal
                                       if row.get("kind") == "owner"), 0)
                if initial_prefix and not any(row.get("kind") == "owner" for row in prefix_rows):
                    raise ValueError("research fork precedes a nonzero owner initial barrier; preserve its metadata before retry")
                (state_dir / "journal.jsonl").write_bytes(b"".join(encoded(row) for row in prefix_rows))
                with deadline(args.max_seconds):
                    prefix_engine = runner.build_engine(until=fork)
                (state_dir / "journal.jsonl").write_bytes(b"".join(encoded(row) for row in journal))
                prefix_wall = time.perf_counter() - replay_started
                prefix_fp = digest_bytes(encoded(prefix_engine.fingerprint()))
                if set(prefix_engine.arms) != set(ALL_ARMS):
                    raise AssertionError(f"research requires all six arms, got {prefix_engine.arms}")
                results = {}
                common_start = None
                for threshold in (24, 36, 48, None):
                    label = "none" if threshold is None else str(threshold)
                    remaining = args.max_seconds - prefix_wall
                    if remaining <= 0:
                        raise TimeoutError("PAYBACK research prefix exhausted20-minute full-replay limit")
                    with deadline(remaining):
                        variant_started = time.perf_counter()
                        engine = clone_engine(prefix_engine)
                        clone_wall = time.perf_counter() - variant_started
                        variant_cfg = output / f"config-{label}"
                        clone_tree(config_input, variant_cfg)
                        strategy = yaml.safe_load((variant_cfg / "strategy.yaml").read_text())
                        strategy["management"]["slots"]["main"]["remint"]["payback_max_h"] = threshold
                        (variant_cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy, sort_keys=False))
                        engine.cfg_dir = variant_cfg
                        engine.strategy_cfg = strategy
                        engine._management.config["main"]["remint"]["payback_max_h"] = threshold
                        research = ResearchWindow(period_start, end)
                        research.prepare_prefix_start(engine)
                        current["engine"] = engine
                        tail_started = time.perf_counter()
                        replay_tail(runner, engine, journal, fork, end, module)
                        runner.engine = engine
                        boundary(engine, end, "final")
                        metrics = research.finish(engine)
                        reconciliation = reconcile_research_money(engine, research, metrics)
                        artifact(f"money-reconciliation-{label}.json", reconciliation, comparable=False)
                        if not reconciliation["pass"]:
                            raise AssertionError(f"research money differs from slot_window by {reconciliation['max_abs_difference_usd']} USD")
                        start_evidence = {**research.start_evidence,
                            "ledger_actions": plain([entry for entry in engine.ledger.entries if entry.ts == research.start])}
                        if common_start is None:
                            common_start = start_evidence
                        elif first_mismatch(common_start, start_evidence) is not None:
                            artifact(f"start-boundary-mismatch-{label}.json", {
                                "reference": common_start, "candidate": start_evidence,
                                "first_mismatch": first_mismatch(common_start, start_evidence)}, comparable=False)
                            raise AssertionError("threshold variants have different post-timer start actions/marks/risk")
                        switches = [row for row in engine.slot_active_history if row["slot"] == "main" and row.get("prev")
                                    and research.start < row["ts"] <= end]
                        results[label] = {"start": research.start, "end": end, "payback_max_h": threshold,
                            "start_evidence": start_evidence, "main_switches": len(switches), "switch_details": switches,
                            "scales": metrics, "money_reconciliation": reconciliation, "intervals": research.oor.intervals,
                            "funding_basis": research.funding,
                            "clone_wall_s": clone_wall, "tail_wall_s": time.perf_counter() - tail_started,
                            "prefix_plus_clone_tail_wall_s": prefix_wall + time.perf_counter() - variant_started,
                            "events": engine.n_events, "books_by_arm": dict(Counter(key.arm for key in engine.ledger.books)),
                            "full_fingerprint_sha256": digest_bytes(encoded(engine.fingerprint())),
                            "final_target": target_at(engine, end)}
                        artifact(f"research-{label}.json", results[label], comparable=False)
                        print(json.dumps({"phase": "research_variant", "threshold": threshold,
                            "clone_s": clone_wall, "tail_s": results[label]["tail_wall_s"],
                            "scales": results[label]["scales"]}), flush=True)
                        current["engine"] = prefix_engine
                        runner.engine = prefix_engine
                        del engine
                        gc.collect()
                if digest_bytes(encoded(prefix_engine.fingerprint())) != prefix_fp:
                    raise AssertionError("research mutated shared prefix")
                summary.update(outcome="complete", research_grid=True, prefix_wall_s=prefix_wall,
                    prefix_full_fingerprint_sha256=prefix_fp, prefix_unchanged=True, start_boundary_equal=True,
                    start_boundary_sha256=digest_bytes(encoded(common_start)),
                    replay_wall_s=time.perf_counter() - replay_started, variants=results,
                    deadline_policy="each counterfactual prefix+clone+tail<=1200s; batch sum may be longer",
                    preserve_satellite_lifecycle=args.preserve_satellite_lifecycle)
                artifact("research-grid.json", results, comparable=False)
                return 0
            engine = runner.build_engine(until=end)
            runner.engine = engine
            replay_wall = time.perf_counter() - replay_started
            if args.demo_from is not None:
                summary["demo_check_audit"] = dict(demo_counts)
                if demo_counts["missing_receipts"]:
                    raise AssertionError("demo omitted an actual main/primary checkpoint")
            boundary(engine, end, "final")
            if set(engine.arms) != set(ALL_ARMS):
                raise AssertionError(f"all six arms required, got {engine.arms}")
            if research is not None:
                if research.begin is None:
                    raise AssertionError("research start was not reached")
                artifact("research.json", {"start": research.start, "end": end,
                    "scales": research.finish(engine), "intervals": research.oor.intervals, "funding_basis": research.funding}, comparable=False)
            current["in_replay"] = False
            weekly_after = manifest(state_dir / "weekly") if (state_dir / "weekly").exists() else {}
            artifact("weekly-files-after-build.json", weekly_after)
            if weekly_before != weekly_after:
                raise AssertionError("build_engine rewrote an existing weekly file")
            artifact("weekly-files-before.json", weekly_before)
            artifact("startup-alerts.json", startup_alerts, comparable=False)

            raw_fp = engine.fingerprint()
            artifact("raw-fingerprint.json", raw_fp, comparable=False)
            artifact("retention-buffers.json", retention_buffers(raw_fp), comparable=False)
            management = getattr(engine, "_management", None)
            archive = {} if management is None else getattr(management, "fallback_trails", {})
            artifact("fallback-archive.json", archive, comparable=False)
            summary["passive_archive"] = {"books": len(archive),
                "segments": sum(len(trail.segments) for trail in archive.values()),
                "fee_steps": sum(len(trail.fees) for trail in archive.values()),
                "sha256": digest_bytes(encoded(archive))}
            fp = all_fingerprint(raw_fp)
            artifact("full-fingerprint.json", fp)
            for name in ("books", "ledger", "decisions", "kill", "active", "management", "owner", "risk_layers", "pools"):
                artifact(f"full-{name}.json", fp.get(name))
            artifact("global-kill.json", engine.kill_log)
            artifact("global-kill-exits.json", engine.kill_exits)
            artifact("global-slot-switches.json", engine.slot_active_history)
            artifact("global-rotation-log.json", engine.rotation_log)
            artifact("full-switch-costs.json", engine.switch_costs)
            artifact("global-risk-final.json", risk_at(engine))
            artifact("portfolio-daily.json", getattr(engine, "_portfolio_daily", []))
            artifact("lifetime.json", lifetime(engine))
            artifact("pa1.json", weekly.pa1(engine))
            artifact("pa2.json", weekly.pa2(engine, engine.start_ts, end))
            artifact("live-target-final.json", target_at(engine, end))

            for ws in range(weekly.week_start_of(engine.start_ts), weekly.week_start_of(end) + 1, weekly.WEEK):
                report = weekly.weekly_report(engine, ws)
                label = module.PaperRunner.week_label(ws)
                artifact(f"weekly/{label}.json", report)
                artifact(f"weekly/{label}.md", weekly.render_markdown(report), text=True)

            # Compare deterministic engine alerts, while disclosing config-hash startup alerts separately.
            startup_alerts.clear()
            runner.alerts_tail.clear()
            runner.state.update(kill_alerted=0, switch_alerted=0, halt_alerted=False, unmatched_alerted={})
            runner._engine_alerts()
            artifact("engine-alerts.json", startup_alerts)
            actual_dir = runner.dir
            runner.dir = source  # status only reads; canonical owner-command strings avoid path-only differences.
            try:
                status = runner.status()
            finally:
                runner.dir = actual_dir
            artifact("status.json", status, comparable=False)
            artifact("status.md", runner.render_status_md(status), text=True, comparable=False)
            status_old = status_old_fields(status)
            artifact("status-legacy.json", status_old)
            # Markdown intentionally changes under C; JSON proves every old field unchanged.

            # Existing report script's row schema, evaluated on THIS imported engine.
            from lpbot.paper.ledger import window_stats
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
                             **{key_: stats[key_] for key_ in ("net_pct", "fee_pct", "cost_pct", "hodl_pct",
                                  "total_pct", "net", "fees", "costs", "equity_a")}})
            artifact("dump-books.json", rows, comparable=False)
            artifact("dump-books-all.json", rows)

            # A real PaperRunner.step(), with explicitly disabled I/O/acquisition stages.
            # No source data is extrapolated, and pending owner requests are never applied.
            runner._poll = lambda now: {}
            runner._safe_target = lambda: end
            runner._universe_tick = lambda now: None
            runner._coverage_tick = lambda now: None
            runner._inject_feed_obs = lambda: None
            runner._owner_snapshot = lambda: ()
            runner.state["last_risk_wall"] = end
            runner.state["last_status_wall"] = end - runner.status_every_s
            runner.state.pop("soft_alert_quote_pending", None)
            before_step = time.perf_counter()
            step = runner.step()
            step_seconds = time.perf_counter() - before_step
            post_step_weekly = manifest(state_dir / "weekly") if (state_dir / "weekly").exists() else {}
            artifact("weekly-files-after-step.json", post_step_weekly, comparable=False)
            artifact("weekly-file-changes-by-step.json", [
                name for name in sorted(set(weekly_before) | set(post_step_weekly))
                if weekly_before.get(name) != post_step_weekly.get(name)])
            artifact("post-step-fingerprint.json", all_fingerprint(engine.fingerprint()))
            artifact("post-step-target.json", target_at(engine, end))
            step = dict(step)
            step["weekly"] = [Path(path).name for path in step.get("weekly", [])]
            artifact("post-step-result.json", step)
            summary.update(outcome="complete", replay_wall_s=replay_wall,
                           trace_overhead_s=streams.seconds, replay_advances=percentile_summary(timings),
                           post_replay_step_s=step_seconds, events=engine.n_events,
                           books_by_arm=dict(Counter(key.arm for key in engine.ledger.books)),
                           weekly_files_changed_by_step=[name for name in sorted(set(weekly_before) | set(post_step_weekly))
                                                        if weekly_before.get(name) != post_step_weekly.get(name)])
    except Exception as exc:
        summary.update(outcome="timeout" if isinstance(exc, TimeoutError) else "error",
                       error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
    finally:
        streams.close()
        if runner is not None:
            runner.close()
        summary["total_worker_s"] = time.perf_counter() - started
        summary["streams"] = {name: {"sha256": h.hexdigest(), "rows": streams.counts[name]}
                              for name, h in streams.hashes.items()}
        summary["artifacts"] = artifacts
        write_json(output / "advance-timings.json", timings)
        # Prove that neither the replay nor publication touched the common inputs.
        source_after = manifest(source)
        summary["frozen_source_unchanged"] = source_before == source_after
        if source_before != source_after:
            summary["outcome"] = "error"
            summary["source_error"] = "common frozen source changed during replay"
        write_json(output / "summary.json", summary)
        print(json.dumps({key: summary.get(key) for key in (
            "outcome", "replay_wall_s", "post_replay_step_s", "events", "books_by_arm", "error")}), flush=True)
    return 0 if summary["outcome"] == "complete" else 2


def first_mismatch(a, b, path="$"):
    if type(a) is not type(b):
        return {"path": path, "baseline": a, "candidate": b}
    if isinstance(a, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a or key not in b:
                return {"path": f"{path}.{key}", "baseline": a.get(key, "<missing>"),
                        "candidate": b.get(key, "<missing>")}
            found = first_mismatch(a[key], b[key], f"{path}.{key}")
            if found:
                return found
    elif isinstance(a, list):
        for index, (left, right) in enumerate(zip(a, b)):
            found = first_mismatch(left, right, f"{path}[{index}]")
            if found:
                return found
        if len(a) != len(b):
            return {"path": path + ".length", "baseline": len(a), "candidate": len(b)}
    elif a != b:
        return {"path": path, "baseline": a, "candidate": b}
    return None


def compare_file(left, right):
    if not left.exists() or not right.exists():
        return {"baseline_exists": left.exists(), "candidate_exists": right.exists()}
    if left.suffix == ".jsonl":
        with left.open() as a, right.open() as b:
            index = 0
            while True:
                aa, bb = a.readline(), b.readline()
                if not aa and not bb:
                    return None
                index += 1
                if aa != bb:
                    if not aa or not bb:
                        return {"line": index, "baseline": aa[:500], "candidate": bb[:500]}
                    return {"line": index, **(first_mismatch(json.loads(aa), json.loads(bb)) or
                                               {"baseline": aa[:500], "candidate": bb[:500]})}
    if left.suffix == ".json":
        a, b = left.read_text(), right.read_text()
        return first_mismatch(json.loads(a), json.loads(b)) or (
            None if a == b else {"path": "$", "difference": "JSON bytes differ despite equal parsed values",
                                "baseline_sha256": digest_bytes(a.encode()), "candidate_sha256": digest_bytes(b.encode())})
    a, b = left.read_text().splitlines(), right.read_text().splitlines()
    return first_mismatch(a, b)


def compare(args):
    baseline = local_path(args.baseline, area=True)
    candidate = local_path(args.candidate, area=True)
    output = local_path(args.output, area=True)
    old = json.loads((baseline / "summary.json").read_text())
    new = json.loads((candidate / "summary.json").read_text())
    checks = {}
    retention_diff = compare_file(baseline / "retention-buffers.json", candidate / "retention-buffers.json")
    archive_diff = compare_file(baseline / "fallback-archive.json", candidate / "fallback-archive.json")
    for name in ("source-manifest.json", "full-config.json", "sigma-seeds.json", "journal-order.json"):
        mismatch = compare_file(baseline / name, candidate / name)
        checks[name] = {"equal": mismatch is None, "first_mismatch": mismatch}
    names = sorted(set(old["artifacts"]) | set(new["artifacts"]))
    names += [f"{name}.jsonl" for name in sorted(set(old["streams"]) | set(new["streams"]))]
    for name in names:
        left, right = baseline / name, candidate / name
        old_hash = file_hash(left) if left.exists() else None
        new_hash = file_hash(right) if right.exists() else None
        equal = old_hash is not None and old_hash == new_hash
        checks[name] = {"equal": equal, "baseline_sha256": old_hash, "candidate_sha256": new_hash,
                        "first_mismatch": None if equal else compare_file(left, right)}
    complete = all(row.get("outcome") == "complete" and row.get("frozen_source_unchanged") for row in (old, new))
    result = {"pass": complete and all(row["equal"] for row in checks.values()), "workers_complete": complete,
              "policy": POLICY, "checks": checks, "retention_buffer_first_difference": retention_diff,
              "passive_archive": {"baseline": old.get("passive_archive"), "candidate": new.get("passive_archive"),
                                  "first_difference": archive_diff}, "baseline": {key: old.get(key) for key in (
                  "replay_wall_s", "trace_overhead_s", "replay_advances", "post_replay_step_s", "events", "books_by_arm")},
              "candidate": {key: new.get(key) for key in (
                  "replay_wall_s", "trace_overhead_s", "replay_advances", "post_replay_step_s", "events", "books_by_arm")},
              "replay_ratio": None if not old.get("replay_wall_s") else new.get("replay_wall_s", 0) / old["replay_wall_s"],
              "over_20_minutes": any(row.get("replay_wall_s", 0) > 1200 or row.get("outcome") == "timeout"
                                     for row in (old, new))}
    write_json(output, result)
    print(json.dumps({"pass": result["pass"], "over_20_minutes": result["over_20_minutes"],
                      "mismatches": [name for name, row in checks.items() if not row["equal"]],
                      "replay_ratio": result["replay_ratio"]}), flush=True)
    return 0 if result["pass"] and not result["over_20_minutes"] else 2


def target_groups(path, start):
    stamp, group = None, []
    with path.open("rb") as handle:
        for line in handle:
            # encoded() sorts top-level keys, so its final ts can reject old
            # multi-GB parity rows without parsing unrelated historical risk.
            marker = line.rfind(b',"ts":')
            if marker >= 0 and line.endswith(b"}\n"):
                try:
                    if int(line[marker + 6:-2]) < start:
                        continue
                except ValueError:
                    pass
            row = json.loads(line)
            if row["ts"] < start:
                continue
            if stamp is not None and row["ts"] < stamp:
                raise ValueError("target trace timestamps moved backwards")
            if stamp is not None and row["ts"] != stamp:
                yield stamp, group
                group = []
            stamp = row["ts"]
            group.append(row)
    if group:
        yield stamp, group


def target_differences(baseline, candidate, start, emit):
    """Match original effective boundaries, retaining every target field."""
    left, right = iter(target_groups(baseline, start)), iter(target_groups(candidate, start))
    aa, bb = next(left, None), next(right, None)
    counts = Counter()
    first = {}
    signature_fields = ("ts", "boundary", "timer", "requested", "method", "pool", "request_id")
    def signature(row):
        return tuple(row.get(key) for key in signature_fields)
    while aa is not None or bb is not None:
        ts = min(row[0] for row in (aa, bb) if row is not None)
        old = aa[1] if aa is not None and aa[0] == ts else []
        new = bb[1] if bb is not None and bb[0] == ts else []
        queues = {}
        for row in old:
            queues.setdefault(signature(row), deque()).append(row)
        for row in new:
            key = signature(row)
            previous = queues.get(key)
            if not previous:
                counts["candidate_unmatched_boundaries"] += 1
                emit({"ts": ts, "unmatched": "candidate", "row": row})
                continue
            before = previous.popleft()
            counts["matched_boundaries"] += 1
            if before["target"] != row["target"]:
                counts["different_targets"] += 1
                different = {"ts": ts, "boundary": {key: row[key] for key in signature_fields if key in row},
                    "first_difference": first_mismatch(before["target"], row["target"]),
                    "baseline": before["target"], "candidate": row["target"]}
                first.setdefault("any", different)
                if before["target"].get("id") != row["target"].get("id"):
                    counts["different_target_ids"] += 1
                    first.setdefault("id", different)
                if before["target"].get("paper") != row["target"].get("paper"):
                    counts["different_paper_marks"] += 1
                    first.setdefault("paper", different)
                emit(different)
        for rows in queues.values():
            for row in rows:
                counts["baseline_unmatched_boundaries"] += 1
                emit({"ts": ts, "unmatched": "baseline", "row": row})
        if aa is not None and aa[0] == ts:
            aa = next(left, None)
        if bb is not None and bb[0] == ts:
            bb = next(right, None)
    return {"from": start, "counts": dict(counts), "first_differences": first,
            "clock_projection": "none; compare complete target at matching effective boundaries including paper fields"}


def demo_compare(args):
    baseline = local_path(args.baseline, area=True)
    candidate = local_path(args.candidate, area=True)
    output = local_path(args.output, area=True)
    if output.exists():
        raise ValueError("demo comparison output must be a new directory")
    output.mkdir(parents=True)
    streams = Streams(output)
    try:
        result = target_differences(baseline / "target-history.jsonl", candidate / "target-history.jsonl", args.start,
                                   lambda row: streams.append("target-differences", row))
    finally:
        streams.close()
    result["streams"] = {name: {"rows": streams.counts[name], "sha256": h.hexdigest()}
                          for name, h in streams.hashes.items()}
    write_json(output / "summary.json", result)
    print(json.dumps({"counts": result["counts"], "first_difference_ts": {
        key: row["ts"] for key, row in result["first_differences"].items()}}), flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("worker", help="replay one package against the frozen local source")
    run.add_argument("--source", type=Path, required=True)
    run.add_argument("--package-root", type=Path, required=True)
    run.add_argument("--cfg-dir", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--max-seconds", type=float, default=1200)
    run.add_argument("--period-start", type=int, help="exact post-timer metric start timestamp (research only)")
    run.add_argument("--until", type=int, help="research cutoff; trim copied journal at this timestamp")
    run.add_argument("--demo-from", type=int, help="emit every management decision/check, including deduplicated holds/refusals")
    run.add_argument("--preserve-satellite-lifecycle", action="store_true", help="historical research: keep satellite original passive lifecycle with explicit original activation")
    run.add_argument("--threshold-grid", action="store_true", help="fork full state at period-start minus one second for24/36/48/None")
    run.add_argument("--light-trace", action="store_true", help="research only: retain all simulation, skip parity trace streams")
    compare_parser = commands.add_parser("compare", help="compare all six arms and disclosed additive status projection")
    compare_parser.add_argument("--baseline", type=Path, required=True)
    compare_parser.add_argument("--candidate", type=Path, required=True)
    compare_parser.add_argument("--output", type=Path, required=True)
    demo_parser = commands.add_parser("demo-compare", help="compare full demo targets against baseline at matching replay boundaries")
    demo_parser.add_argument("--baseline", type=Path, required=True)
    demo_parser.add_argument("--candidate", type=Path, required=True)
    demo_parser.add_argument("--start", type=int, required=True)
    demo_parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "worker" and not 0 < args.max_seconds <= 1200:
        parser.error("max-seconds must be in (0, 1200]")
    if args.command == "worker" and args.preserve_satellite_lifecycle and not args.threshold_grid:
        parser.error("preserve-satellite-lifecycle is restricted to the research grid")
    if args.command == "worker" and args.threshold_grid and (args.period_start is None or not args.light_trace):
        parser.error("threshold-grid requires period-start and light-trace")
    if args.command == "worker" and args.light_trace and args.period_start is None:
        parser.error("light-trace is allowed only for research with period-start")
    return worker(args) if args.command == "worker" else demo_compare(args) if args.command == "demo-compare" else compare(args)


if __name__ == "__main__":
    raise SystemExit(main())
