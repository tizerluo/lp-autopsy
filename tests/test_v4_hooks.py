"""Unit tests for Uniswap v4 & PancakeSwap Infinity CL hook permission and fee safety gates."""

from __future__ import annotations

import pytest

from lpbot.v4.hooks import (
    DYNAMIC_FEE_FLAG,
    INFINITY_HOOK_BITS,
    V4_HOOK_BITS,
    ZERO_ADDRESS,
    decode_infinity_parameters,
    decode_v4_hook_flags,
    is_safe_v4_pool,
)


def _v4_hook(bits: int) -> str:
    return "0x" + f"{0xabc0000000000000000000000000000000000000 | bits:040x}"


def _inf_params(tick_spacing: int, bitmap: int = 0) -> str:
    ts_u24 = tick_spacing & 0xFFFFFF
    val = (ts_u24 << 16) | (bitmap & 0xFFFF)
    return "0x" + f"{val:064x}"


def test_v4_hookless_and_safe_hook_allowed() -> None:
    assert is_safe_v4_pool("uni_v4", 500, ZERO_ADDRESS) == (True, "ok")
    # Hook with before_swap + after_swap (no return-delta bits) is safe
    safe = _v4_hook(V4_HOOK_BITS["before_swap"] | V4_HOOK_BITS["after_swap"])
    flags = decode_v4_hook_flags(safe)
    assert flags["before_swap"] and flags["after_swap"] and not flags["before_swap_returns_delta"]
    assert is_safe_v4_pool("uni_v4", 3000, safe) == (True, "ok")
    assert is_safe_v4_pool("uni_v4", DYNAMIC_FEE_FLAG, safe) == (True, "ok_dynamic")


@pytest.mark.parametrize(
    "flag_name",
    [
        "after_remove_liquidity_returns_delta",
        "after_add_liquidity_returns_delta",
        "after_swap_returns_delta",
        "before_swap_returns_delta",
    ],
)
def test_v4_rejects_every_return_delta_hook_bit(flag_name: str) -> None:
    hook = _v4_hook(V4_HOOK_BITS[flag_name])
    ok, reason = is_safe_v4_pool("uni_v4", 500, hook)
    assert not ok and reason == "hook_return_delta"


def test_v4_rejects_zero_fee_and_dynamic_without_hook() -> None:
    assert is_safe_v4_pool("uni_v4", 0, ZERO_ADDRESS) == (False, "zero_fee")
    assert is_safe_v4_pool("uni_v4", DYNAMIC_FEE_FLAG, ZERO_ADDRESS) == (False, "dynamic_fee_without_hook")
    safe = _v4_hook(V4_HOOK_BITS["before_swap"])
    assert is_safe_v4_pool("uni_v4", DYNAMIC_FEE_FLAG, safe, allow_dynamic_fee=False) == (False, "dynamic_fee_disabled")


def test_infinity_parameters_and_hook_safety() -> None:
    params = _inf_params(10, INFINITY_HOOK_BITS["before_swap"] | INFINITY_HOOK_BITS["after_swap"])
    ts, flags = decode_infinity_parameters(params)
    assert ts == 10 and flags["before_swap"] and not flags["before_swap_returns_delta"]
    assert is_safe_v4_pool("pcs_infinity_cl", 500, _v4_hook(0x10), params) == (True, "ok")
    assert is_safe_v4_pool("pcs_infinity_cl", 0, ZERO_ADDRESS, _inf_params(10)) == (False, "zero_fee")
    assert is_safe_v4_pool("pcs_infinity_cl", 500, ZERO_ADDRESS, _inf_params(0)) == (False, "invalid_tick_spacing")

    for delta_flag in (
        "before_swap_returns_delta",
        "after_swap_returns_delta",
        "after_add_liquidity_returns_delta",
        "after_remove_liquidity_returns_delta",
    ):
        bad_params = _inf_params(10, INFINITY_HOOK_BITS[delta_flag])
        assert is_safe_v4_pool("pcs_infinity_cl", 500, _v4_hook(0x10), bad_params) == (False, "hook_return_delta")
