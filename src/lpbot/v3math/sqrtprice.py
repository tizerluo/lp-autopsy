"""SqrtPriceMath + LiquidityMath ports (exact)."""
from __future__ import annotations

from lpbot.v3math.fullmath import (Q96, UINT128_MAX, UINT160_MAX, UINT256_MAX, div_rounding_up, mul_div,
                                   mul_div_rounding_up)


def add_delta(x: int, y: int) -> int:
    """LiquidityMath.addDelta: uint128 liquidity + int128 delta, reverts on under/overflow."""
    z = x + y
    if z < 0:
        raise ValueError("LS: liquidity underflow")
    if z > UINT128_MAX:
        raise ValueError("LA: liquidity overflow")
    return z


def _to_uint160(x: int) -> int:
    if x > UINT160_MAX or x < 0:
        raise ValueError("toUint160 overflow")
    return x


def get_next_sqrt_price_from_amount0_rounding_up(sqrt_px96: int, liquidity: int, amount: int, add: bool) -> int:
    if amount == 0:
        return sqrt_px96
    numerator1 = liquidity << 96
    product = amount * sqrt_px96
    if add:
        if product <= UINT256_MAX:
            denominator = numerator1 + product
            if denominator >= numerator1 and denominator <= UINT256_MAX:
                return _to_uint160(mul_div_rounding_up(numerator1, sqrt_px96, denominator))
        return _to_uint160(div_rounding_up(numerator1, numerator1 // sqrt_px96 + amount))
    if not (product <= UINT256_MAX and numerator1 > product):
        raise ValueError("price underflow: amount0 out too large")
    return _to_uint160(mul_div_rounding_up(numerator1, sqrt_px96, numerator1 - product))


def get_next_sqrt_price_from_amount1_rounding_down(sqrt_px96: int, liquidity: int, amount: int, add: bool) -> int:
    if add:
        quotient = (amount << 96) // liquidity if amount <= UINT160_MAX else mul_div(amount, Q96, liquidity)
        return _to_uint160(sqrt_px96 + quotient)
    quotient = (div_rounding_up(amount << 96, liquidity) if amount <= UINT160_MAX
                else mul_div_rounding_up(amount, Q96, liquidity))
    if sqrt_px96 <= quotient:
        raise ValueError("price underflow: amount1 out too large")
    return sqrt_px96 - quotient


def get_next_sqrt_price_from_input(sp: int, liquidity: int, amount_in: int, zero_for_one: bool) -> int:
    if sp <= 0 or liquidity <= 0:
        raise ValueError("invalid price/liquidity")
    if zero_for_one:
        return get_next_sqrt_price_from_amount0_rounding_up(sp, liquidity, amount_in, True)
    return get_next_sqrt_price_from_amount1_rounding_down(sp, liquidity, amount_in, True)


def get_next_sqrt_price_from_output(sp: int, liquidity: int, amount_out: int, zero_for_one: bool) -> int:
    if sp <= 0 or liquidity <= 0:
        raise ValueError("invalid price/liquidity")
    if zero_for_one:
        return get_next_sqrt_price_from_amount1_rounding_down(sp, liquidity, amount_out, False)
    return get_next_sqrt_price_from_amount0_rounding_up(sp, liquidity, amount_out, False)


def get_amount0_delta(sa: int, sb: int, liquidity: int, round_up: bool) -> int:
    if sa > sb:
        sa, sb = sb, sa
    if sa <= 0:
        raise ValueError("sqrt ratio must be > 0")
    numerator1 = liquidity << 96
    numerator2 = sb - sa
    if round_up:
        return div_rounding_up(mul_div_rounding_up(numerator1, numerator2, sb), sa)
    return mul_div(numerator1, numerator2, sb) // sa


def get_amount1_delta(sa: int, sb: int, liquidity: int, round_up: bool) -> int:
    if sa > sb:
        sa, sb = sb, sa
    if round_up:
        return mul_div_rounding_up(liquidity, sb - sa, Q96)
    return mul_div(liquidity, sb - sa, Q96)


def get_amount0_delta_signed(sa: int, sb: int, liquidity: int) -> int:
    """Signed variant (int128 liquidity): rounds against the pool (down when liquidity < 0, up otherwise)."""
    if liquidity < 0:
        return -get_amount0_delta(sa, sb, -liquidity, False)
    return get_amount0_delta(sa, sb, liquidity, True)


def get_amount1_delta_signed(sa: int, sb: int, liquidity: int) -> int:
    if liquidity < 0:
        return -get_amount1_delta(sa, sb, -liquidity, False)
    return get_amount1_delta(sa, sb, liquidity, True)
