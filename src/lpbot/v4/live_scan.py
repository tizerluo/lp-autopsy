"""Live read-only shadow discovery scanner for Uniswap v4 (Robinhood) & PancakeSwap Infinity CL (BSC).

Designed as a strictly isolated sidecar:
  - Writes ONLY `<out>/v4_registry_<chain>.json`, `<out>/v4_snapshots_<chain>.json`, and `<out>/discovery_v4_<chain>.json`.
  - Never mutates v3 universe/discovery files, `m4/paper_state`, or `m4/live_state`.
  - Uses FREE public RPC for recent swap activity + Multicall3 state checkpoints + BSC `poolIdToPoolKey`;
    uses bounded HyperRPC chunks only for Robinhood `Initialize` lookups and caches all results persistently.

CLI:
  uv run --no-sync python -m lpbot.v4.live_scan --out ../m4/onchain_universe --chains bsc robinhood
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import sys
import time

from lpbot import config
from lpbot.chain import abi, secrets, snapshot
from lpbot.chain.rpc import Rpc
from lpbot.rotation import onchain_scan as OS
from lpbot.rotation import onchain_universe as OU
from lpbot.v4 import codec
from lpbot.v4.hooks import ZERO_ADDRESS, decode_infinity_parameters, is_dynamic_fee, is_safe_v4_pool
from lpbot.v4.scanner import filter_and_register_v4_pools, score_v4_pool, summarize_v4_activity, topics_for_protocol
from lpbot.v4.snapshot import v4_checkpoint_with_lpfee

HEAD_MARGIN = 100
V4_APR_METHOD = "v4_fee_growth_probe_v1"
DEFAULTS: dict = {
    "swap_window_blocks": {"robinhood": 1800, "bsc": 1800},
    "init_chunk_blocks": {"robinhood": 2_000_000, "bsc": 1_000_000},
    "max_backfill_chunks": 4,
    "min_swaps_active": 2,
    "max_active_pools": 60,
    "max_snap": 60,
    "keep_h": 36,
    "target_dt_h": 24,
    "min_dt_s": 600,
    "top_n": 20,
}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load(path: Path, default):
    try:
        return json.loads(path.read_text()) if path.exists() else default
    except (OSError, ValueError):
        return default


def _save(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    tmp.replace(path)


def _resolve_bsc_infinity_keys(
    rpc,
    pm: str,
    pool_ids: list[str],
    quotes: set[str],
    wrapped_native: str,
    *,
    allow_dynamic_fee: bool = True,
) -> tuple[dict[str, dict], dict[str, str]]:
    """Resolve BSC Infinity CL PoolKeys directly via FREE Multicall3 `poolIdToPoolKey(bytes32)`."""
    accepted: dict[str, dict] = {}
    rejected: dict[str, str] = {}
    qset = {q.lower() for q in quotes}
    for i in range(0, len(pool_ids), 60):
        chunk = pool_ids[i:i + 60]
        calls = [(pm, True, codec.enc_inf_pool_id_to_pool_key(pid)) for pid in chunk]
        _, _, res = snapshot.aggregate(rpc, calls)
        for pid, (ok_call, raw) in zip(chunk, res):
            if not ok_call or len(raw) < 2 + 64 * 6:
                rejected[pid] = "pool_key_unavailable"
                continue
            try:
                c0, c1, hooks_addr, key_pm, fee, params_hex = codec.dec_inf_pool_id_to_pool_key(raw)
                if key_pm != pm.lower():
                    rejected[pid] = "pool_manager_mismatch"
                    continue
                spacing, _ = decode_infinity_parameters(params_hex)
            except Exception:  # noqa: BLE001
                rejected[pid] = "invalid_pool_key"
                continue
            safe, reason = is_safe_v4_pool(
                "pcs_infinity_cl", fee, hooks_addr, params_hex, allow_dynamic_fee=allow_dynamic_fee
            )
            if not safe:
                rejected[pid] = reason
                continue
            t0 = codec.normalize_currency(c0, wrapped_native)
            t1 = codec.normalize_currency(c1, wrapped_native)
            q0, q1 = t0 in qset, t1 in qset
            if not (q0 or q1):
                rejected[pid] = "no_quote_leg"
                continue
            accepted[pid] = {
                "pool_id": pid,
                "protocol": "pcs_infinity_cl",
                "currency0": c0,
                "currency1": c1,
                "token0": t0,
                "token1": t1,
                "quote_index": 0 if q0 else 1,
                "fee": fee,
                "tick_spacing": spacing,
                "hooks": hooks_addr,
                "parameters": params_hex,
                "safety": reason,
            }
    return accepted, rejected


def _resolve_v4_init_logs(
    logs_rpc,
    protocol: str,
    pm: str,
    reg: dict,
    unknown_pids: list[str],
    head: int,
    quotes: set[str],
    wrapped_native: str,
    chunk_blocks: int,
    max_backfill_chunks: int,
) -> int:
    """Resolve unknown uni_v4 poolIds via incremental forward + bounded targeted backward Initialize scans."""
    t_init, _ = topics_for_protocol(protocol)
    hyper_calls = 0
    missing = set(unknown_pids)

    def _ingest_init_logs(logs: list[dict]) -> None:
        acc, _ = filter_and_register_v4_pools(protocol, logs, quotes, wrapped_native, allow_dynamic_fee=True)
        for pid, entry in acc.items():
            reg["pools"][pid] = entry
            missing.discard(pid)
        for lg in logs:
            ev = codec.decode_v4_log(protocol, lg)
            if ev is None or ev.pool_id in reg["pools"]:
                continue
            ok, reason = is_safe_v4_pool(protocol, ev.fee, ev.hooks, ev.parameters, allow_dynamic_fee=True)
            reg["rejected"][ev.pool_id] = reason if not ok else "no_quote_leg"
            missing.discard(ev.pool_id)

    # 1. Incremental forward scan since last next_block (cheap once bootstrapped).
    next_blk = reg.get("next_block")
    if isinstance(next_blk, int) and next_blk <= head:
        lo = next_blk
        while lo <= head:
            hi = min(head, lo + chunk_blocks - 1)
            logs = logs_rpc.get_logs(lo, hi, pm, topics=[t_init], hyper=True)
            hyper_calls += 1
            _ingest_init_logs(logs)
            lo = hi + 1
        reg["next_block"] = head + 1
    elif next_blk is None:
        # First scan: start incremental watermark at head - chunk_blocks (~6d on RH) and fetch recent creations.
        floor = max(0, head - chunk_blocks + 1)
        logs = logs_rpc.get_logs(floor, head, pm, topics=[t_init], hyper=True)
        hyper_calls += 1
        _ingest_init_logs(logs)
        reg["next_block"] = head + 1
        reg["scanned_floor"] = floor

    # 2. Bounded targeted backward lookup for active pools created before scanned_floor.
    reg.setdefault("lookup_floor", {})
    scanned_floor = reg.get("scanned_floor")
    if not isinstance(scanned_floor, int):
        scanned_floor = head + 1
    for pid in list(reg["lookup_floor"]):
        if pid in reg["pools"] or pid in reg["rejected"]:
            reg["lookup_floor"].pop(pid, None)
    chunks = 0
    while missing and chunks < max_backfill_chunks:
        floors = {pid: min(scanned_floor, int(reg["lookup_floor"].get(pid, scanned_floor))) for pid in missing}
        hi = max(floors.values()) - 1
        if hi < 0:
            for pid in list(missing):
                reg["rejected"][pid] = "init_not_found"
                reg["lookup_floor"].pop(pid, None)
            break
        lo = max(0, hi - chunk_blocks + 1)
        batch = sorted(pid for pid, fl in floors.items() if fl - 1 == hi or fl > lo)
        logs = logs_rpc.get_logs(lo, hi, pm, topics=[t_init, batch], hyper=True)
        hyper_calls += 1
        _ingest_init_logs(logs)
        for pid in batch:
            if pid in reg["pools"] or pid in reg["rejected"]:
                reg["lookup_floor"].pop(pid, None)
            elif lo == 0:
                reg["rejected"][pid] = "init_not_found"
                reg["lookup_floor"].pop(pid, None)
                missing.discard(pid)
            else:
                reg["lookup_floor"][pid] = lo
        chunks += 1
    return hyper_calls


def _pair_name(meta: dict, tokens: dict, chain: str) -> str:
    def _sym(raw_c: str, norm_t: str) -> str:
        if raw_c == ZERO_ADDRESS:
            return "BNB" if chain == "bsc" else "ETH"
        return (tokens.get(norm_t) or {}).get("symbol") or norm_t[:8]

    s0 = _sym(meta["currency0"], meta["token0"])
    s1 = _sym(meta["currency1"], meta["token1"])
    fee = meta["fee"]
    tier = "dyn" if is_dynamic_fee(fee) else f"{fee / 1e4:g}%"
    return f"{s0} / {s1} {tier}"


def _pick_snap_old(hist: list[dict], target_dt_s: int, min_dt_s: int) -> dict | None:
    if len(hist) < 2:
        return None
    latest_ts = hist[-1]["ts"]
    cands = [h for h in hist[:-1] if latest_ts - h["ts"] >= min_dt_s]
    if not cands:
        return None
    return min(cands, key=lambda h: abs((latest_ts - h["ts"]) - target_dt_s))


def scan_v4_chain(
    ch: str,
    out: Path,
    chains_cfg: dict,
    now: float,
    *,
    rpc=None,
    logs_rpc=None,
    usd_quote: dict[str, float] | None = None,
    tokens: dict | None = None,
    cfg: dict | None = None,
) -> dict:
    """Run one read-only v4 / Infinity shadow discovery scan for chain `ch`."""
    dep = codec.V4_DEPLOYMENTS.get(ch)
    if dep is None:
        raise ValueError(f"no v4/Infinity deployment configured for chain {ch!r}")
    t0 = time.time()
    c = chains_cfg[ch]
    opts = {**DEFAULTS, **(cfg or {})}
    proto, pm = dep["protocol"], dep["pool_manager"].lower()
    rpc = rpc or Rpc(ch, use_hyperrpc=False)
    logs_rpc = logs_rpc or Rpc(ch, use_hyperrpc=True)
    quotes = OU.quote_set(c)
    wrapped = c["wrapped_native"].lower()

    head = rpc.head() - HEAD_MARGIN
    swap_win = int(opts["swap_window_blocks"].get(ch, 1800))
    _, t_swap = topics_for_protocol(proto)
    swap_from = max(0, head - swap_win + 1)
    swap_logs = rpc.get_logs(swap_from, head, pm, topics=[t_swap], hyper=False)

    # Count recent swaps per poolId across all pools (before registry filter).
    raw_counts: Counter[str] = Counter()
    for lg in swap_logs:
        tps = lg.get("topics") or []
        if len(tps) >= 2:
            raw_counts[codec._topic_bytes32(tps[1])] += 1

    reg_path = out / f"v4_registry_{ch}.json"
    reg = _load(reg_path, {"protocol": proto, "pool_manager": pm, "next_block": None,
                           "scanned_floor": None, "pools": {}, "rejected": {}})
    reg.setdefault("pools", {})
    reg.setdefault("rejected", {})

    snaps_path = out / f"v4_snapshots_{ch}.json"
    snaps = _load(snaps_path, {})

    active_pids = [
        pid for pid, n in raw_counts.most_common(int(opts["max_active_pools"]))
        if n >= int(opts["min_swaps_active"])
    ]
    keep_s = int(opts["keep_h"]) * 3600
    keep_pids = [pid for pid, entry in snaps.items() if now - entry.get("last_active", 0) <= keep_s]
    candidates = list(dict.fromkeys(active_pids + keep_pids))

    unknown = [pid for pid in candidates if pid not in reg["pools"] and pid not in reg["rejected"]]
    hyper_calls = 0
    if unknown:
        if proto == "pcs_infinity_cl":
            acc, rej = _resolve_bsc_infinity_keys(rpc, pm, unknown, quotes, wrapped)
            reg["pools"].update(acc)
            reg["rejected"].update(rej)
        else:
            hyper_calls = _resolve_v4_init_logs(
                logs_rpc, proto, pm, reg, unknown, head, quotes, wrapped,
                int(opts["init_chunk_blocks"].get(ch, 2_000_000)),
                int(opts["max_backfill_chunks"]),
            )
    _save(reg_path, reg)

    # Activity summary restricted to accepted safe pools.
    act = summarize_v4_activity(proto, swap_logs, reg["pools"])

    # Determine safe pools to snapshot.
    want = [pid for pid in candidates if pid in reg["pools"]][: int(opts["max_snap"])]

    # Token metadata & quote USD prices (reusing shared caches if passed).
    tok_path = out / f"tokens_{ch}.json"
    if tokens is None:
        tokens = _load(tok_path, {})
    need_toks = sorted({
        t for pid in want for t in (reg["pools"][pid]["token0"], reg["pools"][pid]["token1"])
        if t not in tokens
    })
    if need_toks:
        OS._token_meta(rpc, tokens, need_toks)
        _save(tok_path, tokens)
    if usd_quote is None:
        usd_quote = OS.quote_usd(rpc, c, tokens)

    # Atomic Multicall3 checkpoints for all tracked safe v4/Infinity pools.
    snap_states = v4_checkpoint_with_lpfee(rpc, ch, proto, want, pool_manager=pm) if want else []
    window_keep_s = (int(opts["target_dt_h"]) + 12) * 3600
    for pid, (st, lpfee) in zip(want, snap_states):
        entry = snaps.setdefault(pid, {"last_active": 0, "hist": []})
        sw = act.get(pid, {}).get("swaps", 0)
        if sw >= int(opts["min_swaps_active"]):
            entry["last_active"] = int(now)
        point = {
            "ts": st.ts, "block": st.block, "sp": st.sqrt_price_x96, "tick": st.tick,
            "liq": st.liquidity, "fg0": st.fee_growth_global0_x128, "fg1": st.fee_growth_global1_x128,
            "pfee": st.fee_protocol, "lpfee": lpfee, "swaps": sw,
        }
        hist = [h for h in entry.get("hist", []) if st.ts - h["ts"] <= window_keep_s and h["block"] < st.block]
        hist.append(point)
        entry["hist"] = hist
    snaps = {pid: e for pid, e in snaps.items() if pid in reg["pools"] and now - e.get("last_active", 0) <= keep_s}
    _save(snaps_path, snaps)

    # Score every tracked safe pool with >= 2 snapshots spanning >= min_dt_s.
    rows: list[dict] = []
    target_dt_s = int(opts["target_dt_h"]) * 3600
    min_dt_s = int(opts["min_dt_s"])
    for pid, entry in sorted(snaps.items()):
        hist = entry.get("hist") or []
        snap_old = _pick_snap_old(hist, target_dt_s, min_dt_s)
        if snap_old is None:
            continue
        snap_new = hist[-1]
        meta = reg["pools"][pid]
        window_pts = [h for h in hist if h["ts"] >= snap_old["ts"]]
        hist_ticks = [h["tick"] for h in window_pts]
        act_st = act.get(pid) or {}
        ticks_for_sigma = hist_ticks if len(hist_ticks) >= 3 else (act_st.get("ticks") or hist_ticks)
        total_swaps = sum(int(h.get("swaps", 0)) for h in window_pts)
        scored = score_v4_pool(
            meta, snap_old, snap_new, usd_quote, swaps=total_swaps, ticks=ticks_for_sigma
        )
        if scored is None:
            continue
        price_width_24h = (max(hist_ticks) - min(hist_ticks)) * math.log(1.0001) if len(hist_ticks) >= 2 else 0.0
        fees_seen = [f for f in (act_st.get("fees_seen") or []) if 0 < f < 1_000_000]
        obs_fee = int(statistics.median(fees_seen)) if fees_seen else (
            snap_new["lpfee"] if 0 < snap_new.get("lpfee", 0) < 1_000_000 else None
        )
        rows.append({
            "key": f"{ch}:{pid}",
            "chain": ch,
            "pool": pid,
            "pool_id": pid,
            "name": _pair_name(meta, tokens, ch),
            "dex": proto,
            "protocol": proto,
            "category": ["v4"],
            "eff_apr_method": V4_APR_METHOD,
            "metrics": {
                "eff_apr": scored["eff_apr"],
                "vol_tvl": None,
                "sigma": scored["sigma"],
                "fee_over_var": scored["fee_over_var"],
                "price_width_24h": price_width_24h,
                "valid_sample_count": int(total_swaps),
            },
            "eff_apr": scored["eff_apr"],
            "sigma": scored["sigma"],
            "fee_over_var": scored["fee_over_var"],
            "swaps": int(total_swaps),
            "dt_h": scored["dt_h"],
            "safety": meta["safety"],
            "wash_score": None,
            "identity_verified": True,
            "identity_suspect": False,
            "invalidated": False,
            "v4_init": {
                "protocol": proto,
                "pool_id": pid,
                "currency0": meta["currency0"],
                "currency1": meta["currency1"],
                "fee": meta["fee"],
                "tick_spacing": meta["tick_spacing"],
                "hooks": meta["hooks"],
                "parameters": meta.get("parameters"),
                "observed_fee": obs_fee,
            },
        })

    ranked = sorted(
        (r for r in rows if r["metrics"]["eff_apr"] is not None and r["metrics"]["eff_apr"] > 0),
        key=lambda r: (-(r["metrics"]["fee_over_var"] or 0.0), -r["metrics"]["eff_apr"], r["key"]),
    )[: int(opts["top_n"])]
    rej_counts = dict(sorted(Counter(reg["rejected"].values()).items()))
    ts = int(now)
    payload = {
        "schema": 1,
        "chain": ch,
        "protocol": proto,
        "pool_manager": pm,
        "scan_ts": ts,
        "scan_iso": _iso(ts),
        "eff_apr_method": V4_APR_METHOD,
        "head": head,
        "swap_window_blocks": swap_win,
        "swaps_sampled": len(swap_logs),
        "active_pool_ids": len(active_pids),
        "registry_safe": len(reg["pools"]),
        "registry_rejected": len(reg["rejected"]),
        "unresolved_active": sum(1 for p in active_pids if p not in reg["pools"] and p not in reg["rejected"]),
        "snapshotted": len(snap_states),
        "n_scored": len(rows),
        "hyperrpc_calls": hyper_calls,
        "secs": round(time.time() - t0, 2),
        "rejected_counts": rej_counts,
        "top_v4": ranked,
        "top_by_fee_over_var": ranked,
        "rows": rows,
    }
    _save(out / f"discovery_v4_{ch}.json", payload)
    return payload


def run(out: Path, chains: list[str], now: float | None = None) -> dict:
    now = time.time() if now is None else now
    chains_cfg = config.load("chains")
    results = {}
    for ch in chains:
        try:
            results[ch] = scan_v4_chain(ch, out, chains_cfg, now)
        except Exception as exc:  # noqa: BLE001
            results[ch] = {"chain": ch, "scan_ts": int(now), "error": secrets.redact(f"{type(exc).__name__}: {exc}")[:300]}
    return {"ts": int(now), "iso": _iso(now), "chains": results}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lpbot.v4.live_scan")
    ap.add_argument("--out", default="../m4/onchain_universe")
    ap.add_argument("--chains", nargs="+", default=["bsc", "robinhood"])
    a = ap.parse_args(argv)
    res = run(Path(a.out), a.chains)
    for ch, d in res["chains"].items():
        summary = {k: v for k, v in d.items() if k not in ("rows", "top_by_fee_over_var")}
        if "top_v4" in summary:
            summary["top_v4"] = [
                {"name": r["name"], "pool": r["pool"][:14] + "..", "eff_apr": round(r["eff_apr"], 3),
                 "sigma": round(r["sigma"], 4) if r["sigma"] is not None else None,
                 "fov": round(r["fee_over_var"], 2) if r["fee_over_var"] is not None else None,
                 "swaps": r["swaps"], "dt_h": round(r["dt_h"], 2)}
                for r in summary["top_v4"][:8]
            ]
        print(json.dumps(summary, ensure_ascii=False))
    return 1 if any("error" in d for d in res["chains"].values()) else 0


if __name__ == "__main__":
    sys.exit(main())
