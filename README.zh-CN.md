# lp-autopsy

**一个开源的集中流动性 LP 机器人，以及一份诚实的 49 天「尸检报告」：为什么无对冲 LP 难以跑赢持币。**

> Python 包与 CLI 命令名仍为 `lpbot`。

**集中流动性（Uniswap v3/v4 & PancakeSwap v3/Infinity）纸面回放引擎、防错实盘执行器、只读看板、多渠道告警与 MCP Server**

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776ab.svg)](pyproject.toml)

[English](README.md) | 简体中文

> **实证风险提示（投入真金白银前必读）**
> `lpbot` 是一套研究与工程基础设施，**不是**「躺赚印钞机」。在 BSC 与 Robinhood Chain 上连续 49 天的逐笔纸面回放与小额实盘对照中，我们验证了**无对冲的被动/响应式集中做市在结构上持续面临 LVR（再平衡损失）逆风**，名义手续费 APR 往往高估真实净收益。因此我们主动停止了无对冲实盘运行，并将整套经过实战检验的工程栈完整开源，方便研究者诚实评估策略或在此基础上叠加永续对冲、动态费率 Hook 等结构性 Alpha。实盘前请务必阅读 [docs/empirical-findings.md](docs/empirical-findings.md) 与 [SECURITY.md](SECURITY.md)。

---

## 核心能力

- **逐笔精确 AMM 回放（`lpbot.paper`, `lpbot.v4`）**：基于真实链上快照与 `Swap`/`Mint`/`Burn`/`Flash` 原始事件，在 tick bitmap 上精确模拟 Uniswap v3、PancakeSwap v3、Uniswap v4（`PoolManager`）与 PancakeSwap Infinity CL（`CLPoolManager`）。统一核算 `net_vs_hodl`（手续费 − 无常损失 − 换币冲击 − Gas），支持多档区间宽度并行对照（`k=0.5 / 1.0 / 2.0 / 6.0 / 10.0 / strict`）。
- **Uniswap v4 / PancakeSwap Infinity Hook 安全审计（`lpbot.v4.hooks`）**：离线解码 v4 Hook 地址低 14 位与 Infinity `bytes32` 参数位图，自动拦截可改写金额流的 `returnsDelta` Hook 及零费率陷阱池。
- **三层风控与熔断体系（`lpbot.risk`）**：涵盖 24h/7d 跌幅止损、持续流动性抽干检测（`liquidity_drop`）、开仓退出滑点模拟门控、财报/事件日历冻结、迟滞恢复带、以及持久日志化的 Owner 人工放行机制。
- **Fail-Closed 实盘执行器（`lpbot.exec`, `lpbot.live`）**：
  - 默认 **dry-run**，仅在显式传入 `--armed` 时广播交易。
  - 支持本地加密钱包（`--signer local`，Linux/macOS 通用 AES-256-CBC `encfile` 或 macOS Keychain），也支持 OnchainOS 与本地 Anvil Fork 模拟签名。
  - `SendGuard` 强制单笔/单 UTC 日美元限额、`eth_call` 预演、`inflight.json` 崩溃停机保护，以及每次操作后自动将 ERC-20 授权清零。
- **零依赖只读双语看板（`lpbot.dashboard`）**：仅绑定 `127.0.0.1`、严格 CSP、静态白名单、中英双语界面，完全不导入执行模块也不接触私钥。
- **多渠道脱敏告警（`lpbot.notify`）**：仅读取结构化字段（绝不外泄原始 RPC 报错、地址、哈希或 URL），支持通用 HTTP Webhook、Telegram Bot、可选自建 Cloudflare Email Worker，或纯本地 `events.jsonl` 模式。
- **原生 AI Agent 接口（`lpbot mcp` + `skills/lpbot/SKILL.md`）**：纯标准库 JSON-RPC 2.0 stdio MCP Server，暴露 5 个安全工具（状态查询、候选池列表、v4 Hook 审计、离线周报、纸面 Owner 队列），永不读取私钥、永不启动实盘广播。

---

## 5 分钟上手（纸面模式，零密钥要求）

环境要求：**Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)（若在 Linux 上创建 `encfile` 钱包需 `openssl`；运行看板 DOM 测试需 Node.js 20+）。

```bash
# 1. 安装依赖
uv sync

# 2. 复制干净的新手配置模板（默认 live_allocation_usd = 0，纯纸面）
uv run lpbot init-config --out ./config

# 3. 使用公共 RPC 初始化纸面状态并跑通一步
uv run lpbot init --state-dir ./state/paper --cfg-dir ./config
uv run lpbot once --state-dir ./state/paper --cfg-dir ./config

# 4. 查看状态或启动本地只读看板（http://127.0.0.1:8790）
uv run lpbot status --state-dir ./state/paper
uv run lpbot dashboard --port 8790 --status ./state/paper/status.json
```

### Docker Compose 一键启动（纸面 + 只读看板）

```bash
cp .env.example .env
docker compose up --build
```

---

## 统一 CLI 速查（`lpbot`）

| 命令 | 用途 |
|---|---|
| `lpbot init-config --out ./config` | 从 `config.example/` 复制干净配置 |
| `lpbot init` / `once` / `run` | 初始化 / 单步 / 持续运行纸面引擎 |
| `lpbot status [--json]` / `lpbot report` | 查看当前状态或离线重建周报 |
| `lpbot owner {resume-slot,resume-pool,reset-halt} --note "..."` | 写入纸面风控放行请求 |
| `lpbot observe {once,run,status,report}` | 运行独立候选池多档观察进程 |
| `lpbot scan` / `lpbot scan-v4` | 链上 v3 与 v4/Infinity 候选池扫描 |
| `lpbot wallet {wallet-create,wallet-show,wallet-check,send-status,send-revoke,send-resume,roundtrip}` | 加密热钱包与 `SendGuard` 恢复工具 |
| `lpbot live {follow,verify,forkcheck}` | 实盘跟随器（默认演练）、链上核验与 Anvil Fork 彩排 |
| `lpbot dashboard` / `lpbot export-books` | 只读回环看板与账本导出 |
| `lpbot notify` | 结构化告警分类与 Webhook / Telegram / 邮件派发 |
| `lpbot mcp` | 面向 AI Agent 的 JSON-RPC 2.0 stdio MCP Server |

---

## 接入 AI Agent（MCP + Skill）

在 Claude Code、Codex、Cursor、Gemini CLI 等客户端中配置：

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

仓库内置 `skills/lpbot/SKILL.md`，可直接安装到 Agent 技能目录中复用安全工作流。

---

## 测试验证

```bash
uv run pytest -q
```

离线测试套件覆盖 AMM 数学、逐笔回放、三层风控、v4/Infinity Hook 解码、看板 DOM 回归、多渠道告警、MCP Server 及开源隐私卫生检查（`tests/test_oss_hygiene.py`）。

## 开源协议

基于 [Apache License 2.0](LICENSE) 发布。
