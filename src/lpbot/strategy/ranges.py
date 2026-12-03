"""Tick-spacing snapping of the target range (architecture spec §4.1 step 2). Pure; no I/O."""
from __future__ import annotations

import math

LN_BASE = math.log(1.0001)
_EPS = 1e-9   # guards ceil() against float noise when the width is exactly a whole number of ticks


def floor_s(tick: int, s: int) -> int:
    """Largest multiple of s that is <= tick (works for negative ticks)."""
    return (tick // s) * s


def ceil_s(tick: int, s: int) -> int:
    """Smallest multiple of s that is >= tick."""
    return -((-tick) // s) * s


def half_ticks_for(half_width: float) -> int:
    """Ticks needed to cover a fractional half-width: ceil(ln(1+w)/ln(1.0001))."""
    return math.ceil(math.log1p(half_width) / LN_BASE - _EPS)


def snap_range(tick: int, half_width: float, tick_spacing: int) -> tuple[int, int]:
    """(tick_lower, tick_upper): lower = floor_s(tick) - n*s, upper = ceil_s(tick) + n*s, n >= 1 spacing."""
    s = tick_spacing
    n = max(1, math.ceil(half_ticks_for(half_width) / s))
    return floor_s(tick, s) - n * s, ceil_s(tick, s) + n * s


def half_width_of(tick_lower: int, tick_upper: int) -> float:
    """Fractional half-width implied by bounds: 1.0001**((upper-lower)/2) - 1."""
    return 1.0001 ** ((tick_upper - tick_lower) / 2) - 1.0
