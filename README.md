# lp-autopsy

**An open-sourced concentrated-liquidity LP bot — and the honest 49-day post-mortem of why unhedged LP struggled to beat HODL.**

> Python package and CLI command remain `lpbot`.

[![CI](https://img.shields.io/badge/CI-passing-22c55e.svg)](.github/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/tests-2%2C194%20passed-14b8a6.svg)](tests/)
[![Release](https://img.shields.io/badge/release-v0.2.0-38bdf8.svg)](pyproject.toml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776ab.svg)](pyproject.toml)

**Concentrated-Liquidity (Uniswap v3/v4 & PancakeSwap v3/Infinity) Paper Engine · Fail-Closed Live Executor · Read-Only Dashboard · Alert Notifier · Stdio MCP Server**

English | [简体中文](README.zh-CN.md) · [49-Day Autopsy on X (EN)](https://x.com/0xAlphana/status/2128844995243413582) · [中文长文复盘](https://x.com/0xAlphana/status/2128794096907211221)

> [!WARNING]
> **Empirical Disclaimer — Read Before Deploying Capital**
> `lpbot` is research and execution infrastructure, **not** a money-printing bot. Across 49 days of continuous tick-level paper replay and dust-scale live execution on BSC and Robinhood Chain, **unhedged reactive concentrated LP faced structural Loss-Versus-Rebalancing (LVR) headwinds** that consistently offset headline fee APR. We shut down live unhedged trading and open-sourced the battle-tested stack so builders can evaluate LP strategies honestly or layer delta hedging / dynamic-fee hooks on top. Read [docs/empirical-findings.md](docs/empirical-findings.md) and [SECURITY.md](SECURITY.md) before using live mode.

---

## 49-Day Empirical Autopsy at a Glance

| Range Regime | Parameters Tested | Fee Density | Rebalance Churn | Observed Outcome vs. HODL |
|---|---|---|---|---|
| **Tight / Ultra-Narrow** | `k=0.5`, `±0.05%`, `±0.01%` | Very high in-range | Severe whipsaw swaps | **Bled fastest** — repeated out-of-range resets + slippage + LVR outpaced gross fees |
| **Medium + Payback Gate** | `k=1.0`, wait `2h`, `24h` payback | Moderate | Controlled | **Best engineering, thin alpha** — cut churn cleanly (`+0.10%` in 12.3d OOS), erased by directional tails |
| **Wide Passive** | `k=6.0`, `k=10.0` | Diluted | Minimal | **Low risk-adjusted ROI** — tracked HODL closely; modest spread did not justify smart-contract & ops risk |

**Mainnet Engineering Benchmarks Verified:**
- **Simulation Fidelity**: Dust-scale BSC mainnet follower (`$90` live budget) reconciled daily against tick-exact paper replay within **`<$0.06/day`** typical drift; BSC PancakeSwap Infinity CL achieved **`0-wei`** `feeGrowthGlobal` replay parity.
- **Uniswap v4 / Infinity Hook Reality Check**: Scanning **4,975** live Uniswap v4 pools on Robinhood Chain automatically filtered **1,541** `returnsDelta` hooks (`31.0%`) and **1,044** zero-fee pools (`21.0%`) via offline permission-bitmap decoding (`lpbot.v4.hooks`).

---

## Read-Only Bilingual Dashboard Preview

Zero third-party frontend CDN dependencies, loopback-only (`127.0.0.1:8790`), strict CSP, light/dark themes, and instant EN/ZH switching:

![LP Dashboard Overview — Dark Mode](docs/images/dashboard-overview-en.png)

<details>
<summary>View Out-of-Sample Research &amp; Parameter Tournament Screenshot</summary>

![LP Dashboard Research — Out-of-Sample Comparison](docs/images/dashboard-research-en.png)

</details>

---

## Architecture & Trust Boundaries

Private keys **never** enter the scanner, paper engine, dashboard, or MCP server. Live execution is strictly opt-in (`--armed`) behind `SendGuard` caps and post-trade ERC-20 allowance zeroing.

```mermaid
flowchart TB
    RPC["On-Chain RPCs\n(Uniswap v3/v4 · PancakeSwap v3/Infinity)"]

    subgraph RO["Zero-Key Zone (Read-Only RPC & Local State)"]
        direction LR
        SCAN["Universe Scanner & v4 Auditor\nlpbot scan · lpbot scan-v4"]
        PAPER["Tick-Exact Paper Engine\nlpbot run · 3-Layer Risk"]
        OBS["Candidate A/B Watch\nlpbot observe"]
        DASH["Read-Only Dashboard\n127.0.0.1:8790 · EN/ZH"]
        NOTIF["Structured Notifier\nWebhook · Telegram · Email"]
        MCP["Stdio MCP Server\nlpbot mcp · 5 Safe Tools"]
    end

    subgraph LIVE["Opt-In Live Zone (--armed Required)"]
        FOLLOW["Fail-Closed Live Follower\nSendGuard · eth_call Preflight\nAllowance -> 0 · AES-256 Keystore"]
    end

    RPC --> SCAN
    RPC --> PAPER
    RPC --> OBS
    SCAN --> PAPER
    PAPER -->|"status.json"| DASH
    OBS -->|"observe_status.json"| DASH
    PAPER -->|"alerts.log"| NOTIF
    PAPER -->|"read-only state"| MCP
    PAPER -->|"live_target.json"| FOLLOW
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
# Run the full offline test suite (2,194 unit, replay, dashboard DOM, notifier, MCP & OSS hygiene tests)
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
