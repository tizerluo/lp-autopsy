"""WP1 — exact integer port of Uniswap v3 core math (PancakeSwap v3 is identical except protocol-fee units).

Public API (other WPs import ONLY these names from `lpbot.v3math`):
  MIN_TICK, MAX_TICK, MIN_SQRT_RATIO, MAX_SQRT_RATIO, Q96, Q128
  get_sqrt_ratio_at_tick(tick) -> int
  get_tick_at_sqrt_ratio(sqrt_price_x96) -> int
  mul_div(a, b, d) -> int ; mul_div_rounding_up(a, b, d) -> int
  get_amount0_delta(sa, sb, liquidity, round_up) -> int ; get_amount1_delta(...)
  get_next_sqrt_price_from_input(sp, liquidity, amount_in, zero_for_one) -> int
  get_next_sqrt_price_from_output(sp, liquidity, amount_out, zero_for_one) -> int
  compute_swap_step(sp_current, sp_target, liquidity, amount_remaining, fee_pips) -> (sp_next, amount_in, amount_out, fee_amount)
  get_liquidity_for_amounts(sp, sa, sb, amount0, amount1) -> int
  get_amounts_for_liquidity(sp, sa, sb, liquidity) -> (amount0, amount1)
  next_initialized_tick_within_one_word(bitmap, tick, tick_spacing, lte) -> (tick_next, initialized)
  simulate_swap(...) -> SwapResult            (see pool_swap.py)
  protocol_fee_cut(dex, fee_amount, fee_protocol, zero_for_one) -> int

Additive extras (not part of the original contract): mul_div helpers `div_rounding_up`, `add_delta`,
`get_amount0_delta_signed/1`, `get_next_sqrt_price_from_amount0_rounding_up/amount1_rounding_down`,
`get_liquidity_for_amount0/1`, `get_amount0/1_for_liquidity`.
"""
from lpbot.v3math.bitmap import next_initialized_tick_within_one_word  # noqa: F401
from lpbot.v3math.fullmath import Q96, Q128, div_rounding_up, mul_div, mul_div_rounding_up  # noqa: F401
from lpbot.v3math.liquidity import (get_amount0_for_liquidity, get_amount1_for_liquidity,  # noqa: F401
                                    get_amounts_for_liquidity, get_liquidity_for_amount0,
                                    get_liquidity_for_amount1, get_liquidity_for_amounts)
from lpbot.v3math.pool_swap import SwapResult, SwapStep, protocol_fee_cut, simulate_swap  # noqa: F401
from lpbot.v3math.sqrtprice import (add_delta, get_amount0_delta, get_amount0_delta_signed,  # noqa: F401
                                    get_amount1_delta, get_amount1_delta_signed,
                                    get_next_sqrt_price_from_amount0_rounding_up,
                                    get_next_sqrt_price_from_amount1_rounding_down,
                                    get_next_sqrt_price_from_input, get_next_sqrt_price_from_output)
from lpbot.v3math.swapmath import compute_swap_step  # noqa: F401
from lpbot.v3math.tickmath import (MAX_SQRT_RATIO, MAX_TICK, MIN_SQRT_RATIO, MIN_TICK,  # noqa: F401
                                   get_sqrt_ratio_at_tick, get_tick_at_sqrt_ratio)
