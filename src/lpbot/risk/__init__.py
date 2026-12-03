"""WP5 — gates, kill switch, caps (architecture spec §5). Thresholds come only from config/risk.yaml.

Public API:
  Observation dataclasses (risk/observations.py) — everything the kill switch looks at, produced by WP3/WP6.
  KillSwitch(cfg: dict).evaluate(now_ts, obs) -> list[KillEvent] ; .level(slot) -> KillLevel ; .can_open / .can_remint ;
       .reset_halt(by="owner") ; .resume_slot(slot, by="owner"). Clear events carry level NONE and detail "CLEARED: ...",
       alert-only events level NONE and detail "ALERT: ...".
  caps.allowed_usd(slot, portfolio_usd, risk_cfg, targets_cfg, chain, inrange_liquidity_usd, exit_cost_bps,
       chain_used_usd=0) -> (usd, reasons)
  gates (online, read-only; each takes an rpc object): exit_quote_cost_bps(rpc, chains_cfg, meta, amount_in_raw,
       zero_for_one) -> bp ; token_status(rpc, token, baseline=None) -> dict ;
       sell_tax_estimate(rpc, token, pool, amount_raw) -> (tax | None, reason)
"""
from lpbot.risk import caps, gates
from lpbot.risk.caps import allowed_usd
from lpbot.risk.gates import (GateError, exit_cost_gate, exit_quote_cost_bps, sell_tax_estimate, sell_tax_gate,
                              token_status, token_status_gate)
from lpbot.risk.killswitch import KillSwitch, next_monday_utc, week_start_utc
from lpbot.risk.observations import Observations, PortfolioObs, SlotObs, TokenStatus

__all__ = ["caps", "gates", "allowed_usd", "GateError", "exit_cost_gate", "exit_quote_cost_bps", "sell_tax_estimate",
           "sell_tax_gate", "token_status", "token_status_gate", "KillSwitch", "next_monday_utc", "week_start_utc",
           "Observations", "PortfolioObs", "SlotObs", "TokenStatus"]
