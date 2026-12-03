"""Paper replay adapter for Uniswap v4 and PancakeSwap Infinity CL pools.

Reuses the exact v3math tick-stepping and fee-accrual engine (`PoolReplayer`) while
adapting three v4/Infinity protocol differences without mutating legacy v3 code:
  1. `Swap` events use caller-perspective BalanceDelta signs (negated vs v3).
  2. Dynamic-fee pools carry the active `fee` per swap (and Infinity carries `protocolFee` in pips).
  3. `ModifyLiquidity` merges Mint (+delta) and Burn (-delta) into a single signed event.

Protocol-fee integer math verified bit-exact (0-wei delta across live BSC Infinity CL swaps, 2026-12-02):
  swapFee = ev.fee (total fee charged on swap step)
  protocol_fee_cut = fee_amount if pfee_pips >= swapFee else ((amount_in + fee_amount) * pfee_pips) // 1_000_000
  lp_fee = fee_amount - protocol_fee_cut
"""
from __future__ import annotations

from dataclasses import replace
from typing import Callable

from lpbot.accounting.replay import PoolReplayer, QuoteCoverageError, ReplayRecord, _QuoteBitmap
from lpbot.types import BurnEvent, FullSnapshot, MintEvent, PoolMeta, SwapEvent
from lpbot.v3math import Q128, SwapResult, SwapStep, mul_div, simulate_swap
from lpbot.v4.codec import V4ModifyLiquidityEvent, V4SwapEvent
from lpbot.v4.hooks import is_dynamic_fee

_MASK256 = (1 << 256) - 1
_FALLBACK_DYNAMIC_QUOTE_FEE = 3000


def v4_protocol_fee_pips(packed_protocol_fee: int, zero_for_one: bool) -> int:
    """Extract directional protocol fee in pips (1e-6) from packed uint24 slot0.protocolFee."""
    return (packed_protocol_fee & 0xFFF) if zero_for_one else ((packed_protocol_fee >> 12) & 0xFFF)


def _apply_v4_protocol_fee(res: SwapResult, swap_fee: int, pfee_pips: int) -> SwapResult:
    """Adjust step protocol_fee & fee_growth_delta_x128 using v4/Infinity pips formula."""
    if pfee_pips <= 0:
        return res
    new_steps: list[SwapStep] = []
    total_growth = 0
    for st in res.steps:
        if st.fee_amount <= 0:
            pfee_cut = 0
        elif pfee_pips >= swap_fee:
            pfee_cut = st.fee_amount
        else:
            pfee_cut = min(st.fee_amount, ((st.amount_in + st.fee_amount) * pfee_pips) // 1_000_000)
        lp_fee = st.fee_amount - pfee_cut
        growth = mul_div(lp_fee, Q128, st.liquidity) if st.liquidity > 0 else 0
        total_growth = (total_growth + growth) & _MASK256
        new_steps.append(replace(st, protocol_fee=pfee_cut, fee_growth_delta_x128=growth))
    return replace(res, fee_growth_global_delta_x128=total_growth, steps=tuple(new_steps))


class V4PoolReplayer(PoolReplayer):
    """Exact-integer event replayer for safe Uniswap v4 & PancakeSwap Infinity CL pools."""

    def __init__(self, meta: PoolMeta, snap: FullSnapshot, *, pool_id: str, flash_fees_since: int | None = None):
        self.pool_id = pool_id.lower()
        self.dynamic_fee = is_dynamic_fee(meta.fee)
        self._active_swap_fee: int | None = None
        self._active_swap_pfee: int | None = None
        self._last_swap_fee: int | None = None if self.dynamic_fee else meta.fee
        super().__init__(meta, snap, flash_fees_since=flash_fees_since)

    def _effective_pfee_pips(self, z: bool) -> int:
        if self._active_swap_pfee is not None:
            return int(self._active_swap_pfee)
        return v4_protocol_fee_pips(self.fee_protocol, z)

    def _simulate(self, z: bool, amount: int, limit: int | None) -> SwapResult:
        fee = self._active_swap_fee if self._active_swap_fee is not None else self.meta.fee
        if is_dynamic_fee(fee):
            raise ValueError("dynamic-fee pool requires per-swap fee override")
        res = simulate_swap(
            dex="uni_v3",
            sqrt_price_x96=self.sqrt_price_x96,
            tick=self.tick,
            liquidity=self.liquidity,
            fee=fee,
            fee_protocol=0,
            tick_spacing=self.meta.tick_spacing,
            bitmap=self.ticks.bitmap,
            liquidity_net=self.ticks.liquidity_net,
            zero_for_one=z,
            amount_specified=amount,
            sqrt_price_limit_x96=limit,
        )
        return _apply_v4_protocol_fee(res, fee, self._effective_pfee_pips(z))

    def quote(
        self,
        zero_for_one: bool,
        amount_specified: int,
        sqrt_price_limit_x96: int | None = None,
        *,
        require_coverage: bool = False,
        coverage_check: Callable[[tuple[int, ...]], bool] | None = None,
    ) -> SwapResult:
        """Exact local quote for v4/Infinity pools (used by Ledger rebalance costing)."""
        fee = self._last_swap_fee if self._last_swap_fee is not None else (
            _FALLBACK_DYNAMIC_QUOTE_FEE if is_dynamic_fee(self.meta.fee) else self.meta.fee
        )
        bitmap = _QuoteBitmap(self.ticks.bitmap)
        start_word = (self.tick // self.meta.tick_spacing) >> 8
        result = None
        try:
            raw = simulate_swap(
                dex="uni_v3",
                sqrt_price_x96=self.sqrt_price_x96,
                tick=self.tick,
                liquidity=self.liquidity,
                fee=fee,
                fee_protocol=0,
                tick_spacing=self.meta.tick_spacing,
                bitmap=bitmap,
                liquidity_net=self.ticks.liquidity_net,
                zero_for_one=zero_for_one,
                amount_specified=amount_specified,
                sqrt_price_limit_x96=sqrt_price_limit_x96,
            )
            result = _apply_v4_protocol_fee(raw, fee, v4_protocol_fee_pips(self.fee_protocol, zero_for_one))
        finally:
            end_word = start_word if result is None else (result.tick // self.meta.tick_spacing) >> 8
            words = bitmap.words | set(range(min(start_word, end_word), max(start_word, end_word) + 1))
            missing = tuple(sorted(words - self.ticks.covered_words))
            enforced = coverage_check(missing) if missing and coverage_check is not None else False
        if missing and (require_coverage or enforced):
            raise QuoteCoverageError(missing)
        return result

    def apply(self, ev) -> ReplayRecord:
        if isinstance(ev, V4SwapEvent):
            if ev.pool_id.lower() != self.pool_id:
                raise ValueError(f"pool_id mismatch: {ev.pool_id} != {self.pool_id}")
            v3_swap = SwapEvent(
                block=ev.block,
                log_index=ev.log_index,
                tx=ev.tx,
                amount0=ev.pool_amount0,
                amount1=ev.pool_amount1,
                sqrt_price_x96=ev.sqrt_price_x96,
                liquidity=ev.liquidity,
                tick=ev.tick,
                ts=ev.ts,
            )
            self._active_swap_fee = ev.fee
            self._active_swap_pfee = ev.protocol_fee if ev.protocol == "pcs_infinity_cl" else None
            if 0 < ev.fee < 1_000_000:
                self._last_swap_fee = ev.fee
            try:
                return super().apply(v3_swap)
            finally:
                self._active_swap_fee = None
                self._active_swap_pfee = None

        if isinstance(ev, V4ModifyLiquidityEvent):
            if ev.pool_id.lower() != self.pool_id:
                raise ValueError(f"pool_id mismatch: {ev.pool_id} != {self.pool_id}")
            if ev.liquidity_delta == 0:
                if ev.block <= self.snap_block:
                    raise ValueError(f"event at block {ev.block} is not after the snapshot block {self.snap_block}")
                key = (ev.block, ev.log_index)
                if self.last_key is not None and key <= self.last_key:
                    raise ValueError(f"out-of-order event {key} (last applied {self.last_key})")
                self._merge_coverage(ev.block)
                self.last_key = key
                return ReplayRecord("noop", ev.block, ev.log_index)
            if ev.liquidity_delta > 0:
                return super().apply(MintEvent(
                    ev.block, ev.log_index, ev.tx, ev.sender,
                    ev.tick_lower, ev.tick_upper, ev.liquidity_delta, 0, 0, ev.ts,
                ))
            return super().apply(BurnEvent(
                ev.block, ev.log_index, ev.tx, ev.sender,
                ev.tick_lower, ev.tick_upper, -ev.liquidity_delta, 0, 0, ev.ts,
            ))

        return super().apply(ev)
