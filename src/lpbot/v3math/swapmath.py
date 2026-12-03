"""SwapMath.computeSwapStep port."""
from __future__ import annotations

from lpbot.v3math.fullmath import mul_div, mul_div_rounding_up
from lpbot.v3math.sqrtprice import (get_amount0_delta, get_amount1_delta, get_next_sqrt_price_from_input,
                                    get_next_sqrt_price_from_output)


def compute_swap_step(sp_current: int, sp_target: int, liquidity: int, amount_remaining: int,
                      fee_pips: int) -> tuple[int, int, int, int]:
    """Returns (sqrt_price_next, amount_in, amount_out, fee_amount). amount_remaining >= 0 = exact input."""
    zero_for_one = sp_current >= sp_target
    exact_in = amount_remaining >= 0
    amount_in = amount_out = 0
    if exact_in:
        remaining_less_fee = mul_div(amount_remaining, 1_000_000 - fee_pips, 1_000_000)
        amount_in = (get_amount0_delta(sp_target, sp_current, liquidity, True) if zero_for_one
                     else get_amount1_delta(sp_current, sp_target, liquidity, True))
        if remaining_less_fee >= amount_in:
            sp_next = sp_target
        else:
            sp_next = get_next_sqrt_price_from_input(sp_current, liquidity, remaining_less_fee, zero_for_one)
    else:
        amount_out = (get_amount1_delta(sp_target, sp_current, liquidity, False) if zero_for_one
                      else get_amount0_delta(sp_current, sp_target, liquidity, False))
        if -amount_remaining >= amount_out:
            sp_next = sp_target
        else:
            sp_next = get_next_sqrt_price_from_output(sp_current, liquidity, -amount_remaining, zero_for_one)

    reached = sp_target == sp_next
    if zero_for_one:
        if not (reached and exact_in):
            amount_in = get_amount0_delta(sp_next, sp_current, liquidity, True)
        if not (reached and not exact_in):
            amount_out = get_amount1_delta(sp_next, sp_current, liquidity, False)
    else:
        if not (reached and exact_in):
            amount_in = get_amount1_delta(sp_current, sp_next, liquidity, True)
        if not (reached and not exact_in):
            amount_out = get_amount0_delta(sp_current, sp_next, liquidity, False)

    if not exact_in and amount_out > -amount_remaining:
        amount_out = -amount_remaining
    if exact_in and sp_next != sp_target:
        fee_amount = amount_remaining - amount_in
    else:
        fee_amount = mul_div_rounding_up(amount_in, fee_pips, 1_000_000 - fee_pips)
    return sp_next, amount_in, amount_out, fee_amount
