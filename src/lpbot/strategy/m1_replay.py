"""Replay the strategy schedule on M1 cached swap arrays (offline research/sanity tool). Pure; no I/O."""
from __future__ import annotations

import math

import numpy as np

from lpbot.types import Action, PoolMeta, Position, RangeDecision, TokenMeta

from .daily_reset import _check_secs, _flat, decide

LN_BASE = math.log(1.0001)


def hourly_series(ts, sp, upto_ts: float | None = None) -> list[tuple[int, float]]:
    """Causal hourly log-price series [(ts, ln P)] on whole UTC hours: value at hour g = last swap with ts <= g.
    Only swaps with ts <= upto_ts are used, and only grid hours g <= upto_ts are emitted."""
    ts = np.asarray(ts, dtype=float)
    sp = np.asarray(sp, dtype=float)
    if upto_ts is not None:
        m = ts <= upto_ts
        ts, sp = ts[m], sp[m]
    if len(ts) == 0:
        return []
    g0 = math.ceil(ts[0] / 3600) * 3600
    g1 = math.floor((ts[-1] if upto_ts is None else upto_ts) / 3600) * 3600   # carry last price forward to the hour
    if g1 < g0:
        return []
    grid = np.arange(g0, g1 + 1, 3600)
    idx = np.searchsorted(ts, grid, side="right") - 1
    lp = 2 * np.log(sp[idx])
    return [(int(g), float(v)) for g, v in zip(grid, lp)]


def tick_from_sp(sp: float) -> int:
    return math.floor(2 * math.log(sp) / LN_BASE)


def pool_meta_from_m1(arrays, meta: dict) -> PoolMeta:
    """Fee and tick spacing are pool-creation parameters (any tier a factory enables): both must come from the pool
    (cache meta / on-chain sidecar), never from a table of 'standard' tiers (owner, M4a C28). The swap arrays' `fee`
    column is not used: on PancakeSwap it is the LP share of the fee, not the tier."""
    if meta.get("fee_pips") is None or not meta.get("tick_spacing"):          # fee 0 is a valid tier; spacing 0 is not
        raise ValueError(f"M1 cache for {meta.get('pool')} lacks the pool's on-chain fee / tickSpacing")
    fee = meta["fee_pips"]
    t0, t1 = meta["token0"], meta["token1"]
    return PoolMeta(
        chain=meta["chain"], address=meta["pool"], dex="pcs_v3" if meta.get("kind") == "pcs3" else "uni_v3",
        token0=TokenMeta(t0["address"], t0["symbol"], t0["decimals"]),
        token1=TokenMeta(t1["address"], t1["symbol"], t1["decimals"]),
        fee=int(fee), tick_spacing=int(meta["tick_spacing"]), fee_protocol=int(meta.get("fee_protocol_raw", 0)))


def schedule_on_m1(arrays, meta: dict, cfg: dict, start_offset_h: int = 48) -> list[tuple[int, RangeDecision]]:
    """Walk every check time (check_utc daily) from ts[0]+start_offset_h to ts[-1]; return (ts, decision) per check.
    The tracked position is the last OPEN/REMINT range. Price at a check = last swap with ts <= check."""
    ts, sp = np.asarray(arrays["ts"], dtype=float), np.asarray(arrays["sp"], dtype=float)
    pm = pool_meta_from_m1(arrays, meta)
    c = _flat(cfg)
    off = _check_secs(c["check_utc"])
    hourly = hourly_series(ts, sp)            # causal by construction; decide() also filters ts < now
    t = ts[0] + start_offset_h * 3600
    t = math.ceil((t - off) / 86400) * 86400 + off
    out: list[tuple[int, RangeDecision]] = []
    pos: Position | None = None
    while t <= ts[-1]:
        i = int(np.searchsorted(ts, t, side="right")) - 1
        tick = tick_from_sp(sp[i])
        d = decide(int(t), pm, tick, pos, hourly, cfg)
        if d.action in (Action.OPEN, Action.REMINT):
            pos = Position(slot="m1", pool=pm.address, tick_lower=d.tick_lower, tick_upper=d.tick_upper,
                           liquidity=0, opened_block=0, opened_ts=int(t), deposit0=0, deposit1=0)
        out.append((int(t), d))
        t += 86400
    return out
