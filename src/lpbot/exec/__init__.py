"""WP7 — transaction construction + eth_call preflight ONLY. Sending is NOT implemented until owner rules on OQ-9.

Public API:
  build_open(meta, chains_cfg, wallet, decision, amount0, amount1, slippage_bps, deadline, *, current_sqrt_price=None)
  build_rebalance(meta, chains_cfg, wallet, position, decision, current_sqrt_price, slippage_bps, deadline, ...) -> TxPlan
      (signature extended backward-compatibly from the original contract: deadline + current_sqrt_price instead of quotes;
       optional keyword quote_out callable overrides the local spot quote)
  build_exit(meta, chains_cfg, wallet, position, current_sqrt_price, slippage_bps, deadline, ...) -> TxPlan
  preflight(rpc, plan, wallet, overrides=None, block="latest") -> PreflightResult        (eth_call only)
  funded_overrides(rpc, token_amounts, wallet, spenders) -> state overrides for simulation
  check_plan(plan, chains_cfg, targets_cfg, token_whitelist) -> list[str] violations (empty = allowed)
      every Call.to must be in chains.yaml (npm/router/quoter/multicall) or a whitelisted pool token; exact approvals
  Signer protocol: UnavailableSigner.sign(plan) -> raises NotImplementedError("OQ-9 pending ...")

There is no code path that signs or sends a transaction.
"""
from lpbot.exec import encode  # noqa: F401
from lpbot.exec.allowlist import check_plan, check_plan_default, whitelist_tokens  # noqa: F401
from lpbot.exec.preflight import funded_overrides, merge_overrides, preflight, revert_reason  # noqa: F401
from lpbot.exec.signer import Signer, UnavailableSigner  # noqa: F401
from lpbot.exec.txbuild import (build_exit, build_open, build_rebalance, exit_target_leg, local_quote,  # noqa: F401
                                swap_size_to_target)
