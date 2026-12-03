"""Position caps (architecture spec §5.1). All limits come from risk.yaml / targets.yaml."""
from __future__ import annotations


def allowed_usd(slot: str, portfolio_usd: float, risk_cfg: dict, targets_cfg: dict | None, chain: str,
                inrange_liquidity_usd: float | None, exit_cost_bps: float | None,
                chain_used_usd: float = 0.0) -> tuple[float, list[str]]:
    """Largest USD size that may be minted into `slot` now -> (usd, reasons).

    `reasons` lists every constraint that binds (equals the final size) or forbids minting (size 0).
    Constraints: slot share (min of risk caps.slot_share and targets cap_share), chain share minus what the chain
    already holds (`chain_used_usd`), max share of in-range liquidity, max exit cost at mint.
    """
    caps = risk_cfg["caps"]
    reasons: list[str] = []
    if portfolio_usd <= 0:
        return 0.0, ["portfolio_usd <= 0"]

    max_exit = caps["max_exit_cost_bps_at_mint"]
    if exit_cost_bps is not None and exit_cost_bps > max_exit:
        return 0.0, [f"exit_cost {exit_cost_bps:.1f}bp > max_exit_cost_bps_at_mint {max_exit}"]

    limits: dict[str, float] = {}
    shares = [s for s in (caps.get("slot_share", {}).get(slot),
                          ((targets_cfg or {}).get("slots", {}).get(slot) or {}).get("cap_share")) if s is not None]
    if shares:
        limits[f"slot_share[{slot}]={min(shares)}"] = min(shares) * portfolio_usd
    cs = caps.get("chain_share", {}).get(chain)
    if cs is not None:
        limits[f"chain_share[{chain}]={cs}"] = max(0.0, cs * portfolio_usd - chain_used_usd)
    if inrange_liquidity_usd is not None:
        limits[f"max_share_of_inrange_liquidity={caps['max_share_of_inrange_liquidity']}"] = \
            max(0.0, caps["max_share_of_inrange_liquidity"] * inrange_liquidity_usd)
    if not limits:
        return portfolio_usd, ["no cap configured for slot"]
    usd = min(limits.values())
    reasons = [k for k, v in limits.items() if v <= usd + 1e-9]
    return float(usd), reasons
