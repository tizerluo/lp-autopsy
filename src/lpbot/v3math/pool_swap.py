"""WP1 — the v3 pool swap loop (UniswapV3Pool.swap / PancakeV3Pool.swap) without token transfers.

Must reproduce on-chain results EXACTLY (to the wei) given the same starting state and tick map, including the
step splitting at bitmap word boundaries (nextInitializedTickWithinOneWord) and per-step protocol-fee cut.
"""
from __future__ import annotations

from dataclasses import dataclass

from lpbot.v3math.bitmap import next_initialized_tick_within_one_word
from lpbot.v3math.fullmath import Q128, mul_div
from lpbot.v3math.sqrtprice import add_delta
from lpbot.v3math.swapmath import compute_swap_step
from lpbot.v3math.tickmath import (MAX_SQRT_RATIO, MAX_TICK, MIN_SQRT_RATIO, MIN_TICK, get_sqrt_ratio_at_tick,
                                   get_tick_at_sqrt_ratio)

_MASK256 = (1 << 256) - 1


@dataclass(frozen=True)
class SwapStep:
    sqrt_price_start: int
    sqrt_price_end: int
    tick_next: int              # boundary tick of this step
    initialized: bool           # whether tick_next is initialized (crossed -> liquidity changes)
    crossed: bool               # price reached sqrt(tick_next)
    liquidity: int              # active liquidity during the step
    amount_in: int              # excluding fee
    amount_out: int
    fee_amount: int             # total fee of the step (LP + protocol)
    protocol_fee: int           # protocol part of fee_amount
    fee_growth_delta_x128: int  # mul_div(fee_amount - protocol_fee, Q128, liquidity), 0 if liquidity == 0


@dataclass(frozen=True)
class SwapResult:
    amount0: int                # pool perspective, as in the Swap event
    amount1: int
    sqrt_price_x96: int
    tick: int
    liquidity: int
    fee_growth_global_delta_x128: int   # on the input token side
    steps: tuple[SwapStep, ...]


def protocol_fee_cut(dex: str, fee_amount: int, fee_protocol: int, zero_for_one: bool) -> int:
    """uni_v3: fee_amount // d with d = fp % 16 (zeroForOne) or fp >> 4; 0 if d == 0.
    pcs_v3: fee_amount * p // 10000 with p = fp % 65536 (zeroForOne) or fp >> 16."""
    if dex == "uni_v3":
        d = fee_protocol % 16 if zero_for_one else fee_protocol >> 4
        return fee_amount // d if d else 0
    if dex == "pcs_v3":
        p = fee_protocol % 65536 if zero_for_one else fee_protocol >> 16
        return fee_amount * p // 10000 if p else 0
    raise ValueError(f"unknown dex: {dex!r}")


def simulate_swap(*, dex: str, sqrt_price_x96: int, tick: int, liquidity: int, fee: int, fee_protocol: int,
                  tick_spacing: int, bitmap: dict[int, int], liquidity_net: dict[int, int], zero_for_one: bool,
                  amount_specified: int, sqrt_price_limit_x96: int | None = None) -> SwapResult:
    """amount_specified > 0 = exact input, < 0 = exact output (v3 convention).
    sqrt_price_limit_x96 None -> MIN_SQRT_RATIO+1 / MAX_SQRT_RATIO-1. Raises ValueError on invalid limit (like the pool).
    bitmap: word -> 256-bit int (compressed ticks); liquidity_net: initialized tick -> liquidityNet. Inputs are not mutated.
    """
    if amount_specified == 0:
        raise ValueError("AS: amount specified is zero")
    limit = sqrt_price_limit_x96
    if limit is None:
        limit = MIN_SQRT_RATIO + 1 if zero_for_one else MAX_SQRT_RATIO - 1
    if zero_for_one:
        if not (MIN_SQRT_RATIO < limit < sqrt_price_x96):
            raise ValueError("SPL: invalid price limit")
    elif not (sqrt_price_x96 < limit < MAX_SQRT_RATIO):
        raise ValueError("SPL: invalid price limit")

    exact_input = amount_specified > 0
    remaining = amount_specified
    calculated = 0
    sp = sqrt_price_x96
    liq = liquidity
    fee_growth = 0
    steps: list[SwapStep] = []

    while remaining != 0 and sp != limit:
        sp_start = sp
        step_liq = liq
        tick_next, initialized = next_initialized_tick_within_one_word(bitmap, tick, tick_spacing, zero_for_one)
        if tick_next < MIN_TICK:
            tick_next = MIN_TICK
        elif tick_next > MAX_TICK:
            tick_next = MAX_TICK
        sp_next_tick = get_sqrt_ratio_at_tick(tick_next)
        target = limit if ((sp_next_tick < limit) if zero_for_one else (sp_next_tick > limit)) else sp_next_tick

        sp, amount_in, amount_out, fee_amount = compute_swap_step(sp, target, liq, remaining, fee)

        if exact_input:
            remaining -= amount_in + fee_amount
            calculated -= amount_out
        else:
            remaining += amount_out
            calculated += amount_in + fee_amount

        pfee = protocol_fee_cut(dex, fee_amount, fee_protocol, zero_for_one)
        growth = mul_div(fee_amount - pfee, Q128, liq) if liq > 0 else 0
        fee_growth = (fee_growth + growth) & _MASK256   # Solidity uint256 wraparound

        crossed = sp == sp_next_tick
        if crossed:
            if initialized:
                net = liquidity_net[tick_next]
                liq = add_delta(liq, -net if zero_for_one else net)
            tick = tick_next - 1 if zero_for_one else tick_next
        elif sp != sp_start:
            tick = get_tick_at_sqrt_ratio(sp)

        steps.append(SwapStep(sp_start, sp, tick_next, initialized, crossed, step_liq, amount_in, amount_out,
                              fee_amount, pfee, growth))

    if zero_for_one == exact_input:
        amount0, amount1 = amount_specified - remaining, calculated
    else:
        amount0, amount1 = calculated, amount_specified - remaining
    return SwapResult(amount0, amount1, sp, tick, liq, fee_growth, tuple(steps))
