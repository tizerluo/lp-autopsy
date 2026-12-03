---
name: lpbot
description: Operate, inspect, and audit concentrated-liquidity (Uniswap v3/v4 & PancakeSwap v3/Infinity) paper strategies, v4 hooks, risk controls, and read-only dashboards using lpbot CLI or MCP tools.
---

# lpbot Agent Skill

Use this skill when inspecting LP strategy state, evaluating Uniswap v3/v4 or PancakeSwap v3/Infinity candidate pools, auditing v4/Infinity hook permissions, or running deterministic paper backtests with `lpbot`.

## Safety Boundaries (Always Enforce)

1. **Never arm mainnet execution automatically.** `lpbot live follow --armed` moves real capital and requires explicit human approval, a fresh local Anvil fork rehearsal (`lpbot live forkcheck`), and capped dust budgets.
2. **Never read, print, or export private keys.** Wallets live in macOS Keychain or `mode 600` AES-256-CBC `encfile` keystores outside the repository.
3. **Treat unhedged LP returns skeptically.** Concentrated liquidity faces continuous Loss-Versus-Rebalancing (LVR). Always measure `net_vs_hodl` (fees minus IL, slippage, and gas) rather than raw headline fee APR. See `docs/empirical-findings.md`.

## Preferred Tool Interface (MCP Server)

Register `lpbot mcp` in your MCP client configuration:

```json
{
  "mcpServers": {
    "lpbot": {
      "command": "lpbot",
      "args": ["mcp"]
    }
  }
}
```

Available MCP tools (all safe — zero private-key access, zero mainnet broadcasts):
- `lpbot_status` — Inspect paper engine, observation runner, and live reconciliation status JSON.
- `lpbot_list_candidates` — Read ranked v3 & v4/Infinity candidate pools from the on-chain universe scanner.
- `lpbot_audit_v4_hook` — Decode Uniswap v4 hook address bits or PancakeSwap Infinity `bytes32` parameters offline; immediately rejects return-delta hooks and zero-fee pools.
- `lpbot_report` — Read or rebuild offline weekly performance reports from the local SQLite store.
- `lpbot_owner_action` — Queue an audited paper-engine governance release (`resume_slot`, `resume_pool`, `reset_halt`) with a mandatory `--note`.

## Common CLI Workflows

1. **Bootstrap clean paper configs (zero secrets required):**
   ```bash
   lpbot init-config --out ./config
   lpbot init --state-dir ./state/paper --cfg-dir ./config
   lpbot once --state-dir ./state/paper --cfg-dir ./config
   ```
2. **Inspect status & start the local loopback dashboard:**
   ```bash
   lpbot status --state-dir ./state/paper --json
   lpbot dashboard --port 8790 --status ./state/paper/status.json
   ```
3. **Scan on-chain v3 & v4/Infinity pools:**
   ```bash
   lpbot scan --out ./state/universe --chains bsc robinhood
   lpbot scan-v4 --out ./state/universe --chains bsc robinhood
   ```
4. **Release a held paper slot (after reviewing the kill-switch cause):**
   ```bash
   lpbot owner --state-dir ./state/paper resume-slot main --note "reviewed cause and confirmed recovery"
   ```
5. **Rehearse live execution safely on a local Anvil fork:**
   ```bash
   lpbot wallet wallet-create --record ./wallet.record.json --name dust-1 --backend encfile
   lpbot live forkcheck --rpc-url http://127.0.0.1:8545 --paper-state ./state/paper --address 0x...
   ```
