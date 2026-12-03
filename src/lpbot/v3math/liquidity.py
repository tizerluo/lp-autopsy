"""LiquidityAmounts (periphery) port."""
from __future__ import annotations

from lpbot.v3math.fullmath import Q96, mul_div


def get_liquidity_for_amount0(sa: int, sb: int, amount0: int) -> int:
    if sa > sb:
        sa, sb = sb, sa
    return mul_div(amount0, mul_div(sa, sb, Q96), sb - sa)


def get_liquidity_for_amount1(sa: int, sb: int, amount1: int) -> int:
    if sa > sb:
        sa, sb = sb, sa
    return mul_div(amount1, Q96, sb - sa)


def get_liquidity_for_amounts(sp: int, sa: int, sb: int, amount0: int, amount1: int) -> int:
    if sa > sb:
        sa, sb = sb, sa
    if sp <= sa:
        return get_liquidity_for_amount0(sa, sb, amount0)
    if sp < sb:
        return min(get_liquidity_for_amount0(sp, sb, amount0), get_liquidity_for_amount1(sa, sp, amount1))
    return get_liquidity_for_amount1(sa, sb, amount1)


def get_amount0_for_liquidity(sa: int, sb: int, liquidity: int) -> int:
    if sa > sb:
        sa, sb = sb, sa
    return mul_div(liquidity << 96, sb - sa, sb) // sa


def get_amount1_for_liquidity(sa: int, sb: int, liquidity: int) -> int:
    if sa > sb:
        sa, sb = sb, sa
    return mul_div(liquidity, sb - sa, Q96)


def get_amounts_for_liquidity(sp: int, sa: int, sb: int, liquidity: int) -> tuple[int, int]:
    if sa > sb:
        sa, sb = sb, sa
    if sp <= sa:
        return get_amount0_for_liquidity(sa, sb, liquidity), 0
    if sp < sb:
        return get_amount0_for_liquidity(sp, sb, liquidity), get_amount1_for_liquidity(sa, sp, liquidity)
    return 0, get_amount1_for_liquidity(sa, sb, liquidity)
