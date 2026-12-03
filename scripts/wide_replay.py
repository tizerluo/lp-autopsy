"""Offline WIDE parity evidence on an ALREADY FROZEN, disposable state copy.

This program never opens production state. The caller creates tmp/wide/source
using SQLite's read-only backup API, and archives e8afee8 (including fixtures).
Run the same worker against each package/config, then compare the artifacts.
Only worker output directories are writable; source/package/config are inputs.

Historical targets are reconstructed at every original timer, run_until,
journal advance/application, owner application, and the final boundary. Their
wall and engine_now use the logical boundary time. The runner did not persist
every historical step's wall time or an archive of live_target.json, so this is
effective-boundary replay evidence, not an invented archive of those files.
"""
from __future__ import annotations

import argparse
from collections import Counter, deque
from contextlib import contextmanager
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
AREA = ROOT / "tmp" / "wide"
LEGACY_ARMS = ("primary", "k0.5", "k2", "strict")
NEW_ARMS = ("k6", "k10")
LEGACY_TIMERS = ("sample", "depth", "mark", "kill", "calendar", "management", "week", "rotate", "check")
POLICY = {
    "legacy_arms": LEGACY_ARMS,
    "new_arms": NEW_ARMS,
    "target_boundaries": "original timers, run_until, journal advances/applications, owner applications, final",
    "target_clock": "wall and engine_now are the logical boundary timestamp, using a shallow read-only engine view",
    "weekly_projection": "drop only arms.k6, arms.k10 and top-level wide_shadow; retain every old aggregate",
    "status_projection": "drop only top-level wide_shadow; canonicalize owner commands to frozen source path",
    "config_projection": "drop only strategy.shadow.k6 and strategy.shadow.k10",
    "post_replay_step": "same engine timestamp; poll/universe/coverage/feed injection/owner intake disabled; status forced",
    "limitations": [
        "Original live wall clocks and unjournaled step cadence were not persisted and cannot be reconstructed.",
        "Full replay wall includes evidence collection. Trace overhead is measured separately, not silently omitted.",
        "Post-replay step is an offline idle step including publication, not a network latency or future-market benchmark.",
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


def legacy_key(key, index=2):
    return isinstance(key, (tuple, list)) and len(key) > index and key[index] in LEGACY_ARMS


def legacy_fingerprint(fp):
    result = dict(fp)
    # Candidate-only continuous-OOR trails belong solely to the new arms.
    result.pop("wide_trails", None)
    result["books"] = {key: value for key, value in fp["books"].items() if legacy_key(key)}
    result["ledger"] = [row for row in fp["ledger"] if legacy_key(row[1])]
    result["decisions"] = [row for row in fp["decisions"] if legacy_key(row.get("key"))]
    if "management" in fp:
        management = dict(fp["management"])
        for name in ("episodes", "trails", "takeover_offsets"):
            if name in management:
                management[name] = {key: value for key, value in management[name].items() if legacy_key(key)}
        result["management"] = management
    return result


def legacy_report(report):
    result = dict(report)
    result.pop("wide_shadow", None)
    if "arms" in result:
        result["arms"] = {name: value for name, value in result["arms"].items() if name not in NEW_ARMS}
    return result


def legacy_config(directory):
    import yaml
    out = {}
    for path in sorted(directory.glob("*.yaml")):
        value = yaml.safe_load(path.read_text())
        if path.name == "strategy.yaml" and isinstance(value, dict):
            value = deepcopy(value)
            for name in NEW_ARMS:
                value.get("shadow", {}).pop(name, None)
        out[path.name] = value
    return out


def offline_guard():
    def forbidden(*args, **kwargs):
        raise RuntimeError("WIDE offline replay: network/RPC access forbidden")
    # Guard DNS as well as TCP, including connect_ex users.
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden
    socket.create_connection = forbidden
    socket.getaddrinfo = forbidden
    return forbidden


@contextmanager
def deadline(seconds):
    def expired(signum, frame):
        raise TimeoutError(f"WIDE replay exceeded {seconds:g} seconds; stop and report")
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
    write_json(output / "legacy-config.json", legacy_config(config_input))
    clone_tree(source, output / "state")
    clone_tree(config_input, output / "config")
    state_dir, cfg_dir = output / "state", output / "config"
    saved = json.loads((state_dir / "runner_state.json").read_text())
    end = int(saved["engine_now"])
    journal = [json.loads(line) for line in (state_dir / "journal.jsonl").read_text().splitlines() if line.strip()]
    if any(row["t"] > end for row in journal):
        raise ValueError("freeze must trim the journal to runner_state.engine_now before either worker starts")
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
    started = time.perf_counter()
    last_progress = started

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
        nonlocal last_progress
        stamp = time.perf_counter()
        previous_overhead = streams.seconds
        row = {"ts": int(ts), "boundary": kind, **detail, "target": target_at(engine, ts), "risk": risk_at(engine)}
        streams.append("target-history", row)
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
            current["engine"] = self

        def run_until(self, ts):
            before_events, before = self.n_events, self.now
            tick = time.perf_counter()
            super().run_until(ts)
            seconds = time.perf_counter() - tick
            if current["in_replay"]:
                timings.append({"from": before, "to": int(ts), "events": self.n_events - before_events,
                                "seconds": seconds})
            boundary(self, self.now, "run_until", requested=int(ts))

    # Hook the original handlers rather than duplicate run_until's event ordering.
    for timer in LEGACY_TIMERS:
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

    original_scores = base_engine._rotation_scores
    def scores(self, slot, ts):
        value = original_scores(self, slot, ts)
        current["rotate_slot"] = slot
        streams.append("rotation-scores", {"ts": ts, "slot": slot, "scores": value})
        return value
    TracedEngine._rotation_scores = scores
    original_decision = engine_module.rotation_decision
    def rotation_decision(*a, **kw):
        value = original_decision(*a, **kw)
        streams.append("rotation-evaluations", {"ts": current["rotate_t"], "slot": current["rotate_slot"],
                                                "args": a, "kwargs": kw, "result": value})
        return value
    engine_module.rotation_decision = rotation_decision

    original_record = PositionManagement.record
    def management_record(self, kind, ts, **kw):
        value = original_record(self, kind, ts, **kw)
        key = kw.get("key")
        if key is None or legacy_key(key):
            streams.append("management-events", {"kind": kind, "ts": ts, **kw})
        return value
    PositionManagement.record = management_record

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
               "journal_rows": len(journal), "pending_owner_files": sorted(
                   path.name for path in (state_dir / "owner_requests" / "pending").glob("*.json"))}
    try:
        with deadline(args.max_seconds):
            runner = module.PaperRunner(state_dir, cfg_dir=cfg_dir, clock=lambda: end,
                                        rpc_factory=offline, hyper_rpc_factory=offline)
            def alert(kind, **data):
                row = {"ts": end, "iso": module._iso(end), "kind": kind, **data}
                startup_alerts.append(row)
                runner.alerts_tail.append(row)
                return row
            runner._alert = alert
            replay_started = time.perf_counter()
            engine = runner.build_engine(until=end)
            runner.engine = engine
            replay_wall = time.perf_counter() - replay_started
            boundary(engine, end, "final")
            current["in_replay"] = False
            weekly_after = manifest(state_dir / "weekly") if (state_dir / "weekly").exists() else {}
            artifact("weekly-files-after-build.json", weekly_after)
            if weekly_before != weekly_after:
                raise AssertionError("build_engine rewrote an existing weekly file")
            artifact("weekly-files-before.json", weekly_before)
            artifact("startup-alerts.json", startup_alerts, comparable=False)

            fp = legacy_fingerprint(engine.fingerprint())
            artifact("legacy-fingerprint.json", fp)
            for name in ("books", "ledger", "decisions", "kill", "active", "management", "owner", "risk_layers", "pools"):
                artifact(f"legacy-{name}.json", fp.get(name))
            artifact("global-kill.json", engine.kill_log)
            artifact("global-kill-exits.json", engine.kill_exits)
            artifact("global-slot-switches.json", engine.slot_active_history)
            artifact("global-rotation-log.json", engine.rotation_log)
            artifact("legacy-switch-costs.json", {key: value for key, value in engine.switch_costs.items()
                                                     if legacy_key(key, 1)})
            artifact("global-risk-final.json", risk_at(engine))
            artifact("portfolio-daily.json", getattr(engine, "_portfolio_daily", []))
            artifact("lifetime.json", lifetime(engine))
            artifact("pa1.json", weekly.pa1(engine))
            artifact("pa2.json", weekly.pa2(engine, engine.start_ts, end))
            artifact("live-target-final.json", target_at(engine, end))

            for ws in range(weekly.week_start_of(engine.start_ts), weekly.week_start_of(end) + 1, weekly.WEEK):
                report = weekly.weekly_report(engine, ws)
                label = module.PaperRunner.week_label(ws)
                old = legacy_report(report)
                artifact(f"weekly/{label}.json", report, comparable=False)
                artifact(f"weekly/{label}.md", weekly.render_markdown(report), text=True, comparable=False)
                artifact(f"weekly-legacy/{label}.json", old)
                artifact(f"weekly-legacy/{label}.md", weekly.render_markdown(old), text=True)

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
            status_old = legacy_report(status)
            artifact("status-legacy.json", status_old)
            artifact("status-legacy.md", runner.render_status_md(status_old), text=True)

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
            artifact("dump-books-legacy.json", [row for row in rows if row["arm"] in LEGACY_ARMS])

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
            artifact("post-step-fingerprint.json", legacy_fingerprint(engine.fingerprint()))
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
    for name in ("source-manifest.json", "legacy-config.json", "sigma-seeds.json", "journal-order.json"):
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
              "policy": POLICY, "checks": checks, "baseline": {key: old.get(key) for key in (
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("worker", help="replay one package against the frozen local source")
    run.add_argument("--source", type=Path, required=True)
    run.add_argument("--package-root", type=Path, required=True)
    run.add_argument("--cfg-dir", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--max-seconds", type=float, default=1200)
    compare_parser = commands.add_parser("compare", help="compare only the disclosed legacy projections")
    compare_parser.add_argument("--baseline", type=Path, required=True)
    compare_parser.add_argument("--candidate", type=Path, required=True)
    compare_parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "worker" and not 0 < args.max_seconds <= 1200:
        parser.error("max-seconds must be in (0, 1200]")
    return worker(args) if args.command == "worker" else compare(args)


if __name__ == "__main__":
    raise SystemExit(main())
