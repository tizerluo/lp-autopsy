"""Lazy daily reset decision (architecture spec §4). Pure functions: no I/O, no clock reads."""
from __future__ import annotations

from lpbot.types import Action, PoolMeta, Position, RangeDecision

from .ranges import half_width_of, snap_range
from .sigma import lagged_sigma, sigma_floor

DEFAULTS = {"sigma_lag_h": 48, "k": 1.0, "lazy_frac": 0.5, "check_utc": "00:00",
            "sigma_cap": 0.25, "min_hourly_samples": 24, "fallback_sigma": None}


def _flat(cfg: dict) -> dict:
    """Accept a flat arm dict, or the whole strategy.yaml (-> its `primary` block); fill defaults.
    An explicit `lazy_frac: None` is kept (strict arm)."""
    base = cfg["primary"] if "primary" in cfg else cfg
    return {**DEFAULTS, **base}


def arm_config(cfg: dict, arm_name: str) -> dict:
    """Flat config of an arm: `primary` plus the shadow overrides from strategy.yaml (e.g. 'k2', 'strict')."""
    prim = {**DEFAULTS, **cfg["primary"]} if "primary" in cfg else {**DEFAULTS, **cfg}
    if arm_name == "primary":
        return prim
    shadow = (cfg.get("shadow") or {})
    if arm_name not in shadow:
        raise KeyError(f"unknown arm {arm_name!r}; known: primary, {', '.join(shadow)}")
    return {**prim, **shadow[arm_name]}


def _check_secs(check_utc: str) -> int:
    h, m = check_utc.split(":")
    return int(h) * 3600 + int(m) * 60


def is_check_time(now_ts: int, last_check_ts: int | None, check_utc: str = "00:00") -> bool:
    """True iff the latest scheduled check time (<= now) has not yet been served by `last_check_ts`.

    The caller records `last_check_ts = now_ts` whenever this returns True. Hence: once per UTC day, robust to
    irregular call times; after a gap the first call past a boundary fires once (missed days are not replayed).
    `last_check_ts is None` (never checked) -> True.
    """
    off = _check_secs(check_utc)
    boundary = ((now_ts - off) // 86400) * 86400 + off
    return last_check_ts is None or last_check_ts < boundary


def decide(now_ts: int, meta: PoolMeta, tick: int, position: Position | None, hourly, cfg: dict) -> RangeDecision:
    """Lazy daily decision at a check time; reads only hourly points with ts < now_ts."""
    c = _flat(cfg)
    s = meta.tick_spacing
    sig = lagged_sigma(hourly, now_ts, c["sigma_lag_h"], c["min_hourly_samples"],
                       c["fallback_sigma"], c["sigma_cap"])
    if sig is None:
        if position is not None:
            return RangeDecision(Action.HOLD, position.tick_lower, position.tick_upper, None,
                                 half_width_of(position.tick_lower, position.tick_upper),
                                 "insufficient hourly samples and no fallback sigma: hold")
        return RangeDecision(Action.HOLD, None, None, None, None,
                             "insufficient hourly samples and no fallback sigma: cannot open")
    sig = max(sig, sigma_floor(s))
    lo, hi = snap_range(tick, c["k"] * sig, s)
    hw = half_width_of(lo, hi)
    if position is None:
        return RangeDecision(Action.OPEN, lo, hi, sig, hw, "no position: open")
    pl, pu = position.tick_lower, position.tick_upper
    if not (pl <= tick < pu):
        return RangeDecision(Action.REMINT, lo, hi, sig, hw, "out of range: remint")
    lf = c["lazy_frac"]
    if lf is None:
        return RangeDecision(Action.REMINT, lo, hi, sig, hw, "strict arm: remint at every check")
    centre, half = (pl + pu) / 2, (pu - pl) / 2
    dev = abs(tick - centre)
    if dev <= lf * half:
        return RangeDecision(Action.HOLD, pl, pu, sig, half_width_of(pl, pu),
                             f"lazy hold: |tick-centre|={dev:g} <= {lf}*{half:g}")
    return RangeDecision(Action.REMINT, lo, hi, sig, hw, f"lazy remint: |tick-centre|={dev:g} > {lf}*{half:g}")
