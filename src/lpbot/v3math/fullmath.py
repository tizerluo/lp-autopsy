"""FullMath / UnsafeMath ports (exact Python ints; overflow/zero-division raise ValueError like Solidity reverts)."""
from __future__ import annotations

Q96 = 1 << 96
Q128 = 1 << 128
UINT160_MAX = (1 << 160) - 1
UINT128_MAX = (1 << 128) - 1
UINT256_MAX = (1 << 256) - 1


def mul_div(a: int, b: int, d: int) -> int:
    """floor(a*b/d); reverts on d == 0 or result > uint256."""
    if d == 0:
        raise ValueError("mul_div: division by zero")
    r = a * b // d
    if r > UINT256_MAX:
        raise ValueError("mul_div: overflow")
    return r


def mul_div_rounding_up(a: int, b: int, d: int) -> int:
    """ceil(a*b/d); reverts on d == 0 or result > uint256."""
    if d == 0:
        raise ValueError("mul_div_rounding_up: division by zero")
    r = -((-(a * b)) // d)
    if r > UINT256_MAX:
        raise ValueError("mul_div_rounding_up: overflow")
    return r


def div_rounding_up(x: int, y: int) -> int:
    """UnsafeMath.divRoundingUp: ceil(x/y)."""
    if y == 0:
        raise ValueError("div_rounding_up: division by zero")
    return -((-x) // y)
