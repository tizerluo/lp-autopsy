# lp-autopsy

**An open-sourced concentrated-liquidity LP bot — and the honest 49-day post-mortem of why unhedged LP struggled to beat HODL.**

> Python package and CLI command remain `lpbot`.

**Concentrated-Liquidity (Uniswap v3/v4 & PancakeSwap v3/Infinity) Paper Engine, Fail-Closed Live Executor, Read-Only Dashboard, Alert Notifier & MCP Server**

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776ab.svg)](pyproject.toml)

English | [简体中文](README.zh-CN.md)

> **Empirical Disclaimer — Read Before Deploying Capital**
> `lpbot` is research and execution infrastructure, **not** a money-printing bot. Across 49 days of continuous tick-level paper replay and dust-scale live execution on BSC and Robinhood Chain, we found that **unhedged reactive concentrated LP faces structural Loss-Versus-Rebalancing (LVR) headwinds** that frequently offset headline fee APR. We stopped live unhedged trading and open-sourced the full battle-tested stack so builders can evaluate LP strategies honestly or layer hedging / dynamic-fee hooks on top. Read [docs/empirical-findings.md](docs/empirical-findings.md) and [SECURITY.md](SECURITY.md) before using live mode.

---

## Architecture Overview

```
                     ┌──────────────────────────────────────┐
                     │   On-Chain RPCs (v3 / v4 / Infinity) │
                     └──────────────────┬───────────────────┘
                                        │ (read-only snapshots + event logs)
          ┌─────────────────────────────┼─────────────────────────────┐
          ▼                             ▼                             ▼
┌───────────────────┐       ┌───────────────────────┐     ┌──────────────────────┐
│  Universe Scanner │       │  Paper Engine (ops)   │     │  Observation Runner  │
│  `lpbot scan`     │──────▶│  Exact tick-level     │     │  `lpbot observe`     │
│  `lpbot scan-v4`  │       │  Swap/Mint/Burn/Flash │     │  Multi-arm A/B watch │
│  v4 Hook Auditor  │       │  replay + Risk Layers │     │  (v3 + v4/Infinity)  │
└───────────────────┘       └───────────┬───────────┘     └───────────┬──────────┘
                                        │ live_target.json            │ status.json
                    ┌───────────────────┼───────────────────┐         │
                    ▼                   ▼                   ▼         ▼
       ┌─────────────────────┐ ┌──────────────────┐ ┌─────────────────────────┐
       │ Live Follower       │ │ Alert Notifier   │ │ Read-Only Dashboard     │
       │ `lpbot live follow` │ │ `lpbot notify`   │ │ `lpbot dashboard`       │
       │ Fail-closed guard,  │ │ Webhook/Telegram │ │ 127.0.0.1:8790, zero    │
       │ preflight sim,      │ │ /CF Email Worker │ │ deps, EN/ZH bilingual   │
       │ allowance zeroing   │ └──────────────────┘ └─────────────────────────┘
       └─────────────────────┘
                                        │
                                        ▼
                       ┌────────────────────────────────┐
                       │ AI Agent Interface (`lpbot mcp`)│
                       │ Pure-stdlib JSON-RPC 2.0 stdio  │
                       │ + skills/lpbot/SKILL.md         │
                       └────────────────────────────────┘
```

## Key Capabilities

- **Exact Tick-Level AMM Replay (`lpbot.paper`, `lpbot.v4`)**: Replays real on-chain `Swap`, `Mint`, `Burn`, and `Flash` logs against tick bitmaps for Uniswap v3, PancakeSwap v3, Uniswap v4 (`PoolManager`), and PancakeSwap Infinity CL (`CLPoolManager`). Tracks `net_vs_hodl` (fees − IL − swap impact − gas) alongside parallel A/B shadow arms (`k=0.5`, `k=1.0`, `k=2.0`, `k=6.0`, `k=10.0`, `strict`).
- **Uniswap v4 & PancakeSwap Infinity Hook Safety Auditor (`lpbot.v4.hooks`)**: Decodes hook permission bitmaps (v4 address low-14 bits; Infinity `bytes32` parameters) and automatically rejects `returnsDelta` hooks and zero-fee pools.
- **Multi-Layer Risk & Kill-Switch Engine (`lpbot.risk`)**: 24h / 7d price drawdown stops, sustained depth-pull detection (`liquidity_drop`), exit-quote slippage gates (`max_exit_cost_bps_at_mint`), scheduled event/earnings freezes, hysteresis bands, and durable journaled owner holds (`resume-slot` / `resume-pool` / `reset-halt`).
- **Fail-Closed Live Executor (`lpbot.exec`, `lpbot.live`)**:
  - Default **dry-run** unless explicitly passed `--armed`.
  - Encrypted local keystore (`--signer local` with Linux/macOS AES-256-CBC `encfile` or macOS Keychain) plus optional OnchainOS and Anvil fork impersonation signers.
  - `SendGuard` enforces per-tx & per-UTC-day USD spend caps, `eth_call` preflight simulation, `inflight.json` crash pauses, and automatic post-trade ERC-20 allowance revocation back to `0`.
  - Band-aware kill exits prevent boundary-tick slippage reverts.
- **Zero-Dependency Read-Only Bilingual Dashboard (`lpbot.dashboard`)**: Loopback-only (`127.0.0.1`) HTTP server with strict CSP, static allowlist, and EN/ZH UI — never imports execution code or touches private keys.
- **Structured Multi-Channel Notifier (`lpbot.notify`)**: Redacts raw RPC errors/URLs/addresses, deduplicates alert storms, and dispatches via generic HTTP webhook, Telegram Bot API, optional self-hosted Cloudflare Email Worker, or local `events.jsonl` only.
- **Native AI Agent Integration (`lpbot mcp` + `skills/lpbot/SKILL.md`)**: Pure-stdlib JSON-RPC 2.0 stdio MCP server exposing 5 safety-bounded tools (`lpbot_status`, `lpbot_list_candidates`, `lpbot_audit_v4_hook`, `lpbot_report`, `lpbot_owner_action`). Never reads private keys or arms live execution.

---

## Quick Start (Paper Mode — Zero Secrets Required)

Requires **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/) (plus `openssl` if creating Linux `encfile` wallets, and Node.js 20+ only if running dashboard DOM tests).

```bash
# 1. Install dependencies
uv sync

# 2. Copy clean starter configs (live_allocation_usd = 0 by default)
uv run lpbot init-config --out ./config

# 3. Initialize paper state & execute one deterministic step using public RPCs
uv run lpbot init --state-dir ./state/paper --cfg-dir ./config
uv run lpbot once --state-dir ./state/paper --cfg-dir ./config

# 4. Inspect status or launch the read-only local dashboard (http://127.0.0.1:8790)
uv run lpbot status --state-dir ./state/paper
uv run lpbot dashboard --port 8790 --status ./state/paper/status.json
```

### Docker Compose (Paper + Read-Only Dashboard)

```bash
cp .env.example .env
docker compose up --build
```

---

## Unified CLI (`lpbot`)

| Command | Purpose |
|---|---|
| `lpbot init-config --out ./config` | Copy clean starter configs from `config.example/` |
| `lpbot init` / `once` / `run` | Initialize or run continuous paper-mode engine |
| `lpbot status [--json]` / `lpbot report` | Print status or rebuild offline weekly report |
| `lpbot owner {resume-slot,resume-pool,reset-halt} --note "..."` | Queue durable paper governance release |
| `lpbot observe {once,run,status,report}` | Independent multi-arm candidate observation runner |
| `lpbot scan` / `lpbot scan-v4` | On-chain v3 & v4/Infinity candidate scanner |
| `lpbot wallet {wallet-create,wallet-show,wallet-check,send-status,send-revoke,send-resume,roundtrip}` | Encrypted hot-wallet & `SendGuard` CLI |
| `lpbot live {follow,verify,forkcheck}` | Live follower (dry-run by default), on-chain verifier & Anvil fork rehearsal |
| `lpbot dashboard` / `lpbot export-books` | Read-only loopback dashboard & book exporter |
| `lpbot notify` | Alert classifier & webhook / Telegram / email worker dispatcher |
| `lpbot mcp` | Pure-stdlib JSON-RPC 2.0 stdio MCP server for AI agents |

---

## Live Execution Safety Workflow (Opt-In Only)

Never run `--armed` directly without first creating a dust wallet and passing a local Anvil fork rehearsal:

```bash
# 1. Create an encrypted local wallet (defaults to encfile on Linux, keychain on macOS)
uv run lpbot wallet wallet-create --record ./wallet.record.json --name dust-1 --backend encfile

# 2. Dry-run the live follower (prints decision JSON, broadcasts nothing)
uv run lpbot live follow --paper-state ./state/paper --state ./state/live --signer local --record ./wallet.record.json

# 3. Rehearse open -> rebalance -> exit on a local Anvil fork
uv run lpbot live forkcheck --rpc-url http://127.0.0.1:8545 --paper-state ./state/paper --address 0xYOUR_WALLET

# 4. Arm only with dust capital & explicit caps
uv run lpbot live follow --paper-state ./state/paper --state ./state/live --signer local --record ./wallet.record.json --armed
```

---

## MCP Server & Agent Skill

Connect any MCP-compatible coding or ops agent (Claude Code, Codex, Cursor, Gemini CLI, etc.):

```json
{
  "mcpServers": {
    "lpbot": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/lpbot", "lpbot", "mcp"]
    }
  }
}
```

You can also install `skills/lpbot/SKILL.md` into your agent's skill directory for LVR-aware workflows and safety guardrails.

---

## Development & Testing

```bash
# Run the full offline test suite (1,500+ unit, replay, dashboard DOM, notifier, MCP & OSS hygiene tests)
uv run pytest -q
```

Fork tests (`tests/test_exec_fork*.py`) are opt-in via `LPBOT_FORK_TESTS=1` and never execute during default offline runs.

---

## Documentation

- [docs/empirical-findings.md](docs/empirical-findings.md) — 49-day empirical LVR vs. fee findings and break-even analysis
- [docs/adding-a-chain.md](docs/adding-a-chain.md) — Adding new EVM chains and v3/v4 DEX deployments
- [docs/risk-layers.md](docs/risk-layers.md) — Three-layer risk architecture
- [docs/owner-operations.md](docs/owner-operations.md) — Durable journaled owner release protocol
- [docs/residual-allowance.md](docs/residual-allowance.md) — Crash-safe ERC-20 allowance revocation design
- [docs/observation.md](docs/observation.md) — Candidate-pool A/B observation architecture
- [SECURITY.md](SECURITY.md) — Risk disclosure, key rules, and vulnerability reporting

## License

Licensed under the [Apache License 2.0](LICENSE).
