"""Offline PAYBACK supplement: two verified real tails and independent frozen-market probes.

Inputs are existing frozen artifacts only. This file does not change product
code or existing replay tooling. Hypothetical rows are independent calls on
fresh copies of the real demo end, never a future strategy/trade trajectory.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import copy, deepcopy
from datetime import datetime, timezone
import csv
import gc
import importlib.util
import json
import math
from pathlib import Path
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("payback_replay_shared", ROOT / "scripts" / "payback_replay.py")
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)
HOUR = 3600
TRACE_START = 1793800800  # 2026-11-04 14:00Z
HYPOTHETICAL_END = 1794441600  # 2026-11-12 00:00Z
EXACT_24H = 1794406841  # 2026-11-11 14:20:41Z
SCALES = ("dust", "k1000")


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hypothesis_times(cutoff, until=HYPOTHETICAL_END, boundary=EXACT_24H):
    values = {cutoff, until}
    values.update(range((cutoff // HOUR + 1) * HOUR, until + 1, HOUR))
    if cutoff <= boundary <= until:
        values.add(boundary)
    return sorted(values)


class FrozenUSDSource:
    """Read-only source view: every USD lookup stops at the real cutoff."""
    def __init__(self, source, cutoff):
        self.source, self.cutoff = source, cutoff
        self.requests = []

    def usd(self, chain, token, ts):
        bounded = min(int(ts), self.cutoff)
        self.requests.append((chain, token, int(ts), bounded))
        return self.source.usd(chain, token, bounded)

    def events_until(self, *args, **kwargs):
        raise RuntimeError("hypothetical probe must not replay future market events")

    def __getattr__(self, name):
        return getattr(self.source, name)


def physical_market(engine):
    return H.plain({pool: {"state": ctx.rp.state, "tickmap": vars(ctx.rp.ticks)}
                    for pool, ctx in engine.ctx.items()})


def append_flat_samples(engine, cutoff, now):
    """Add only completed future hour observations; sigma reads points < now."""
    from lpbot.feeds.pricing import log_price
    added = Counter()
    for stamp in range((cutoff // HOUR + 1) * HOUR, now, HOUR):
        for pool in engine.tracked:
            series = engine.hourly[pool]
            if not series or series[-1][0] < stamp:
                series.append((stamp, log_price(engine.ctx[pool].sp)))
                added[pool] += 1
    return dict(added)


def key_is_primary(key):
    return key is not None and tuple(key)[0] == "main" and tuple(key)[2] == "primary"


def position_frame(engine, book):
    ctx, pos = engine.ctx[book.key.pool], book.position
    trail = engine._management.trails.get(book.key) if engine._management is not None else None
    return {"key": tuple(book.key), "active_pool": engine._active.get("main"),
        "is_active": book.key.pool == engine._active.get("main"), "book_state": book.state,
        "position_id": book.pos_id if pos is not None else None,
        "position": None if pos is None else {"tick_lower": pos.tick_lower, "tick_upper": pos.tick_upper,
                                               "liquidity": pos.liquidity},
        "tick": ctx.rp.tick, "in_range": None if pos is None else pos.tick_lower <= ctx.rp.tick < pos.tick_upper,
        "fees_usd": book.fees_usd, "gas_usd": book.gas,
        "oor_since": None if trail is None else trail.oor_since}


def refusal_detail(receipt, maximum=24):
    estimate = receipt.get("payback")
    if estimate is None:
        return receipt.get("trigger") or receipt.get("reason") or receipt.get("outcome") or receipt.get("action")
    if estimate.get("cost_usd") is None:
        return "cost_quote_unavailable"
    if estimate.get("fee_per_hour") is None:
        return "no_occupied_fee_history"
    if estimate.get("divergence_per_hour") is None:
        return "sigma_unavailable"
    if estimate.get("net_per_hour") is None:
        return "net_rate_unavailable"
    if estimate["net_per_hour"] <= 0:
        return "nonpositive_net_fee_rate"
    if estimate.get("hours") is None:
        return "payback_unavailable"
    if estimate["hours"] > maximum:
        return "payback_above_maximum"
    return "payback_gate_passed"


class CheckTrace:
    """Capture real execute receipts before management's duplicate suppression."""
    def __init__(self, directory, start):
        self.directory, self.start = directory, start
        self.streams = H.Streams(directory)
        self.context = None
        self.last_positions = {}
        self.counts = Counter()

    def emit_position(self, engine, ts, kind):
        if ts < self.start or not hasattr(engine, "_active"):
            return
        from lpbot.paper.ledger import BookKey
        pool = engine._active.get("main")
        for scale in SCALES:
            book = engine.ledger.books.get(BookKey("main", pool, "primary", scale))
            if book is None:
                continue
            frame = position_frame(engine, book)
            signature = (pool, frame["position_id"], None if frame["position"] is None else
                         (frame["position"]["tick_lower"], frame["position"]["tick_upper"], frame["position"]["liquidity"]),
                         frame["in_range"])
            if self.last_positions.get(scale) != signature:
                self.streams.append("position-events", {"ts": ts, "iso": iso(ts), "boundary": kind, **frame})
                self.last_positions[scale] = signature

    def receipt(self, book, ts, action, trigger, outcome, detail):
        current = self.context
        if current is not None and tuple(book.key) == tuple(current["before"]["key"]):
            current["receipts"].append({"ts": ts, "action": action, "trigger": trigger,
                                       "outcome": outcome, **H.plain(detail)})

    def begin(self, engine, book, ts, level):
        if ts < self.start or not key_is_primary(book.key):
            return None
        before = position_frame(engine, book)
        value = {"ts": ts, "iso": iso(ts), "before": before, "receipts": [], "statistics": {},
                 "observed_risk": {"halted": engine.ks.halted, "slot_held": engine.ks.is_held("main"),
                                   "level": getattr(level, "value", level)}}
        self.context = value
        return value

    def finish(self, engine, book, value, direct):
        if value is None:
            return None
        self.context = None
        if not value["receipts"]:
            value["receipts"] = [H.plain(row) for row in direct if tuple(row.get("key", ())) == tuple(book.key)]
            value["receipt_source"] = "engine_direct"
        else:
            value["receipt_source"] = "management_before_dedup"
        if not value["receipts"]:
            raise AssertionError("an actual main primary check had no receipt")
        maximum = engine._management.config[book.key.slot]["remint"]["payback_max_h"]
        for row in value["receipts"]:
            row["refusal_detail"] = refusal_detail(row, maximum)
        value["after"] = position_frame(engine, book)
        self.counts["checks"] += 1
        self.counts["receipts"] += len(value["receipts"])
        self.streams.append("checkpoints", value)
        self.emit_position(engine, value["ts"], "after_check")
        return value

    def close(self):
        self.streams.close()


def install_tracing(module, trace_ref):
    """Tool-local hooks; underlying A/B code and return values are unchanged."""
    from lpbot.paper.management import BookTrail, PositionManagement
    base = module.PaperEngine
    class TracedEngine(base):
        def _apply_event(self, pool, event):
            value = super()._apply_event(pool, event)
            trace = trace_ref["trace"]
            if trace is not None and pool == getattr(self, "_active", {}).get("main"):
                trace.emit_position(self, event.ts, "pool_event")
            return value

        def _decide_and_act(self, book, ctx, ts, prices, level, cfg, inrange_usd):
            trace = trace_ref["trace"]
            current = None if trace is None else trace.begin(self, book, ts, level)
            first = len(self.decisions)
            value = super()._decide_and_act(book, ctx, ts, prices, level, cfg, inrange_usd)
            if trace is not None:
                trace.finish(self, book, current, self.decisions[first:])
            return value

        def run_until(self, ts):
            value = super().run_until(ts)
            trace = trace_ref["trace"]
            if trace is not None:
                trace.emit_position(self, self.now, "run_until")
            now = time.perf_counter()
            if now - trace_ref["progress"] >= 30:
                print(json.dumps({"phase": trace_ref["phase"], "elapsed_s": now - trace_ref["started"],
                                  "engine_ts": self.now, "events": self.n_events}), flush=True)
                trace_ref["progress"] = now
            return value
    original = PositionManagement._decision
    def decision(self, book, ts, action, trigger, outcome=None, **detail):
        trace = trace_ref["trace"]
        if trace is not None:
            trace.receipt(book, ts, action, trigger, outcome, detail)
        return original(self, book, ts, action, trigger, outcome, **detail)
    PositionManagement._decision = decision
    for name in ("statistics", "in_range_statistics"):
        original_stats = getattr(BookTrail, name)
        def statistics(self, *a, _original=original_stats, _name=name, **kw):
            value = _original(self, *a, **kw)
            trace = trace_ref["trace"]
            if trace is not None and trace.context is not None:
                trace.context["statistics"][_name] = {"fees_usd": value[0], "in_range_seconds": value[1]}
            return value
        setattr(BookTrail, name, statistics)
    module.PaperEngine = TracedEngine
    return TracedEngine


def apply_variant(engine, directory):
    import yaml
    from lpbot.paper.management import activation_ts, configs_for_slots
    strategy = yaml.safe_load((directory / "strategy.yaml").read_text())
    engine.cfg_dir, engine.strategy_cfg = directory, strategy
    manager = engine._management
    manager.config = configs_for_slots(strategy["management"], engine.slot_by_name)
    manager.fallback_since = {slot: activation_ts(cfg["remint_fallback_since"]) for slot, cfg in manager.config.items()}
    engine.ledger.gas_usd = float(strategy["gas_usd_per_rebalance"])
    engine.ledger.gas_since = activation_ts(strategy.get("gas_since"))
    engine.ledger.gas_usd_by_chain = dict(strategy.get("gas_usd_per_rebalance_by_chain") or {})


def target_at(module, engine, ts):
    view = object.__new__(module.PaperRunner)
    view.engine = copy(engine)
    view.engine.now = ts
    view.clock = lambda: ts
    return view.live_target()


def independent_probe(end_engine, ts, trace, trace_ref):
    """Fresh copied real end each time; no sequential hypothetical position state."""
    from lpbot.paper.ledger import BookKey
    from lpbot.v3math import Q96
    cutoff = end_engine.now
    probe = H.clone_engine(end_engine)
    probe.source = FrozenUSDSource(end_engine.source, cutoff)
    levels = {pool: end_engine.slot_level("main", pool, cutoff) for pool in end_engine.members["main"]}
    probe.ks.level = lambda pool, stamp: levels[pool]
    physical_before = H.digest_bytes(H.encoded(physical_market(probe)))
    added = append_flat_samples(probe, cutoff, ts)
    probe.now = ts
    pool = probe._active["main"]
    key = BookKey("main", pool, "primary", "dust")
    book, ctx = probe.ledger.books[key], probe.ctx[pool]
    before_fee, first_entry = book.fees_usd, len(probe.ledger.entries)
    prices = probe.u_pair(pool, ts)
    trace_ref["trace"] = trace
    value = trace.begin(probe, book, ts, levels[pool])
    value.update(hypothetical=True, independent_probe=True, real_cutoff=cutoff,
                 future_feed_health="unknown", gate_only=True)
    probe._management.execute(book, ctx, ts, prices, levels[pool], probe.range_cfg("main", "primary", pool, ts),
                              2.0 * ctx.rp.liquidity * (ctx.sp / Q96) * prices[1])
    row = trace.finish(probe, book, value, [])
    row.update(hypothetical=True, independent_probe=True, real_cutoff=cutoff,
        future_fee_usd=book.fees_usd - before_fee, physical_market_unchanged=physical_before == H.digest_bytes(H.encoded(physical_market(probe))),
        synthetic_hourly_samples=added, usd_lookup_clamp=cutoff, future_feed_health="unknown",
        risk_assumption="fixed observed risk and conditional local quote; no new kill/feed/calendar/slot checks",
        hypothetical_ledger_actions=H.plain(probe.ledger.entries[first_entry:]))
    assert row["future_fee_usd"] == 0 and row["physical_market_unchanged"]
    assert all(stamp < ts for pool_ in added for stamp, value_ in probe.hourly[pool_] if stamp > cutoff)
    trace_ref["trace"] = None
    return row


def csv_rows(path, rows):
    columns = ("case", "ts", "iso", "scale", "pool", "position_id", "tick", "tick_lower", "tick_upper",
               "window", "wall_seconds", "used_seconds", "fee_per_hour", "divergence_per_hour", "net_per_hour",
               "cost_usd", "hours", "action", "trigger", "outcome", "refusal_detail")
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for case, check in rows:
            before = check["before"]
            for receipt in check["receipts"]:
                estimate = receipt.get("payback") or {}
                writer.writerow({"case": case, "ts": check["ts"], "iso": check["iso"], "scale": before["key"][3],
                    "pool": before["key"][1], "position_id": before["position_id"], "tick": before["tick"],
                    "tick_lower": (before["position"] or {}).get("tick_lower"), "tick_upper": (before["position"] or {}).get("tick_upper"),
                    "window": estimate.get("window"), "wall_seconds": check["statistics"].get("statistics", {}).get("in_range_seconds"),
                    "used_seconds": estimate.get("in_range_seconds"), **{name: estimate.get(name) for name in
                        ("fee_per_hour", "divergence_per_hour", "net_per_hour", "cost_usd", "hours")},
                    **{name: receipt.get(name) for name in ("action", "trigger", "outcome", "refusal_detail")}})


def ledger_position_at(ledger, history, ts, scale):
    pool = next((row["pool"] for row in reversed(history) if row["slot"] == "main" and row["ts"] <= ts), None)
    last = next((row for row in reversed(ledger) if row[0] <= ts and tuple(row[1]) == ("main", pool, "primary", scale)
                 and row[2] in ("open", "remint", "reenter", "exit")), None)
    return {"pool": pool, "kind": None if last is None else last[2], "position": None if last is None or last[2] == "exit" else {
        name: last[3].get(name) for name in ("tick_lower", "tick_upper", "liquidity")}}


def first_position_divergence(baseline_ledger, baseline_history, candidate_ledger, candidate_history, scale, start):
    stamps = {start}
    for ledger in (baseline_ledger, candidate_ledger):
        stamps.update(row[0] for row in ledger if row[0] >= start and key_is_primary(row[1]) and row[1][3] == scale)
    for history in (baseline_history, candidate_history):
        stamps.update(row["ts"] for row in history if row["ts"] >= start and row["slot"] == "main")
    for stamp in sorted(stamps):
        old = ledger_position_at(baseline_ledger, baseline_history, stamp, scale)
        new = ledger_position_at(candidate_ledger, candidate_history, stamp, scale)
        # Action kind alone is not a current-position difference.
        if (old["pool"], old["position"]) != (new["pool"], new["position"]):
            return {"ts": stamp, "iso": iso(stamp), "baseline": old, "candidate": new}
    return None


def read_checks(path):
    return [json.loads(line) for line in path.open() if line.strip()]


def baseline_check_index(directory, start):
    """Reuse the original pre-dedup events plus accepted decision receipts."""
    index = defaultdict(list)
    with (directory / "management-events.jsonl").open("rb") as handle:
        for line in handle:
            if b'"key":["main",' not in line or b'"primary"' not in line:
                continue
            row = json.loads(line)
            if row["ts"] >= start and key_is_primary(row.get("key")) and (
                    row["kind"] == "holds" or row["kind"].startswith("refused_")):
                index[(row["ts"], tuple(row["key"]))].append(row)
    for row in json.loads((directory / "full-decisions.json").read_text()):
        if row["ts"] >= start and key_is_primary(row.get("key")):
            index[(row["ts"], tuple(row["key"]))].append(row)
    return index


def fallback_groups(checks):
    """Consecutive actual fallback CHECKS; no invented mode between checks."""
    groups, current = [], []
    def finish():
        if not current:
            return
        estimates = [receipt["payback"] for row in current for receipt in row["receipts"]
                     if (receipt.get("payback") or {}).get("window") == "in_range_fallback"]
        hours = [value["hours"] for value in estimates if value.get("hours") is not None]
        groups.append({"first_check": current[0]["ts"], "last_check": current[-1]["ts"],
            "first_iso": current[0]["iso"], "last_iso": current[-1]["iso"], "checks": len(current),
            "position_id": current[0]["before"]["position_id"],
            "hours_min": min(hours) if hours else None, "hours_max": max(hours) if hours else None,
            "hours_unavailable": sum(value.get("hours") is None for value in estimates),
            "reasons": dict(Counter(receipt["refusal_detail"] for row in current for receipt in row["receipts"]
                         if (receipt.get("payback") or {}).get("window") == "in_range_fallback")),
            "first_receipts": current[0]["receipts"], "last_receipts": current[-1]["receipts"]})
    for row in checks:
        fallback = any((receipt.get("payback") or {}).get("window") == "in_range_fallback" for receipt in row["receipts"])
        adjacent = current and row["ts"] - current[-1]["ts"] <= 300 and row["before"]["position_id"] == current[-1]["before"]["position_id"]
        if not fallback or (current and not adjacent):
            finish(); current = []
        if fallback:
            current.append(row)
    finish()
    return groups


def analyse_actual(output, baseline, long_reference):
    analysis = output / "analysis"
    analysis.mkdir()
    old_ledger = json.loads((baseline / "full-ledger.json").read_text())
    old_history = json.loads((baseline / "global-slot-switches.json").read_text())
    index = baseline_check_index(baseline, TRACE_START)
    new_ledger = json.loads((output / "oos24/ledger.json").read_text())
    new_history = json.loads((output / "oos24/active-history.json").read_text())
    checks = read_checks(output / "oos24/checkpoints.jsonl")
    events = read_checks(output / "oos24/position-events.jsonl")
    reference = json.loads(long_reference.read_text())
    result = {"baseline": str(baseline), "scales": {}, "definitions": {
        "position_divergence": "first differing active pool/bounds/liquidity after applying each recorded ledger timestamp",
        "estimate_divergence": "first matching actual check with different common estimate fields; additive diagnostics excluded",
        "fallback_groups": "consecutive actual fallback checks, not continuous unobserved strategy state"}}
    all_long, all_fallback = [], []
    for scale in SCALES:
        selected = [row for row in checks if row["before"]["is_active"] and row["before"]["key"][3] == scale]
        first_position = first_position_divergence(old_ledger, old_history, new_ledger, new_history, scale, TRACE_START)
        if first_position is not None:
            first_position["candidate_checks"] = [row for row in selected if row["ts"] == first_position["ts"]]
            key = ("main", first_position["baseline"]["pool"], "primary", scale)
            first_position["baseline_checks"] = index.get((first_position["ts"], key), [])
        first_estimate = None
        for row in selected:
            previous = index.get((row["ts"], tuple(row["before"]["key"])), [])
            old_estimates = [receipt for receipt in previous if receipt.get("payback") is not None]
            new_estimates = [receipt for receipt in row["receipts"] if receipt.get("payback") is not None]
            if not old_estimates or not new_estimates:
                continue
            fields = ("fee_per_hour", "divergence_per_hour", "net_per_hour", "cost_usd", "hours")
            if any(old_estimates[0]["payback"].get(field) != new_estimates[0]["payback"].get(field) for field in fields):
                first_estimate = {"ts": row["ts"], "iso": row["iso"], "baseline": old_estimates,
                                  "candidate": row}
                break
        longest = max((row for row in reference["intervals"] if row["scale"] == scale), key=lambda row: row["end"] - row["start"])
        long_checks = [row for row in selected if longest["start"] <= row["ts"] <= longest["end"] and
                       row["before"]["position_id"] == longest["position"]]
        opening = [row for row in events if row["key"][3] == scale and row["position_id"] == longest["position"]
                   and row["ts"] == longest["start"] and row["in_range"] is False]
        assert opening, "missing exact long-OOR crossing event"
        fallback = [row for row in selected if any((receipt.get("payback") or {}).get("window") == "in_range_fallback" for receipt in row["receipts"])]
        result["scales"][scale] = {"first_position_divergence": first_position, "first_estimate_divergence": first_estimate,
            "longest_oor": {**longest, "start_iso": iso(longest["start"]), "end_iso": iso(longest["end"]),
                "seconds": longest["end"] - longest["start"], "opening_event": opening[-1], "checks": len(long_checks),
                "fallback_groups": fallback_groups(long_checks), "first_check": long_checks[0], "last_check": long_checks[-1]},
            "all_fallback_groups": fallback_groups(selected)}
        all_long.extend(("oos24-longest-oor", row) for row in long_checks)
        all_fallback.extend(("oos24-fallback", row) for row in fallback)
    for name, rows in (("long-oor-checkpoints", all_long), ("fallback-checkpoints", all_fallback)):
        (analysis / f"{name}.jsonl").write_bytes(b"".join(H.encoded({"case": case, **row}) for case, row in rows))
        csv_rows(analysis / f"{name}.csv", rows)
    H.write_json(analysis / "summary.json", result)
    return result


def worker(args):
    sys.dont_write_bytecode = True
    source, output = H.local_path(args.source, area=True), H.local_path(args.output, area=True)
    if output.exists() or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("output must be a new separate local directory")
    cfg_demo, cfg_oos = H.local_path(args.demo_config), H.local_path(args.oos_config)
    frozen_before = H.manifest(source)
    output.mkdir(parents=True)
    H.write_json(output / "source-manifest.json", frozen_before)
    H.clone_tree(source, output / "state")
    for label, cfg in (("demo", cfg_demo), ("oos24", cfg_oos)):
        H.clone_tree(cfg, output / f"config-{label}")
    state_dir = output / "state"
    saved = json.loads((state_dir / "runner_state.json").read_text())
    real_end, start = int(saved["engine_now"]), int(saved["start_ts"])
    end = real_end if args.smoke_until is None else args.smoke_until
    if args.smoke_until is not None and not start < end <= start + HOUR:
        raise ValueError("smoke must remain within the first source hour")
    fork = TRACE_START - 1 if args.smoke_until is None else start
    journal = [json.loads(line) for line in (state_dir / "journal.jsonl").open() if line.strip()]
    if max(row["t"] for row in journal) > real_end:
        raise ValueError("frozen journal exceeds real cutoff")
    H.write_json(output / "journal-order.json", journal)
    offline = H.offline_guard()
    sys.path.insert(0, str(ROOT / "src"))
    from lpbot.ops import runner as module
    from lpbot.paper.management import BookTrail
    trace_ref = {"trace": None, "phase": "prefix", "started": time.perf_counter(), "progress": time.perf_counter()}
    install_tracing(module, trace_ref)
    runner = module.PaperRunner(state_dir, cfg_dir=output / "config-demo", clock=lambda: end,
                                rpc_factory=offline, hyper_rpc_factory=offline)
    summary = {"outcome": "running", "smoke": args.smoke_until is not None, "real_end": real_end,
               "financial_end": end, "fork": fork, "cases": {}}
    traces = []
    started = time.perf_counter()
    demo_end = None
    try:
        runner._open()  # Load FULL catalogue before causal prefix filtering.
        prefix_rows = [row for row in journal if row["t"] <= fork]
        initial_prefix = next((row.get("initial_journal_prefix", 0) for row in journal if row.get("kind") == "owner"), 0)
        if initial_prefix and not any(row.get("kind") == "owner" for row in prefix_rows):
            raise ValueError("unsupported nonzero owner barrier before first prefix owner")
        (state_dir / "journal.jsonl").write_bytes(b"".join(H.encoded(row) for row in prefix_rows))
        before_prefix = time.perf_counter()
        with H.deadline(args.max_seconds):
            prefix = runner.build_engine(until=fork)
        prefix_s = time.perf_counter() - before_prefix
        (state_dir / "journal.jsonl").write_bytes(b"".join(H.encoded(row) for row in journal))
        prefix_fp = H.digest_bytes(H.encoded(prefix.fingerprint()))
        if args.smoke_until is None:
            stored_prefix = json.loads((H.local_path(args.oos_reference, area=True).parent / "summary.json").read_text())
            assert prefix_fp == stored_prefix["prefix_full_fingerprint_sha256"], "common prefix fingerprint mismatch"
        summary.update(prefix_s=prefix_s, prefix_fingerprint=prefix_fp)
        for label, reference in (("demo", args.demo_reference), ("oos24", args.oos_reference)):
            case_dir = output / label
            case_dir.mkdir()
            trace = CheckTrace(case_dir, TRACE_START if args.smoke_until is None else start)
            traces.append(trace)
            trace_ref.update(trace=trace, phase=label)
            case_started = time.perf_counter()
            remaining = args.max_seconds - prefix_s
            if remaining <= 0:
                raise TimeoutError("supplement prefix exhausted full-replay time limit")
            with H.deadline(remaining):
                engine = H.clone_engine(prefix)
                apply_variant(engine, output / f"config-{label}")
                trace.emit_position(engine, max(fork, trace.start), "prefix")
                H.replay_tail(runner, engine, [row for row in journal if row["t"] <= end], fork, end, module)
                fp = engine.fingerprint()
                fingerprint = H.digest_bytes(H.encoded(fp))
                if args.smoke_until is None:
                    expected = H.file_hash(H.local_path(reference, area=True)) if label == "demo" else json.loads(H.local_path(reference, area=True).read_text())["full_fingerprint_sha256"]
                    H.write_json(case_dir / "financial-fingerprint-check.json", {"actual": fingerprint, "expected": expected,
                                 "matched": fingerprint == expected})
                    if fingerprint != expected:
                        H.write_json(case_dir / "mismatched-full-fingerprint.json", fp)
                        raise AssertionError(f"{label} final financial fingerprint mismatch")
                    if label == "demo":
                        from lpbot.paper.ledger import BookKey
                        key = BookKey("main", engine._active["main"], "primary", "dust")
                        key_text = repr(tuple(key))
                        old_books = json.loads((H.local_path(args.baseline_dir, area=True) / "full-books.json").read_text())
                        old_management = json.loads((H.local_path(args.baseline_dir, area=True) / "full-management.json").read_text())
                        book_state = H.plain(fp["books"][tuple(key)])
                        wall_state = H.plain(vars(engine._management.trails[key]))
                        assert book_state == old_books[key_text], H.first_mismatch(old_books[key_text], book_state)
                        assert wall_state == old_management["trails"][key_text], H.first_mismatch(old_management["trails"][key_text], wall_state)
                        H.write_json(case_dir / "real-dust-history.json", {"book": book_state, "legacy_wall_trail": wall_state,
                            "warmed_fallback_trail": engine._management.fallback_trails[key],
                            "baseline_book_equal": True, "baseline_wall_trail_equal": True,
                            "book_sha256": H.digest_bytes(H.encoded(book_state)), "wall_trail_sha256": H.digest_bytes(H.encoded(wall_state))})
                        summary["actual_dust_baseline_book_equal"] = True
                        summary["actual_dust_baseline_wall_trail_equal"] = True
                        del old_books, old_management
                del fp
                ledger = [[entry.ts, list(entry.key), entry.kind, H.plain(entry.data)] for entry in engine.ledger.entries]
                H.write_json(case_dir / "ledger.json", ledger)
                H.write_json(case_dir / "decisions.json", engine.decisions)
                H.write_json(case_dir / "active-history.json", engine.slot_active_history)
                H.write_json(case_dir / "target-final.json", target_at(module, engine, end))
                H.write_json(case_dir / "end-main-state.json", {scale: position_frame(engine, engine._book("main", engine._active["main"], "primary", scale)) for scale in SCALES})
                trace.close()
                checks = [json.loads(line) for line in (case_dir / "checkpoints.jsonl").open()]
                csv_rows(case_dir / "checkpoints.csv", ((label, row) for row in checks))
                summary["cases"][label] = {"financial_fingerprint_sha256": fingerprint, "reference_matched": args.smoke_until is None,
                    "tail_with_clone_s": time.perf_counter() - case_started,
                    "complete_replay_s": prefix_s + time.perf_counter() - case_started,
                    "events": engine.n_events, "checks": dict(trace.counts),
                    "checkpoints_sha256": H.file_hash(case_dir / "checkpoints.jsonl")}
                if label == "demo":
                    demo_end = engine
                trace_ref["trace"] = None
                print(json.dumps({"phase": label, **summary["cases"][label]}), flush=True)
        assert H.digest_bytes(H.encoded(prefix.fingerprint())) == prefix_fp
        summary["prefix_unchanged"] = True
        if args.smoke_until is not None:
            assert summary["cases"]["demo"]["financial_fingerprint_sha256"] == summary["cases"]["oos24"]["financial_fingerprint_sha256"]
        else:
            trace_ref["phase"] = "actual_artifact_analysis"
            analyse_actual(output, H.local_path(args.baseline_dir, area=True), H.local_path(args.oos_reference, area=True))
            real_demo_fp = H.digest_bytes(H.encoded(demo_end.fingerprint()))
            hypo_dir = output / "hypothetical"
            hypo_dir.mkdir()
            trace = CheckTrace(hypo_dir, real_end)
            traces.append(trace)
            future_rows = []
            hypo_started = time.perf_counter()
            with H.deadline(args.max_seconds):
                for stamp in hypothesis_times(real_end):
                    trace_ref["phase"] = "hypothetical_independent_probe"
                    row = independent_probe(demo_end, stamp, trace, trace_ref)
                    future_rows.append(row)
                    H.write_json(hypo_dir / f"probe-{stamp}.json", row)
                    print(json.dumps({"phase": "hypothetical_probe", "ts": stamp, "receipts": row["receipts"]}), flush=True)
                    gc.collect()
            H.write_json(hypo_dir / "probes.json", future_rows)
            (hypo_dir / "probes.jsonl").write_bytes(b"".join(H.encoded(row) for row in future_rows))
            csv_rows(hypo_dir / "probes.csv", (("hypothetical", row) for row in future_rows))
            summary["hypothetical_s"] = time.perf_counter() - hypo_started
            assert H.digest_bytes(H.encoded(demo_end.fingerprint())) == real_demo_fp
            summary["real_demo_end_unchanged_after_probes"] = True
        summary["outcome"] = "smoke_complete" if args.smoke_until is not None else "complete"
    except Exception as exc:
        summary.update(outcome="timeout" if isinstance(exc, TimeoutError) else "error", error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
    finally:
        trace_ref["trace"] = None
        for trace in traces:
            trace.close()
        runner.close()
        summary["source_unchanged"] = frozen_before == H.manifest(source)
        if not summary["source_unchanged"]:
            summary.update(outcome="error", source_error="frozen source changed")
        summary["total_worker_s"] = time.perf_counter() - started
        H.write_json(output / "summary.json", summary)
        print(json.dumps({key: summary.get(key) for key in ("outcome", "error", "prefix_s", "total_worker_s", "source_unchanged")}), flush=True)
    return 0 if summary["outcome"] in ("complete", "smoke_complete") else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=H.AREA / "source")
    parser.add_argument("--demo-config", type=Path, default=H.AREA / "rootworkerprep/demo")
    parser.add_argument("--oos-config", type=Path, default=H.AREA / "rootworkerprep/research-oos")
    parser.add_argument("--demo-reference", type=Path, default=H.AREA / "demo/full-fingerprint.json")
    parser.add_argument("--oos-reference", type=Path, default=H.AREA / "research-oos/research-24.json")
    parser.add_argument("--baseline-dir", type=Path, default=H.AREA / "parity-baseline")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-seconds", type=float, default=1200)
    parser.add_argument("--smoke-until", type=int)
    args = parser.parse_args()
    if not 0 < args.max_seconds <= 1200:
        parser.error("max-seconds must be in (0,1200]")
    return worker(args)


if __name__ == "__main__":
    raise SystemExit(main())
