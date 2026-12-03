"""Read-only shadow discovery scanner for Uniswap v4 (Robinhood) & PancakeSwap Infinity CL (BSC).

Never touches legacy v3 universe files, `m4/paper_state`, or `m4/live_state`.
Outputs isolated `<out>/discovery_v4_<chain>.json` with hook-safety filtering and
Q2-validated ranking metrics (`eff_apr`, `sigma`, `fee_over_var`).
"""
from __future__ import annotations

import json
import math
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from lpbot.v4.codec import (
    T_INF_INITIALIZE,
    T_INF_SWAP,
    T_V4_INITIALIZE,
    T_V4_SWAP,
    V4_DEPLOYMENTS,
    V4InitializeEvent,
    V4SwapEvent,
    decode_v4_log,
    normalize_currency,
)
from lpbot.v4.hooks import is_safe_v4_pool

YEAR_S = 365 * 86400
Q128 = 1 << 128
U256 = 1 << 256


def filter_and_register_v4_pools(
    protocol: str,
    init_logs: list[dict],
    quotes: set[str],
    wrapped_native: str,
    *,
    allow_dynamic_fee: bool = True,
) -> tuple[dict[str, dict], Counter[str]]:
    """Decode Initialize logs, apply hook/fee safety gate, and keep pools with >=1 quote leg."""
    accepted: dict[str, dict] = {}
    rejected: Counter[str] = Counter()
    qset = {q.lower() for q in quotes}
    for log in init_logs:
        ev = decode_v4_log(protocol, log)
        if not isinstance(ev, V4InitializeEvent):
            continue
        ok, reason = is_safe_v4_pool(
            protocol, ev.fee, ev.hooks, ev.parameters, allow_dynamic_fee=allow_dynamic_fee
        )
        if not ok:
            rejected[reason] += 1
            continue
        c0 = normalize_currency(ev.currency0, wrapped_native)
        c1 = normalize_currency(ev.currency1, wrapped_native)
        q0, q1 = c0 in qset, c1 in qset
        if not (q0 or q1):
            rejected["no_quote_leg"] += 1
            continue
        if q0 and q1:
            quote_index = 0
        else:
            quote_index = 0 if q0 else 1
        accepted[ev.pool_id] = {
            "pool_id": ev.pool_id,
            "protocol": protocol,
            "currency0": ev.currency0,
            "currency1": ev.currency1,
            "token0": c0,
            "token1": c1,
            "quote_index": quote_index,
            "fee": ev.fee,
            "tick_spacing": ev.tick_spacing,
            "hooks": ev.hooks,
            "parameters": ev.parameters,
            "safety": reason,
            "init_block": ev.block,
            "init_tick": ev.tick,
        }
    return accepted, rejected


def summarize_v4_activity(
    protocol: str,
    swap_logs: list[dict],
    registry: dict[str, dict],
) -> dict[str, dict]:
    """Group decoded v4/Infinity Swap logs by registered poolId and compute swap counts & fee stats."""
    stats: dict[str, dict] = {}
    for log in swap_logs:
        ev = decode_v4_log(protocol, log)
        if not isinstance(ev, V4SwapEvent):
            continue
        if ev.pool_id not in registry:
            continue
        st = stats.setdefault(ev.pool_id, {
            "swaps": 0,
            "ticks": [],
            "fees_seen": [],
            "abs_amount0": 0,
            "abs_amount1": 0,
        })
        st["swaps"] += 1
        st["ticks"].append(ev.tick)
        st["fees_seen"].append(ev.fee)
        st["abs_amount0"] += abs(ev.amount0)
        st["abs_amount1"] += abs(ev.amount1)
    return stats


def score_v4_pool(
    meta: dict,
    snap_old: dict,
    snap_new: dict,
    usd_quote: dict[str, float],
    *,
    swaps: int = 0,
    ticks: list[int] | None = None,
) -> dict | None:
    """Compute Q2-aligned metrics (`eff_apr`, `sigma`, `fee_over_var`) from two pool snapshots."""
    dt = snap_new["ts"] - snap_old["ts"]
    if dt <= 0 or snap_new["liq"] <= 0:
        return None
    qi = meta["quote_index"]
    q_addr = meta["token0"] if qi == 0 else meta["token1"]
    u_q = usd_quote.get(q_addr)
    if not u_q or u_q <= 0:
        return None
    sp = snap_new["sp"] / (1 << 96)
    if sp <= 0:
        return None
    # Raw price: token1 per token0 = sp^2 => u0 / u1 = sp^2
    if qi == 0:
        u0, u1 = u_q, u_q / (sp * sp)
    else:
        u1, u0 = u_q, u_q * (sp * sp)

    dfg0 = (snap_new["fg0"] - snap_old["fg0"]) % U256
    dfg1 = (snap_new["fg1"] - snap_old["fg1"]) % U256
    # Fee per unit liquidity in USD over dt, divided by +-5% probe capital per unit liquidity
    fee_per_l_usd = (dfg0 / Q128) * u0 + (dfg1 / Q128) * u1
    # Capital per unit L for a symmetric +-5% range around sp: ~0.05 * (u0/sp + u1*sp)
    hw = 0.05
    sa, sb = sp / math.sqrt(1.0 + hw), sp * math.sqrt(1.0 + hw)
    cap_per_l_usd = (1.0 / sp - 1.0 / sb) * u0 + (sp - sa) * u1
    if cap_per_l_usd <= 0:
        return None
    eff_apr = (fee_per_l_usd / cap_per_l_usd) * (YEAR_S / dt)

    sigma = None
    if ticks and len(ticks) >= 2:
        rets = [(b - a) * math.log(1.0001) for a, b in zip(ticks, ticks[1:])]
        var_step = sum(r * r for r in rets) / len(rets)
        sigma = math.sqrt(var_step * max(1.0, len(rets) * 86400.0 / dt))
    else:
        log_move = abs(snap_new["tick"] - snap_old["tick"]) * math.log(1.0001)
        sigma = log_move * math.sqrt(86400.0 / dt)

    fee_over_var = (eff_apr / (365.0 * sigma * sigma / 8.0)) if sigma and sigma > 1e-9 else None
    return {
        "pool_id": meta["pool_id"],
        "protocol": meta["protocol"],
        "fee": meta["fee"],
        "tick_spacing": meta["tick_spacing"],
        "hooks": meta["hooks"],
        "safety": meta["safety"],
        "dt_h": dt / 3600.0,
        "swaps": swaps,
        "eff_apr": eff_apr,
        "sigma": sigma,
        "fee_over_var": fee_over_var,
    }


def build_v4_discovery_payload(
    chain: str,
    protocol: str,
    pool_manager: str,
    rows: list[dict],
    rejected: Counter[str],
    now: float | None = None,
    top_n: int = 20,
) -> dict:
    ts = int(time.time() if now is None else now)
    ranked = sorted(
        (r for r in rows if r.get("eff_apr") is not None and r["eff_apr"] > 0),
        key=lambda r: (-(r.get("fee_over_var") or 0.0), -r["eff_apr"], r["pool_id"]),
    )[:top_n]
    return {
        "schema": 1,
        "chain": chain,
        "protocol": protocol,
        "pool_manager": pool_manager.lower(),
        "scan_ts": ts,
        "scan_iso": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "n_scored": len(rows),
        "rejected_counts": dict(sorted(rejected.items())),
        "top_by_fee_over_var": ranked,
        "rows": rows,
    }


def write_v4_discovery(out_dir: Path, payload: dict) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"discovery_v4_{payload['chain']}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(path)
    return path


def topics_for_protocol(protocol: str) -> tuple[str, str]:
    if protocol == "uni_v4":
        return T_V4_INITIALIZE, T_V4_SWAP
    if protocol == "pcs_infinity_cl":
        return T_INF_INITIALIZE, T_INF_SWAP
    raise ValueError(f"unsupported v4 protocol: {protocol!r}")
