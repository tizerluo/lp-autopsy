# LOGS-FB：BSC 纸面日志源回退

只改变纸面 `PaperRunner` 的 BSC 事件日志路径，publicnode 为主、HyperRPC 为备用。共享 `chain/rpc.py`、`exec/`、`live/`、StatePoller 和 PaperEngine 均不改。Robinhood 保持原路径。现有显式 `--hyperrpc` 直用模式保留，不自动切回 publicnode。

## 切换与恢复

- 一个 BSC 轮询轮次统一使用一个日志源及该源报告的 head。一个轮次内即使 11 个池都失败，也只累计一次源失败。
- 主源连续失败 **3 轮**，或从首次失败已持续 **120 秒**，切到 HyperRPC。120 秒已到时，下一轮直接回退，不再追加一次已知坏源请求。
- 同轮有一个源请求失败后，尚未开始的池请求短路；已经在途的并发请求允许完成。日志源的每个 POST 最多等待 **10 秒**、不作内部自动重试，失败沿用 runner 原有的整轮退避。
- 回退后每 **300 秒**用 publicnode 自身 head 和首个在用池的 `[head, head]` 做一次探测。必须追上所有池已有 cursor，且连续 **3 次探测成功**，才切回；失败或源落后重置连续成功计数，不在探测间隔内反复试主源。
- 原来的 dataseed `head()` 读取失败时，BSC 日志路径立即切到 HyperRPC，并由 HyperRPC 的 `eth_blockNumber` 决定覆盖上界。dataseed head 仍不可读时不允许探测切回，以免重复切换。StatePoller 的状态读取仍走原 RPC，不宣称解决其独立故障。

dataseed head 保留单次失败即回退，是刻意的可用性取舍：当原链头读取已经失败，让日志立即采用备用源自己确认的 head 和日志，不再等待第二个失败轮次。代价是一次瞬断也至少在备用驻留约 15 分钟，直到 3 次探测通过；按下述单页费用假设约 $0.002–$0.014/15 分钟。这里没有声称单次错误证明主源持续故障，且 StatePoller 的原 RPC 依赖仍存在。单次故障后恢复仍必须等满 3 次探测的行为由测试明确覆盖。

阈值采用任务建议的 N=3、K=3、2 分钟与 5 分钟。3 秒基础轮询结合既有错误退避，在离线 E30 故障时间模型的 0/6/18 秒失败轮次后切换，42 秒由备用补齐数据；真实耗时还受当前轮状态读取及网络耗时影响，不承诺所有故障固定在一分钟内完成。

## Cursor、重扫与重放

查询上界使用**所选日志源自己的 head**，不会直接拿 dataseed 的更高 head 要求较慢日志源覆盖未来块，也不把失败视为空日志成功。如果源落后于任一池已存 cursor，整轮不抓日志、不回退 cursor、不删除已存日志；计为失败，待源追上或回退后再补齐。

正常读取仍使用原 `EventPoller.step_pool()` 的 `cursor - reorg_depth + 1` 窗口、原来的 hash/缺失日志重扫及 SQLite 主键去重。一次源读取要返回全部分页后才交给 EventPoller 处理；中途失败不提交该池的部分区间。分页初始 5000 块是已观察可用的请求大小，不是共识规则或所有服务商的硬上限；明确的范围/结果容量错误会继续缩小页，其他错误交给轮次回退和退避。

恢复探测只测试可用性，不写 SQLite、不推进 cursor。已经完成的其他池可保留进度，失败池随后从自身 cursor 补齐；引擎仍由最慢 cursor/状态检查点限定安全时间。重放继续只读 SQLite 和 journal，不访问日志源。

## 可观测性与费用

切换只发一条 `logs_source_switch`，字段为 `chain`、`from`、`to`、`reason`；切换 reason 只用 `primary_errors`、`primary_timeout`、`head_failed`、`public_recovered`。日志源错误另保留粗分类，供 `LogsUnavailable.reason`、`errors.last` 和 `rpc_error_burst.last` 定位故障：`dns` / `http_<状态码>` / `timeout` / `conn` / `rpc_<code>` / `range_limit` / `invalid` / `behind`。HTTP 状态码限定 100–599，RPC code 为整数 int32；分类来自异常类型、HTTP 状态或 JSON-RPC 结构化 code，不从任意错误原文猜测。例如 `logs 0x3098…: http_403`。同轮短路的其他池保留首次失败分类，不用笼统类别覆盖它。

纸面专用单 POST transport 保留原生 urllib 异常，立即投影后才跨层传播，不修改共享 `Rpc._post`，也不带出原文、URL 或 token。`state_poll` 恢复原来的 `secrets.redact` 日志路径，保留已有状态读取诊断信息；Robinhood 的既有行为不变。已经被旧 RPC 压成无结构字符串的异常无法安全还原细节时记 `invalid`，不会去解析可能敏感的字符串。

`status.json` 的 `feeds.bsc` 增加：

- `logs_source`：`publicnode` / `hyperrpc`。
- `logs_source_since`：本进程开始使用该源或最近切换的墙钟秒数。
- `hyper_calls`：**本进程 HyperRPC 物理 POST 尝试次数**，包含 head、日志页、容量缩页和失败/未知结果尝试。请求前计数，失败不退回；单 POST 无自动重试。重启从 0 计，SQLite cursor 与已有状态不重置。

按任务给定 $4/百万请求估算，11 个池 × 4500 次轮询约 49500 次日志请求/天，加约 4500 次源 head，即正常单页情况下约 **54000 请求/天 ≈ $0.216/天**；容量分页或失败会增加，实际以 `hyper_calls` 为准。publicnode 正常时不读取 HyperRPC 凭据、不发 HyperRPC 请求，费用接近 0。凭据仍通过原有 Rpc 的运行时懒加载机制读取，本次开发不访问 Keychain。

4500 轮/天是任务的估算假设，不是调用上限。若忽略 I/O 等待、按配置的 3 秒满频率运行，单页的 12 请求/轮约为 345600 请求/天，即约 $1.38/天；分页和失败另计。没有为凑费用估算增加新的轮询限流，实际频率由现有轮询配置、I/O 与退避决定。

## 实测与边界

publicnode 在 2026-10-27 的单池实测：自身 head 为 `130115119`；纯未来范围 `[130116118,130116119]` 和跨 head 范围 `[130114119,130116119]` 均 HTTP 200、JSON-RPC **-32602**，没有静默空成功；合法 `[130114119,130115119]` 成功返回 **32 条**。共 **4 个物理 POST、0 重试**。见 `reports/logsfb-publicnode-probe.json`。这只是一次观测，不保证服务未来行为恒定，所以实现始终主动限制上界。

HyperRPC 对应边界行为已通过实网受限探测与本地离线单元测试验证。这两条消息属于同一次实测，共 **3 个物理 POST、0 重试、0 超时、0 发送结果不确定**。开发会话未读取 Keychain、未收到凭据、自身 0 次 HyperRPC 请求；总限 5 中余 2 次已作废，不重复采集。没有复制原始响应，结论来自管理方的首次实测，也不保证未来行为恒定。

## 离线验证

所有测试使用假源、假时钟和临时 SQLite。包含 public DNS→403 持续 24 小时、双源故障、11 池计轮、恢复抖动、落后 head 的假空结果、dataseed head 失败、reorg 重扫、正常产物和离线重建一致性。有限录制 fixture 的 24 小时故障时间模型与健康源逐条比对，不宣称录制数据覆盖了 24 小时连续新交易。

环境、缓存与测试私钥均留在本工作树 `.logsfb/`，不写 `.venv`。标准 pytest 运行本地测试密钥签名，实际 Keychain 用例用命令排除；online/fork 不启用。秘密扫描通过临时合成环境值执行：

```sh
mkdir -p .logsfb/tmp
export TMPDIR="$PWD/.logsfb/tmp"
export UV_CACHE_DIR="$PWD/.logsfb/uv-cache"
export UV_PROJECT_ENVIRONMENT="$PWD/.logsfb/python-env"
export PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export LPBOT_FORK_TESTS=0
export LPBOT_SECRET_HYPERRPC="offline-$(uuidgen)"
export LPBOT_SECRET_HYPERSYNC="offline-$(uuidgen)"
uv sync --frozen
uv run --frozen --no-sync pytest -q --deselect tests/test_exec_send.py::test_keychain_wallet_roundtrip --basetemp=.logsfb/pytest-full
```

完整结果、基线 `a87074c` 的新用例反证和源码绑定见 `reports/logsfb-validation.json`。本任务不部署、不重启 runner、不发任何链上交易。

R1 完整收集 842 项：826 passed、15 skipped、1 deselected、0 failures。R2 补充分类/脱敏、原生异常保留、短路保留首次原因，以及单次 head 故障后正常驻留探测用例，完整收集 849 项：**833 passed、15 skipped、1 deselected、0 failures**；15 跳过为 fork 6 / online 9，实际 Keychain 一项由上述命令排除，本地测试密钥签名正常执行。

R1 新增 11 项在 `a87074c` 上全部失败（10 项 runner 行为反例，1 项基线尚无新 transport API）；R2 新增 7 项在 `76b76db` 上全部失败，两轮均无收集或 setup 错误。R2 明确复现 E30 的 DNS→HTTP 403：`errors.last` 和两条 `rpc_error_burst.last` 分别保留 `dns`、`http_403`，状态/告警不带合成 URL、token 或原文；没有为本轮重复真实探测。
