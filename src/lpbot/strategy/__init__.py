"""WP4 — lazy daily reset with lagged sigma (architecture spec §4). Pure functions only; no I/O.

Public API:
  lagged_sigma(hourly: list[(ts, logP)], now_ts, lag_h=48, min_samples=24, fallback=None, cap=0.25) -> float | None
       uses ONLY points with ts < now_ts and ts >= now_ts - lag_h*3600; std of hourly log returns * sqrt(24)
  snap_range(tick, half_width, tick_spacing) -> (tick_lower, tick_upper)
       half_ticks = ceil(ln(1+half_width)/ln(1.0001)); n = max(1, ceil(half_ticks/spacing));
       lower = floor_s(tick) - n*s ; upper = ceil_s(tick) + n*s  (asymmetry <= 1 spacing)
  is_check_time(now_ts, last_check_ts, check_utc="00:00") -> bool
  decide(now_ts, meta: PoolMeta, tick: int, position: Position|None, hourly, cfg: dict) -> RangeDecision
       no position -> OPEN ; out of range -> REMINT ; |tick - centre| > lazy_frac * half-width (in ticks) -> REMINT ; else HOLD
       lazy_frac None -> always REMINT at check time (strict arm)
  arm_config(cfg, arm_name) -> dict            (additive) flat primary + shadow overrides
  sigma_floor(tick_spacing) -> float           (additive) 1.0001**spacing - 1
  m1_replay.schedule_on_m1(arrays, meta, cfg, start_offset_h=48) -> list[(ts, RangeDecision)]   (additive)

Notes: cfg may be a flat arm dict or the whole strategy.yaml (its `primary` block is used). Optional key
`fallback_sigma` (M1 sigma) is used when < min_hourly_samples points are available; without it a position is
HELD and no position yields a HOLD with reason (no OPEN is possible without a sigma). Sigma cap is applied in
lagged_sigma, the one-spacing floor in decide().
"""
from .daily_reset import arm_config, decide, is_check_time
from .ranges import half_width_of, snap_range
from .sigma import lagged_sigma, sigma_floor

__all__ = ["lagged_sigma", "sigma_floor", "snap_range", "half_width_of", "is_check_time", "decide", "arm_config"]
