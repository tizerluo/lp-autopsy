# Security Policy & Risk Disclosure

## Financial & Empirical Risk Warning

**`lpbot` is research and infrastructure software provided strictly "AS IS" under the Apache-2.0 License, without any warranty or guarantee of profitability.**

1. **Unaudited Execution Code**: Although `lpbot` includes strict fail-closed execution guards (`SendGuard`, per-tx/per-UTC-day caps, `eth_call` preflight simulation, residual ERC-20 allowance revocation, and `inflight.json` crash pauses), the codebase has **not** undergone an external third-party security audit.
2. **Structural LVR / Impermanent Loss Reality**: Unhedged concentrated liquidity provision on Uniswap v3/v4 and PancakeSwap v3/Infinity faces continuous **Loss-Versus-Rebalancing (LVR)**. Over 49 days of live and paper evaluation across BSC and Robinhood Chain (detailed in [docs/empirical-findings.md](docs/empirical-findings.md)), passive/reactive unhedged LP strategies struggled to clear fees-over-LVR + rebalancing friction + gas. Do **not** deploy meaningful capital without validating edge in paper mode and understanding delta exposure.
3. **Default-Safe Posture**:
   - Paper mode never accesses private keys or signs transactions.
   - Live mode (`lpbot live follow`) is dry-run unless explicitly passed `--armed`.
   - The read-only dashboard binds strictly to `127.0.0.1` and never exposes signing or owner mutations.
   - The MCP server (`lpbot mcp`) never reads private keys, never signs or broadcasts transactions, and never arms live execution.

## Key Management Rules

- Never commit private keys, `.env` files, wallet keystores, or RPC API tokens to version control.
- For Linux / container deployments, generate hot wallets with `lpbot wallet wallet-create --backend encfile`, storing encrypted keys (`mode 600`) inside a dedicated `mode 700` directory outside the repository.
- Keep live wallets strictly isolated and capped to small dust budgets (`SendGuard` defaults: `$100/tx`, `$200/UTC-day`).
- Always rehearse live changes against a local Anvil fork (`lpbot live forkcheck`) before arming mainnet execution.

## Reporting a Vulnerability

If you discover a security bug (e.g., allowance leak, guard bypass, key-handling flaw, or dashboard injection vulnerability):

- **Do not** open a public issue with exploit details.
- Report privately via GitHub Security Advisories on this repository, including reproduction steps and affected module/version.
- We will acknowledge reports within 72 hours and coordinate a fix before public disclosure.
