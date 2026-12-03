#!/usr/bin/env python3
"""Offline comparison of real, already-booked daily cap totals; no chain re-verification.

The exact Caps, SendGuard and _iso AST definitions are loaded from each sender.py,
with stdlib imports only. This runs their real accounting methods without importing
the Sender, RPC, signing or Keychain modules. All runtime copies stay in .e2fix/.
The input is deliberately private and is never embedded in the public JSON report.
"""
from __future__ import annotations

import argparse
import ast
import collections
import hashlib
import json
import os
import subprocess
import sys
import types
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SENDER = "src/lpbot/exec/sender.py"
SELECTED_NAMES = {"Caps", "SendGuard", "SendRefused", "CapExceeded", "_iso"}
SELECTED_CONSTANTS = {"PAUSE_FILE", "AUDIT_FILE"}
ALLOWED_IMPORTS = {
    "__future__", "collections.abc", "dataclasses", "datetime", "json", "os", "pathlib", "time"
}
SCOPE = (
    "Replays existing audit ledger values through the actual SendGuard accounting methods only. "
    "It does not call Sender.reconcile_returns or verified_returns and is not scheme-C chain re-verification."
)
LIMITATIONS = [
    "The snapshot has no receipt blockHash, parentHash or transactionIndex evidence.",
    "The snapshot has no raw historical balanceOf responses or latest balances with read timestamps.",
    "Receipt logs, token prices and historical/current balance reads cannot be reconstructed completely.",
    "Existing returned_usd values are retained; scheme-C validity of historical credits is not proven.",
    "Complete-snapshot totals use later ledger knowledge; day-end-prefix totals use only records written by that UTC day end.",
    "Dates after the last audit event are empty-ledger dates, not proof of no external or unlogged activity.",
]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_output(*args: str) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=ROOT, check=True, capture_output=True, text=True,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout


def within_root(path: Path) -> Path:
    path = path.resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError("all writable and snapshot paths must stay in the worktree")
    return path


def load_guard(source: str, label: str):
    """Compile actual, unmodified accounting definitions, excluding all product imports."""
    tree = ast.parse(source, filename=f"{label}:{SENDER}")
    selected = []
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            if all(alias.name in ALLOWED_IMPORTS for alias in node.names):
                selected.append(node)
        elif isinstance(node, ast.ImportFrom):
            if node.module in ALLOWED_IMPORTS:
                selected.append(node)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in SELECTED_NAMES:
            selected.append(node)
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            assigned = {target.id for target in node.targets if isinstance(target, ast.Name)}
            if assigned and assigned <= SELECTED_CONSTANTS:
                selected.append(node)
    if names != SELECTED_NAMES:
        raise ValueError(f"{label}: expected accounting definitions not found")
    module = types.ModuleType(f"e2_ledger_{label}")
    sys.modules[module.__name__] = module  # dataclasses resolves the definition's module
    compiled = ast.Module(body=selected, type_ignores=[])
    exec(compile(compiled, filename=f"{label}:{SENDER}", mode="exec"), module.__dict__)
    methods = ("gross_spent_today", "returned_today", "spent_today", "booking_days")
    for name in methods:
        if not callable(getattr(module.SendGuard, name, None)):
            raise ValueError(f"{label}: SendGuard.{name} unavailable")
    return module.SendGuard, sha256(ast.dump(compiled, include_attributes=False).encode())


def parse_snapshot(data: bytes) -> tuple[list[dict], list[bytes]]:
    lines = [line for line in data.splitlines(keepends=True) if line.strip()]
    rows = [json.loads(line) for line in lines]
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("audit snapshot must contain JSON objects")
    for row in rows:
        if not isinstance(row.get("ts"), (int, float)) or not isinstance(row.get("iso"), str):
            raise ValueError("audit snapshot has an event without a usable ts/iso")
        if datetime.fromtimestamp(row["ts"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") != row["iso"]:
            raise ValueError("audit snapshot has inconsistent ts and iso")
    return rows, lines


def snapshot_stats(rows: list[dict]) -> dict:
    events = collections.Counter(row.get("event", "missing") for row in rows)
    returns = [row for row in rows if row.get("event") == "returned"]
    mined = [row for row in rows if row.get("event") == "mined"]
    broadcasts = {row["bid"]: row for row in rows if row.get("event") == "broadcast" and row.get("bid")}
    chain_by_hash = {}
    last_broadcast = None
    for row in rows:
        if row.get("event") == "broadcast":
            last_broadcast = row
        elif row.get("event") == "sent" and row.get("tx_hash"):
            broadcast = broadcasts.get(row.get("bid"))
            if broadcast is None and last_broadcast is not None and not last_broadcast.get("bid") \
                    and last_broadcast.get("desc") == row.get("desc"):
                broadcast = last_broadcast
            if broadcast is not None:
                chain_by_hash[row["tx_hash"]] = broadcast.get("chain")
            last_broadcast = None
    chain_blocks = collections.defaultdict(set)
    unknown_chain = 0
    for row in mined:
        chain = chain_by_hash.get(row.get("tx_hash"))
        if chain is None:
            unknown_chain += 1
        if row.get("tx_hash") and row.get("block") is not None:
            chain_blocks[chain, row["block"]].add(row["tx_hash"])
    shared_blocks = [hashes for hashes in chain_blocks.values() if len(hashes) > 1]
    keys = {
        event: sorted({key for row in rows if row.get("event", "missing") == event for key in row})
        for event in sorted(events)
    }
    return {
        "records": len(rows),
        "events": dict(sorted(events.items())),
        "record_dates_utc": dict(sorted(collections.Counter(row["iso"][:10] for row in rows).items())),
        "first_event_utc": min((row["iso"] for row in rows), default=None),
        "last_event_utc": max((row["iso"] for row in rows), default=None),
        "keys_by_event": keys,
        "mined": {
            "successful_records": sum(row.get("status") == 1 for row in mined),
            "with_bid": sum(bool(row.get("bid")) for row in mined),
            "with_day": sum(bool(row.get("day")) for row in mined),
        },
        "same_block_sample_coverage": {
            "same_chain_block_groups_with_multiple_sent_transactions": len(shared_blocks),
            "transactions_in_shared_chain_blocks": sum(len(hashes) for hashes in shared_blocks),
            "max_sent_transactions_per_chain_block": max((len(hashes) for hashes in chain_blocks.values()), default=0),
            "mined_records_without_reconstructed_chain": unknown_chain,
            "scope": "Structural chain/block grouping only; the audit does not persist a signer wallet field.",
        },
        "returns": {
            "unique_transactions": len({row.get("tx_hash") for row in returns}),
            "positive_records": sum(float(row.get("returned_usd") or 0) > 0 for row in returns),
            "unverified_records": sum(bool(row.get("unverified")) for row in returns),
            "archive_records": sum(bool(row.get("archive")) for row in returns),
            "short_records": sum(bool(row.get("short")) for row in returns),
            "recheck_records": sum("recheck" in row for row in returns),
            "transfer_records": sum(len(row.get("transfers") or []) for row in returns),
            "transfer_keys": sorted({key for row in returns for item in row.get("transfers") or [] for key in item}),
        },
        "chain_evidence_present": {
            field: sum(field in row for row in rows)
            for field in ("blockHash", "parentHash", "transactionIndex", "block_hash", "parent_hash",
                          "latest", "latest_balance", "balances", "block_balances")
        },
    }


def totals(guard) -> dict:
    return {
        "gross_usd": guard.gross_spent_today(),
        "returned_usd": guard.returned_today(),
        "net_usd": guard.spent_today(),
    }


def replay(guard_class, label: str, rows: list[dict], lines: list[bytes], start: date, end: date) -> dict:
    private = within_root(ROOT / ".e2fix" / "replay" / label)
    complete = private / "complete_snapshot"
    prefix = private / "day_end_prefix"
    for state_dir in (complete, prefix):
        state_dir.mkdir(parents=True, exist_ok=True)
    full_bytes = b"".join(lines)
    (complete / "exec_audit.jsonl").write_bytes(full_bytes)
    result = {"complete_snapshot": [], "day_end_prefix": []}
    day = start
    while day <= end:
        day_end = datetime.combine(day, time(23, 59, 59), timezone.utc).timestamp()
        visible = [(row, line) for row, line in zip(rows, lines) if row["ts"] <= day_end]
        (prefix / "exec_audit.jsonl").write_bytes(b"".join(line for _, line in visible))
        for mode, state_dir, input_rows in (
            ("complete_snapshot", complete, rows),
            ("day_end_prefix", prefix, [row for row, _ in visible]),
        ):
            guard = guard_class(state_dir, clock=lambda now=day_end: now)
            result[mode].append({
                "day_utc": day.isoformat(),
                "clock_utc": datetime.fromtimestamp(day_end, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "input_records": len(input_rows),
                "in_flight_records": len(guard.in_flight()),
                **totals(guard),
            })
        day += timedelta(days=1)
    return result


def compare(baseline: dict, current: dict) -> dict:
    result = {}
    for mode in baseline:
        daily = []
        if len(baseline[mode]) != len(current[mode]):
            raise ValueError("daily replay length mismatch")
        for old, new in zip(baseline[mode], current[mode]):
            if old["day_utc"] != new["day_utc"]:
                raise ValueError("daily replay date mismatch")
            delta = {key: new[key] - old[key] for key in ("gross_usd", "returned_usd", "net_usd")}
            daily.append({"day_utc": old["day_utc"], "baseline": old, "current": new, "delta": delta})
        result[mode] = {
            "days": daily,
            "changed_days": sum(any(abs(value) > 1e-9 for value in row["delta"].values()) for row in daily),
            "less_conservative_net_days": sum(row["delta"]["net_usd"] < -1e-9 for row in daily),
        }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="ba43852")
    parser.add_argument("--snapshot", type=Path, default=ROOT / ".e2fix/exec_audit.snapshot.jsonl")
    parser.add_argument("--capture-source", type=Path,
                        help="read source once into a NEW private snapshot; never overwrite an existing snapshot")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 10, 17))
    parser.add_argument("--end", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument("--output", type=Path, default=ROOT / "reports/e2fix-ledger-replay.json")
    args = parser.parse_args()
    if args.end < args.start:
        parser.error("end must not be before start")
    snapshot = within_root(args.snapshot)
    output = within_root(args.output)
    if args.capture_source:
        snapshot.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with snapshot.open("xb") as file:
            file.write(args.capture_source.read_bytes())
        snapshot.chmod(0o400)
    data = snapshot.read_bytes()
    rows, lines = parse_snapshot(data)
    old_commit = git_output("rev-parse", "--verify", f"{args.baseline}^{{commit}}").strip()
    baseline_source = git_output("show", f"{old_commit}:{SENDER}")
    current_source = (ROOT / SENDER).read_text()
    baseline_guard, baseline_defs_hash = load_guard(baseline_source, "baseline")
    current_guard, current_defs_hash = load_guard(current_source, "current")
    baseline = replay(baseline_guard, "baseline", rows, lines, args.start, args.end)
    current = replay(current_guard, "current", rows, lines, args.start, args.end)
    if snapshot.read_bytes() != data:
        raise ValueError("private input snapshot changed during replay")
    comparisons = compare(baseline, current)
    report = {
        "schema": "e2fix-cap-ledger-replay-v1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scope": SCOPE,
        "period": {"start_utc": args.start.isoformat(), "end_utc": args.end.isoformat()},
        "input": {
            "snapshot": str(snapshot.relative_to(ROOT)), "sha256": sha256(data), "bytes": len(data),
            **snapshot_stats(rows),
        },
        "code": {
            "baseline_commit": old_commit,
            "current_head": git_output("rev-parse", "HEAD").strip(),
            "baseline_sender_sha256": sha256(baseline_source.encode()),
            "current_sender_sha256": sha256(current_source.encode()),
            "baseline_accounting_definitions_sha256": baseline_defs_hash,
            "current_accounting_definitions_sha256": current_defs_hash,
            "definitions_identical": baseline_defs_hash == current_defs_hash,
            "load_method": "stdlib-only AST extraction of unmodified Caps/SendGuard/_iso and exception definitions",
        },
        "comparison": comparisons,
        "limitations": LIMITATIONS,
        "private_snapshot_unchanged": True,
        "network_rpc_calls": 0,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    summary = {
        "report": str(output.relative_to(ROOT)),
        "snapshot_sha256": report["input"]["sha256"],
        "records": len(rows),
        "period": report["period"],
        "changed_days": {mode: value["changed_days"] for mode, value in comparisons.items()},
        "less_conservative_net_days": {
            mode: value["less_conservative_net_days"] for mode, value in comparisons.items()
        },
        "scope": SCOPE,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return int(any(value["less_conservative_net_days"] for value in comparisons.values()))


if __name__ == "__main__":
    raise SystemExit(main())
