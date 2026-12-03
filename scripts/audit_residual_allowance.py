#!/usr/bin/env python3
"""Bounded, read-only historical approval audit; never signs or sends transactions.

The source is an explicit local copy of exec_audit.jsonl. Only public BSC
eth_getTransactionReceipt, eth_getBlockByNumber and allowance eth_call are used.
Each POST is reserved durably before dispatch. Existing same-source INTENTs
forbid reruns; an explicit replacement public source retains the total budget.
Reports and request ledgers contain structured projections, never raw RPC errors.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".e1"
SNAPSHOT = LOCAL / "exec_audit.snapshot.jsonl"
METADATA = LOCAL / "snapshot-metadata.json"
REPORT = ROOT / "reports/e1-historical-audit.json"
LEDGER = LOCAL / "read-only-rpc-ledger.jsonl"
ENDPOINT = "https://bsc-rpc.publicnode.com"
MAX_POSTS = 60
APPROVAL_TOPIC = "0x8c5be1e5ebec7d5bd14f71427d1e84f3dd0314c0f7b2291e5b200ac8c7c3b925"
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}\Z")
HASH = re.compile(r"0x[0-9a-fA-F]{64}\Z")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path, value):
    path.parent.mkdir(exist_ok=True)
    temporary = LOCAL / (path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        json.dump(value, output, indent=2, sort_keys=True)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    fsync_dir(path.parent)


def addr(value):
    return value.lower() if isinstance(value, str) and ADDRESS.fullmatch(value) else None


def ident(kind, value):
    return kind + "_" + hashlib.sha256(value.lower().encode()).hexdigest()[:16]


def safe_enum(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value) else None


def reason_category(record):
    if record.get("stage") == "live_open_caps":
        return "live_open_caps_refused"
    text = " ".join(str(record.get(key, "")) for key in ("reason", "reasons", "error")).lower()
    for text_fragment, category in (
        ("price slippage", "price_slippage_preflight"),
        ("transaction too old", "expired_transaction_preflight"),
        ("state unknown", "broadcast_state_unknown"),
        ("no receipt", "receipt_missing"),
        ("on-chain revert", "on_chain_revert"),
        ("residual allowance", "residual_allowance"),
    ):
        if text_fragment in text:
            return category
    return "unclassified_structured_reason"


def config_role(value):
    """Attach only public configuration roles, preserving opaque address aliases."""
    bsc = (ROOT / "config/chains.yaml").read_text().split("\nrobinhood:", 1)[0]
    for key in ("npm", "router", "wrapped_native", "stables"):
        match = re.search(r"^\s+" + key + r":([^\n]+)", bsc, re.M)
        if match and value in {address.lower() for address in re.findall(r"0x[0-9a-fA-F]{40}", match[1])}:
            return "bsc_" + key
    return "not_named_in_chain_config"


def source_copy():
    LOCAL.mkdir(exist_ok=True)
    if SNAPSHOT.exists():
        return
    source = ROOT.parent / "m4/live_state/exec_audit.jsonl"
    before = source.stat()
    raw = source.read_bytes()
    after = source.stat()
    with SNAPSHOT.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    atomic_json(METADATA, {
        "copied_at_utc": utc_now(), "sha256": hashlib.sha256(raw).hexdigest(),
        "byte_count": len(raw), "line_count": len(raw.splitlines()),
        "source_stat_stable": (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
    })
    fsync_dir(LOCAL)


def inspect_history():
    source_copy()
    raw = SNAPSHOT.read_bytes()
    metadata = json.loads(METADATA.read_text())
    if metadata["sha256"] != hashlib.sha256(raw).hexdigest():
        raise ValueError("snapshot_digest_mismatch")
    records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    tokens, spenders, wallets, chains = set(), set(), set(), set()
    explicit_pairs = set()
    failures, broadcasts, anomalies = [], [], []
    pending = None
    mined = {r["tx_hash"].lower(): r for r in records if r.get("event") == "mined" and isinstance(r.get("tx_hash"), str)}
    for line, record in enumerate(records, 1):
        chain = safe_enum(record.get("chain"))
        if chain:
            chains.add(chain)
        if addr(record.get("wallet")):
            wallets.add(addr(record["wallet"]))
        if addr(record.get("token")):
            tokens.add(addr(record["token"]))
        if addr(record.get("spender")):
            spenders.add(addr(record["spender"]))
        if addr(record.get("token")) and addr(record.get("spender")):
            explicit_pairs.add((addr(record["token"]), addr(record["spender"])))
        for transfer in record.get("transfers", []):
            if addr(transfer.get("token")):
                tokens.add(addr(transfer["token"]))
        event = record.get("event")
        if event in ("pause", "refused"):
            pause_context = re.search(r"live follower (open|rebalance|exit|swap) failed after (\d+) broadcast", str(record.get("reason", "")))
            failures.append({
                "source_line": line, "event": event,
                "timestamp_utc": record.get("iso"), "timestamp_unix": record.get("ts"),
                "stage": safe_enum(record.get("stage")), "kind": safe_enum(record.get("kind")),
                "reason_category": reason_category(record),
                **({"operation": pause_context[1], "previous_broadcasts": int(pause_context[2])} if pause_context else {}),
            })
        if event == "broadcast":
            if pending:
                anomalies.append({"source_line": line, "classification": "overlapping_unmatched_broadcast"})
            pending = (line, record)
            if record.get("kind") == "approve" and addr(record.get("to")):
                tokens.add(addr(record["to"]))
        elif event == "sent" and pending:
            broadcast_line, broadcast = pending
            tx_hash = record.get("tx_hash")
            matched = broadcast.get("desc") == record.get("desc")
            if broadcast.get("bid") is not None:
                matched = matched and broadcast["bid"] == record.get("bid")
            if not matched or not isinstance(tx_hash, str) or not HASH.fullmatch(tx_hash):
                anomalies.append({"source_line": line, "classification": "broadcast_sent_match_unproven"})
            else:
                broadcasts.append({"broadcast_line": broadcast_line, "sent_line": line,
                                   "broadcast": broadcast, "tx_hash": tx_hash.lower(),
                                   "mined": mined.get(tx_hash.lower())})
            pending = None
    if pending:
        anomalies.append({"source_line": pending[0], "classification": "broadcast_without_sent_hash"})
    approvals = [r for r in broadcasts if r["broadcast"].get("kind") == "approve"]
    plan = {
        "snapshot": metadata, "record_count": len(records),
        "event_counts": dict(sorted(Counter(r.get("event") for r in records).items())),
        "historical_pause_and_refused": failures,
        "history_link_anomalies": anomalies,
        "broadcast_sent_links": len(broadcasts), "approve_calls": len(approvals),
        "broadcast_mining": {
            "broadcast_count": sum(r.get("event") == "broadcast" for r in records),
            "sent_count": sum(r.get("event") == "sent" for r in records),
            "mined_count": len(mined),
            "sent_without_mined": sum(link["mined"] is None for link in broadcasts),
            "mined_status_counts": dict(sorted(Counter(str(r.get("status")) for r in mined.values()).items())),
            "all_broadcasts_linked_and_mined": not anomalies and len(broadcasts) == len(mined) and all(link["mined"] is not None for link in broadcasts),
        },
        "audit_token_count": len(tokens), "audit_spender_count": len(spenders),
        "audit_explicit_wallet_count": len(wallets), "audit_chains": sorted(chains),
        "audit_explicit_pair_count": len(explicit_pairs),
        "audit_inventory": {
            "tokens": [{"id": ident("token", value), "config_role": config_role(value)} for value in sorted(tokens)],
            "spenders": [{"id": ident("spender", value), "config_role": config_role(value)} for value in sorted(spenders)],
            "wallets": sorted(ident("wallet", value) for value in wallets),
            "explicit_pairs": [{"token_id": ident("token", token), "spender_id": ident("spender", spender),
                                "wallet_id": None, "allowance_raw": None,
                                "source_lines": [line for line, r in enumerate(records, 1) if addr(r.get("token")) == token and addr(r.get("spender")) == spender]}
                               for token, spender in sorted(explicit_pairs)],
        },
        "approval_broadcasts": [{"broadcast_source_line": row["broadcast_line"], "sent_source_line": row["sent_line"],
                                "chain": row["broadcast"]["chain"], "token_id": ident("token", addr(row["broadcast"]["to"])),
                                "tx_id": ident("tx", row["tx_hash"]), "mined_status": (row["mined"] or {}).get("status"),
                                "mined_block": (row["mined"] or {}).get("block")}
                               for row in approvals],
        "pair_recovery": "broadcast_sent_exact_desc_and_bid_if_present_then_receipt_from_and_erc20_approval_topics",
        "request_estimate": {"receipt": len({r["tx_hash"] for r in approvals}),
                             "latest_block": 1, "expected_allowance": "4_to_6", "maximum_http_posts": MAX_POSTS},
    }
    return plan, approvals, explicit_pairs, tokens, spenders, wallets


class ReadFailure(Exception):
    pass


class PublicReads:
    def __init__(self, ledger, endpoint, source_label, prior_records):
        self.ledger = ledger
        self.endpoint = endpoint
        self.source_label = source_label
        self.source_id = ident("public_source", endpoint)
        self.calls = sum(row.get("phase") == "INTENT" for row in prior_records)
        self.prior_tx_ids = {row.get("tx_id") for row in prior_records if row.get("phase") == "INTENT"}
        self.cross_source_repeated_transactions = 0

    def append(self, value):
        self.ledger.write(json.dumps(value, sort_keys=True) + "\n")
        self.ledger.flush()
        os.fsync(self.ledger.fileno())

    def call(self, method, params, projection):
        if method not in {"eth_getTransactionReceipt", "eth_getBlockByNumber", "eth_call"}:
            raise ReadFailure("method_not_allowlisted")
        if method == "eth_call" and not params[0].get("data", "").startswith("0xdd62ed3e"):
            raise ReadFailure("eth_call_not_allowance")
        if self.calls >= MAX_POSTS:
            raise ReadFailure("physical_request_budget_exhausted")
        self.calls += 1
        sequence = self.calls
        if projection.get("tx_id") in self.prior_tx_ids:
            self.cross_source_repeated_transactions += 1
        self.append({"phase": "INTENT", "sequence": sequence, "time": utc_now(),
                     "source": self.source_label, "source_id": self.source_id, "method": method, **projection})
        outcome = {"phase": "RESULT", "sequence": sequence, "time": utc_now(), "method": method}
        started = time.monotonic()
        result = None
        try:
            payload = json.dumps({"jsonrpc": "2.0", "id": sequence, "method": method, "params": params}).encode()
            run = subprocess.run([
                "curl", "-q", "--silent", "--show-error", "--request", "POST",
                "--header", "Content-Type: application/json", "--data-binary", "@-",
                "--retry", "0", "--max-time", "15", "--connect-timeout", "10",
                "--write-out", "\n%{http_code}", self.endpoint,
            ], input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=16, check=False)
            outcome["curl_exit_code"] = run.returncode
            raw, _, status = run.stdout.rpartition(b"\n")
            outcome["http_status"] = int(status) if status.isdigit() else None
            if run.returncode:
                outcome["classification"] = {5: "proxy_dns_failure", 6: "dns_failure", 7: "connect_failure",
                                               28: "timeout_unknown", 35: "tls_failure", 60: "tls_verification_failure"}.get(run.returncode, "transport_failure")
            elif outcome["http_status"] != 200:
                outcome["classification"] = "http_rate_limited" if outcome["http_status"] == 429 else "http_failure"
            else:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict) or parsed.get("id") != sequence:
                    outcome["classification"] = "rpc_envelope_invalid"
                elif isinstance(parsed.get("error"), dict):
                    code = parsed["error"].get("code")
                    outcome.update(classification="rpc_error", rpc_error_code=code if isinstance(code, int) else None)
                elif "result" not in parsed:
                    outcome["classification"] = "rpc_result_missing"
                else:
                    result = parsed["result"]
                    outcome["classification"] = "null_result" if result is None else "success"
                    if method == "eth_getTransactionReceipt" and isinstance(result, dict):
                        outcome["receipt_log_count"] = len(result.get("logs", []))
                    if method == "eth_call" and isinstance(result, str) and re.fullmatch(r"0x[0-9a-fA-F]{64}", result):
                        outcome["allowance_raw"] = str(int(result, 16))
        except subprocess.TimeoutExpired:
            outcome["classification"] = "outer_timeout_unknown"
        except (ValueError, UnicodeDecodeError):
            outcome["classification"] = "non_json_response"
        except Exception:
            outcome["classification"] = "local_read_failure"
        outcome["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        self.append(outcome)
        if outcome["classification"] not in ("success", "null_result"):
            raise ReadFailure(outcome["classification"])
        return result


def execute(endpoint=ENDPOINT, source_label="publicnode_bsc"):
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.path not in ("", "/") or not safe_enum(source_label)):
        raise ReadFailure("endpoint_must_be_plain_public_https_origin")
    plan, approvals, explicit_pairs, tokens, spenders, wallets = inspect_history()
    if plan["history_link_anomalies"] or plan["audit_chains"] != ["bsc"]:
        raise ReadFailure("history_requires_manual_resolution_before_network")
    report = {**plan, "measured_at_utc": utc_now(), "status": "in_progress",
              "http_post_intents": 0, "automatic_retries": 0, "timeout_seconds": 15,
              "receipts": [], "pairs": [], "all_current_allowances_zero": None,
              "unresolved": [], "report_addresses": "stable_sha256_aliases_only"}
    pairs = defaultdict(list)
    unique_receipts = {row["tx_hash"]: row for row in approvals}
    LOCAL.mkdir(exist_ok=True)
    with LEDGER.open("a+", encoding="utf-8") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        ledger.seek(0)
        prior_records = [json.loads(line) for line in ledger if line.strip()]
        prior_intents = [row for row in prior_records if row.get("phase") == "INTENT"]
        for row in prior_intents:
            prior_source_id = row.get("source_id") or (ident("public_source", ENDPOINT) if row.get("source") == "publicnode_bsc" else None)
            if prior_source_id == ident("public_source", endpoint):
                raise ReadFailure("existing_same_source_intents_refuse_repeat")
        if any(row.get("phase") == "RESULT" and row.get("classification") in ("success", "null_result") for row in prior_records):
            raise ReadFailure("partial_success_requires_explicit_offline_recovery")
        fsync_dir(LOCAL)
        rpc = PublicReads(ledger, endpoint, source_label, prior_records)
        report.update(source_alias=source_label, prior_http_post_intents=len(prior_intents),
                      source_replacement=bool(prior_intents))
        stop = None
        try:
            for completed, (tx_hash, link) in enumerate(unique_receipts.items(), 1):
                tx_id = ident("tx", tx_hash)
                receipt = rpc.call("eth_getTransactionReceipt", [tx_hash], {"tx_id": tx_id})
                record = {"tx_id": tx_id, "broadcast_source_line": link["broadcast_line"],
                          "sent_source_line": link["sent_line"], "approval_events": []}
                report["receipts"].append(record)
                if not isinstance(receipt, dict):
                    record["classification"] = "receipt_unavailable"
                    report["unresolved"].append({"tx_id": tx_id, "classification": record["classification"]})
                    continue
                token = addr(link["broadcast"].get("to"))
                wallet = addr(receipt.get("from"))
                mined = link.get("mined") or {}
                try:
                    block = int(receipt["blockNumber"], 16)
                    status = int(receipt["status"], 16)
                except (KeyError, ValueError, TypeError):
                    raise ReadFailure("receipt_status_or_block_invalid") from None
                if (receipt.get("transactionHash", "").lower() != tx_hash
                        or addr(receipt.get("to")) != token or wallet is None
                        or mined.get("block", block) != block
                        or mined.get("status", status) != status):
                    raise ReadFailure("receipt_audit_identity_mismatch")
                wallets.add(wallet)
                record.update(wallet_id=ident("wallet", wallet), token_id=ident("token", token),
                              block_number=block, receipt_status=status)
                for log in receipt.get("logs", []):
                    topics = log.get("topics", [])
                    if (addr(log.get("address")) != token or len(topics) != 3
                            or topics[0].lower() != APPROVAL_TOPIC):
                        continue
                    if not all(isinstance(t, str) and HASH.fullmatch(t) and t[2:26] == "0" * 24 for t in topics[1:]):
                        raise ReadFailure("approval_topic_address_invalid")
                    owner, spender = (addr("0x" + topic[-40:]) for topic in topics[1:])
                    if owner != wallet or not spender:
                        continue
                    data = log.get("data", "")
                    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", data):
                        raise ReadFailure("approval_amount_invalid")
                    key = ("bsc", wallet, token, spender)
                    pairs[key].append({"tx_id": tx_id, "broadcast_source_line": link["broadcast_line"]})
                    spenders.add(spender)
                    record["approval_events"].append({"spender_id": ident("spender", spender),
                                                       "amount_raw": str(int(data, 16))})
                record["classification"] = "approval_pair_recovered" if record["approval_events"] else "approval_spender_unrecoverable_from_receipt"
                if not record["approval_events"]:
                    report["unresolved"].append({"tx_id": tx_id, "classification": record["classification"]})
                if completed % 10 == 0:
                    print(json.dumps({"phase": "receipts", "completed": completed, "total": len(unique_receipts), "pairs": len(pairs)}), flush=True)
            # Legacy residual rows have no chain or wallet. Bind them only if all
            # historical approve receipts positively identify the same wallet.
            if len(wallets) == 1 and not report["unresolved"]:
                wallet = next(iter(wallets))
                for token, spender in explicit_pairs:
                    pairs[("bsc", wallet, token, spender)].append({"source": "legacy_residual_single_verified_wallet"})
            else:
                for token, spender in explicit_pairs:
                    if not any(t == token and s == spender for _, _, t, s in pairs):
                        report["unresolved"].append({"token_id": ident("token", token), "spender_id": ident("spender", spender), "classification": "legacy_residual_owner_unproven"})
            if rpc.calls + 1 + len(pairs) > MAX_POSTS:
                raise ReadFailure("recovered_pairs_exceed_physical_budget")
            header = rpc.call("eth_getBlockByNumber", ["latest", False], {"block_selector": "latest"})
            if not isinstance(header, dict) or not HASH.fullmatch(str(header.get("hash"))):
                raise ReadFailure("snapshot_header_invalid")
            block = int(header["number"], 16)
            report["allowance_snapshot"] = {"block_number": block, "block_hash": header["hash"].lower(),
                                            "timestamp_unix": int(header["timestamp"], 16)}
            for (chain, wallet, token, spender), evidence in sorted(pairs.items()):
                pair = {"chain": chain, "wallet_id": ident("wallet", wallet), "token_id": ident("token", token),
                        "token_config_role": config_role(token), "spender_config_role": config_role(spender),
                        "spender_id": ident("spender", spender), "evidence": evidence,
                        "allowance_raw": None, "zero": None}
                report["pairs"].append(pair)
                data = "0xdd62ed3e" + wallet[2:].rjust(64, "0") + spender[2:].rjust(64, "0")
                result = rpc.call("eth_call", [{"to": token, "data": data}, hex(block)],
                                  {"wallet_id": pair["wallet_id"], "token_id": pair["token_id"],
                                   "spender_id": pair["spender_id"], "block_number": block})
                if not isinstance(result, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", result):
                    raise ReadFailure("allowance_result_invalid")
                pair.update(allowance_raw=str(int(result, 16)), zero=int(result, 16) == 0)
        except ReadFailure as error:
            stop = str(error)
        finally:
            for (chain, wallet, token, spender), evidence in sorted(pairs.items()):
                if not any(r["wallet_id"] == ident("wallet", wallet) and r["token_id"] == ident("token", token)
                           and r["spender_id"] == ident("spender", spender) for r in report["pairs"]):
                    report["pairs"].append({"chain": chain, "wallet_id": ident("wallet", wallet),
                                            "token_id": ident("token", token), "spender_id": ident("spender", spender),
                                            "token_config_role": config_role(token), "spender_config_role": config_role(spender),
                                            "evidence": evidence, "allowance_raw": None, "zero": None})
            report.update(http_post_intents=rpc.calls, completed_at_utc=utc_now(),
                          explicit_cross_source_repeated_transaction_queries=rpc.cross_source_repeated_transactions,
                          recovered_pair_count=len(pairs), recovered_wallet_count=len(wallets),
                          recovered_token_count=len(tokens), recovered_spender_count=len(spenders))
            if stop:
                report["unresolved"].append({"classification": stop})
            complete = (not report["unresolved"] and len(report["receipts"]) == len(unique_receipts)
                        and bool(report["pairs"]) and all(pair["zero"] is not None for pair in report["pairs"]))
            report["status"] = "complete" if complete else "incomplete_unknown"
            report["all_current_allowances_zero"] = all(pair["zero"] for pair in report["pairs"]) if complete else None
            report["limitations"] = ["only_pairs_in_authorized_audit_snapshot", "successful_data_from_single_public_rpc_source",
                                     "numeric_block_bound_snapshot_not_continuous_monitoring",
                                     "no_transaction_lookup_or_calldata_inference", "addresses_projected_as_stable_aliases"]
            atomic_json(REPORT, report)
    print(json.dumps({key: report[key] for key in ("status", "http_post_intents", "recovered_pair_count", "recovered_wallet_count", "all_current_allowances_zero", "unresolved")}, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="perform bounded public read-only RPC requests")
    parser.add_argument("--endpoint", default=ENDPOINT, help="runtime-only plain public HTTPS origin; never written to reports")
    parser.add_argument("--source-label", default="publicnode_bsc", help="sanitized source alias for the durable ledger")
    options = parser.parse_args()
    if options.execute:
        execute(options.endpoint, options.source_label)
    else:
        plan, *_ = inspect_history()
        print(json.dumps({key: value for key, value in plan.items() if key != "historical_pause_and_refused"}, sort_keys=True))


if __name__ == "__main__":
    main()
