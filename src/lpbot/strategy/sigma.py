"""Lagged daily sigma from hourly pool-price log returns (architecture spec §4.1 step 1). Pure; no I/O."""
from __future__ import annotations

import math

TICK_BASE = 1.0001


def sigma_floor(tick_spacing: int) -> float:
    """One tick spacing in price terms: 1.0001**spacing - 1."""
    return TICK_BASE ** tick_spacing - 1.0


def lagged_sigma(hourly, now_ts, lag_h: int = 48, min_samples: int = 24,
                 fallback: float | None = None, cap: float = 0.25) -> float | None:
    """Daily sigma = std(hourly log returns) * sqrt(24) over points with now-lag_h*3600 <= ts < now_ts.

    `hourly` is a list of (ts, logP); order is irrelevant, points at/after now_ts are ignored (no look-ahead).
    Fewer than `min_samples` hourly points in the window (or < 3, the minimum for a std) -> `fallback`
    (capped like a computed value; None stays None). Population std (ddof=0), as in the M2 research code.
    """
    lo = now_ts - lag_h * 3600
    pts = sorted((t, p) for t, p in hourly if lo <= t < now_ts)
    if len(pts) < max(min_samples, 3):
        return None if fallback is None else min(float(fallback), cap)
    rets = [pts[i + 1][1] - pts[i][1] for i in range(len(pts) - 1)]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return min(math.sqrt(var) * math.sqrt(24), cap)
