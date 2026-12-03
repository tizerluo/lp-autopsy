"""WP2 — local tick map + event replay + exact virtual-position fee accounting.

Public API:
  TickMap.from_snapshot(snap: FullSnapshot, tick_spacing) ; .apply_mint(ev, current_tick, fg0, fg1) ; .apply_burn(...)
       .cross(tick, fg0, fg1) -> liquidity_net ; .fee_growth_outside(tick) -> (o0, o1)
       .bitmap -> dict[int,int] ; .liquidity_net -> dict[int,int] ; .liquidity_gross -> dict[int,int]
  PoolReplayer(meta: PoolMeta, snap: FullSnapshot)
       .apply(ev: SwapEvent|MintEvent|BurnEvent|FlashEvent) -> ReplayRecord  (ordered by (block, log_index); ev.block > snap.state.block)
       .state -> PoolState (sqrt_price_x96, tick, liquidity, fee_growth_global0_x128, fee_growth_global1_x128, ...)
       .add_virtual(pos_id, tick_lower, tick_upper, liquidity) ; .remove_virtual(pos_id) -> (fees0, fees1)
       .virtual_fees(pos_id) -> (fees0, fees1)   raw token units, accrued since add_virtual
       .position_amounts(pos_id) -> (amount0, amount1) at the current price
       .quote(zero_for_one, amount_specified, sqrt_price_limit_x96=None) -> SwapResult   (exact local quote, no mutation)
  decode_events(raw_logs) -> list of Swap/Mint/Burn/Flash events (Flash is not decoded by fixtures_io.events but moves
       feeGrowthGlobal, so it must be replayed for invariant 2).
  ReplayRecord: kind, mode in {"exact_in","exact_in_limit","exact_out","exact_out_limit","unmatched"}, matched (bool),
       steps, virtual_fees per position (this event)
Invariants (tests): (1) after each swap, replayed sqrt_price/tick/liquidity == event; (2) replayed feeGrowthGlobal
== on-chain checkpoint values exactly whenever all swaps matched; (3) virtual fee <= pool LP fee
* L_virtual/(L_seg+L_virtual) per step.
"""
from lpbot.accounting.replay import FlashEvent, PoolReplayer, ReplayRecord, decode_events  # noqa: F401
from lpbot.accounting.tickmap import TickMap  # noqa: F401
