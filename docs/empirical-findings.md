# Empirical Findings: 49 Days of Unhedged Concentrated Liquidity (LVR vs. Fees)

> **Why this document exists**: Most open-source DeFi LP repositories ship optimistic backtests or cherry-picked APR screenshots. `lpbot` was built to answer a hard empirical question with deterministic event replay, real gas/slippage accounting, and live mainnet capital verification: **Can an unhedged concentrated-liquidity manager reliably beat HODL after fees, LVR, rebalance friction, and tail risk?**

## 1. Experimental Setup (49 Days Continuous Evaluation)

- **Venues**: BSC (PancakeSwap v3 + PancakeSwap Infinity CL) and Robinhood Chain (Uniswap v3 + Uniswap v4).
- **Methodology**:
  - Exact tick-level event replay (`Swap`, `Mint`, `Burn`, `Flash`) against on-chain snapshots — no mid-price interpolation or constant-depth shortcuts.
  - Parallel A/B range widths (`primary` `k=1.0`, shadow `k=0.5`, `k=2.0`, `k=6.0`, `k=10.0`, `strict`, plus ultra-narrow `±5 bps` / `±1 bps` observation tracks).
  - Real capital verification via a dust-scale live follower (`$90` mainnet BSC budget) reconciled daily against the paper engine to confirm simulator fidelity (`< $0.06` typical tracking deviation per day).
  - Multi-layer risk controls (price drop kill-switches, liquidity pull detectors, exit-quote impact gates, scheduled earnings freezes, and drawdown holds).

## 2. Headline Empirical Conclusions

1. **Unhedged Concentrated LP Faces Structural LVR Headwinds**
   - Across 49 days of continuous paper + live observation, **headline fee APR systematically overstates realized LP performance**.
   - In directional or volatile regimes, Loss-Versus-Rebalancing (LVR) plus rebalance swap impact (fee tier + price impact + gas) consistently eroded gross fee accrual:
     - **Tight ranges (`k=0.5`, `±1–5 bps`)** captured higher fee density while in-range, but rebalanced frequently and paid repeated swap + slippage tolls on whipsaw moves.
     - **Medium volatility-scaled ranges (`k=1.0` with payback gating)** reduced churn dramatically and achieved small positive gross fees, yet struggled to generate sustained risk-adjusted alpha over a simple HODL basket once tail drawdowns were included.
     - **Wide passive ranges (`k=6.0`, `k=10.0`)** minimized rebalancing cost and closely tracked HODL, earning modest net spread — often too low in annualized ROI to justify smart-contract, operational, and tail-risk exposure.
2. **Real-World Execution Fidelity Matters More Than Strategy Tweaks**
   - The biggest engineering gaps between toy LP scripts and real mainnet execution were not range formulas — they were:
     - **Exit liquidity illusions**: A pool showing high headline TVL can have shallow near-tick depth; capping position share of in-range liquidity (`<= 0.5%–5%`) and simulating full-exit slippage ex-fee (`max_exit_cost_bps_at_mint`) prevented trapped positions.
     - **One-tick boundary races during exits**: Building `decreaseLiquidity` with flat slippage minimums fails on-chain when price ticks across the range boundary before inclusion. Switching to band-aware decrease + exact receipt-measured residual swap solved this cleanly.
     - **Crash-safe allowance hygiene**: Interruptions mid-rebalance leave dangling ERC-20 approvals unless bracketed with `inflight.json` + fail-closed `SendGuard` revocation.
     - **Uniswap v4 / PancakeSwap Infinity hook traps**: Scanning live v4/Infinity pools immediately surfaced zero-fee pools and hooks with `returnsDelta` bits enabled, which break pure AMM accounting and must be filtered at the bitmap level (`lpbot.v4.hooks`).
3. **Why We Stopped Live Unhedged Trading and Open-Sourced `lpbot`**
   - After 49 days of empirical evidence, we concluded that **unhedged reactive LP on retail-scale capital is structurally weak**: the engineering stack worked reliably, risk controls prevented catastrophic losses, and live-vs-paper reconciliation stayed tight — yet the underlying alpha of unhedged spot LP did not justify ongoing operational attention.
   - Rather than shelving battle-tested DeFi infrastructure, we open-sourced the full stack so researchers and builders can reuse it as a foundation for strategies that *do* address LVR (e.g., perp-hedged delta-neutral LP, cross-venue CEX/DEX market making, hook-native dynamic fees, or MEV/JIT-aware quoting).

## 3. Structural Break-Even Intuition

For an unhedged concentrated position of half-width $w$ around spot price $P$ in a pool with fee tier $f$, approximate continuous-time break-even requires:

$$\text{Fee Rate} \approx f \cdot \frac{\text{Volume}}{\text{Active Depth}} \;>\; \text{LVR} \approx \frac{\sigma^2}{8} \cdot \text{Concentration}(w) + \text{Rebalance Friction}(w, f, \text{gas})$$

When volatility $\sigma$ rises without a proportional surge in uninformed (noise) order flow, informed arbitrageurs extract $\propto \sigma^2$ faster than fees accrue. Therefore:

- **What `lpbot` solves well**: Accurate tick-level simulation, on-chain pool discovery, v4 hook safety auditing, crash-safe execution, allowance zeroing, multi-layer kill-switches, and zero-trust observability.
- **What any profitable production LP strategy still needs on top**: Either (a) a genuine structural edge in **uninformed flow / fee share** (e.g., high noise-to-arbitrage pairs, incentives/emissions, or dynamic-fee v4 hooks), or (b) **delta hedging** (perps/options) to neutralize directional & LVR bleed.
