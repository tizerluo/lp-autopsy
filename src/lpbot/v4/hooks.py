"""Uniswap v4 & PancakeSwap Infinity CL hook permission decoding and safety filtering.

Pools whose hooks can rewrite swap or liquidity deltas cannot be accounted by
pure v3/v4 AMM event replay (their emitted Swap deltas do not reflect true pool
token flows). Pools with zero fee earn zero LP fees. Both are rejected here.
"""
from __future__ import annotations

import re

ZERO_ADDRESS = "0x" + "0" * 40
DYNAMIC_FEE_FLAG = 0x800000
MAX_LP_FEE = 1_000_000

# Official Uniswap v4 Hooks.sol bit positions in the lower 14 bits of the hook address.
V4_HOOK_BITS: dict[str, int] = {
    "after_remove_liquidity_returns_delta": 1 << 0,
    "after_add_liquidity_returns_delta": 1 << 1,
    "after_swap_returns_delta": 1 << 2,
    "before_swap_returns_delta": 1 << 3,
    "after_donate": 1 << 4,
    "before_donate": 1 << 5,
    "after_swap": 1 << 6,
    "before_swap": 1 << 7,
    "after_remove_liquidity": 1 << 8,
    "before_remove_liquidity": 1 << 9,
    "after_add_liquidity": 1 << 10,
    "before_add_liquidity": 1 << 11,
    "after_initialize": 1 << 12,
    "before_initialize": 1 << 13,
}
V4_RETURN_DELTA_MASK = (
    V4_HOOK_BITS["after_remove_liquidity_returns_delta"]
    | V4_HOOK_BITS["after_add_liquidity_returns_delta"]
    | V4_HOOK_BITS["after_swap_returns_delta"]
    | V4_HOOK_BITS["before_swap_returns_delta"]
)

# Official PancakeSwap Infinity ICLHooks / CLPoolParametersHelper bit positions
# inside the low 16 bits of bytes32 parameters.
INFINITY_HOOK_BITS: dict[str, int] = {
    "before_initialize": 1 << 0,
    "after_initialize": 1 << 1,
    "before_add_liquidity": 1 << 2,
    "after_add_liquidity": 1 << 3,
    "before_remove_liquidity": 1 << 4,
    "after_remove_liquidity": 1 << 5,
    "before_swap": 1 << 6,
    "after_swap": 1 << 7,
    "before_donate": 1 << 8,
    "after_donate": 1 << 9,
    "before_swap_returns_delta": 1 << 10,
    "after_swap_returns_delta": 1 << 11,
    "after_add_liquidity_returns_delta": 1 << 12,
    "after_remove_liquidity_returns_delta": 1 << 13,
}
INFINITY_RETURN_DELTA_MASK = (
    INFINITY_HOOK_BITS["before_swap_returns_delta"]
    | INFINITY_HOOK_BITS["after_swap_returns_delta"]
    | INFINITY_HOOK_BITS["after_add_liquidity_returns_delta"]
    | INFINITY_HOOK_BITS["after_remove_liquidity_returns_delta"]
)

_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BYTES32_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _parse_addr(addr: str) -> int:
    if not isinstance(addr, str) or not _ADDR_RE.fullmatch(addr):
        raise ValueError(f"invalid address: {addr!r}")
    return int(addr, 16)


def _parse_bytes32(value: str | bytes | int) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        if not 0 <= value < (1 << 256):
            raise ValueError("parameters uint256 out of range")
        return value
    if isinstance(value, (bytes, bytearray)):
        if len(value) != 32:
            raise ValueError("parameters must be 32 bytes")
        return int.from_bytes(value, "big")
    if isinstance(value, str) and _BYTES32_RE.fullmatch(value):
        return int(value, 16)
    raise ValueError(f"invalid bytes32 parameters: {value!r}")


def decode_v4_hook_flags(hooks: str) -> dict[str, bool]:
    """Decode Uniswap v4 hook permission bits from the lower 14 bits of the hook address."""
    val = _parse_addr(hooks)
    if val == 0:
        return {name: False for name in V4_HOOK_BITS}
    return {name: bool(val & mask) for name, mask in V4_HOOK_BITS.items()}


def decode_infinity_parameters(parameters: str | bytes | int) -> tuple[int, dict[str, bool]]:
    """Decode PancakeSwap Infinity CL bytes32 parameters -> (tick_spacing, hook_flags)."""
    val = _parse_bytes32(parameters)
    bitmap = val & 0xFFFF
    raw_ts = (val >> 16) & 0xFFFFFF
    tick_spacing = raw_ts - (1 << 24) if raw_ts >= (1 << 23) else raw_ts
    flags = {name: bool(bitmap & mask) for name, mask in INFINITY_HOOK_BITS.items()}
    return tick_spacing, flags


def is_dynamic_fee(fee: int) -> bool:
    return isinstance(fee, int) and not isinstance(fee, bool) and (fee & DYNAMIC_FEE_FLAG) != 0


def is_safe_v4_pool(
    protocol: str,
    fee: int,
    hooks: str,
    parameters: str | bytes | int | None = None,
    *,
    allow_dynamic_fee: bool = True,
) -> tuple[bool, str]:
    """Gate v4 / Infinity CL pools for paper observation safety.

    Returns (True, "ok") or (False, reason).
    Rejects:
      - fee == 0 (no LP fees) or invalid fee bounds
      - dynamic fee pools when allow_dynamic_fee=False (or dynamic fee without a hook)
      - any hook setting return-delta permission bits (amounts can be rewritten)
    """
    if protocol not in ("uni_v4", "pcs_infinity_cl"):
        return False, "unsupported_protocol"
    if isinstance(fee, bool) or not isinstance(fee, int) or fee < 0:
        return False, "invalid_fee"
    try:
        hook_int = _parse_addr(hooks)
    except ValueError:
        return False, "invalid_hook_address"

    dyn = is_dynamic_fee(fee)
    if dyn:
        if fee != DYNAMIC_FEE_FLAG:
            return False, "invalid_dynamic_fee_bits"
        if not allow_dynamic_fee:
            return False, "dynamic_fee_disabled"
        if hook_int == 0:
            return False, "dynamic_fee_without_hook"
    else:
        if fee == 0:
            return False, "zero_fee"
        if fee > MAX_LP_FEE:
            return False, "fee_out_of_range"

    if protocol == "uni_v4":
        if hook_int != 0 and (hook_int & V4_RETURN_DELTA_MASK) != 0:
            return False, "hook_return_delta"
        return True, "ok_dynamic" if dyn else "ok"

    # pcs_infinity_cl
    if parameters is None:
        return False, "missing_parameters"
    try:
        tick_spacing, flags = decode_infinity_parameters(parameters)
    except ValueError:
        return False, "invalid_parameters"
    if tick_spacing <= 0:
        return False, "invalid_tick_spacing"
    if hook_int != 0:
        if any(flags[k] for k in (
            "before_swap_returns_delta",
            "after_swap_returns_delta",
            "after_add_liquidity_returns_delta",
            "after_remove_liquidity_returns_delta",
        )):
            return False, "hook_return_delta"
    return True, "ok_dynamic" if dyn else "ok"
