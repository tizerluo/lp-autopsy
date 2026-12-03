# P2-T1：独立影子发现

基线 `ea179f0`。新增 steady 分类和 wash 形态分，仅用于观察候选。M4a 到 11-02 的验收期间，runner 的选池、σ、纸面与实盘路径保持原样。

## 输出及旧路径隔离

| 文件 | 用途 |
|---|---|
| `universe_onchain.json` | 既有结果；返回结构、候选顺序及 `cands` 字段不变 |
| `snapshots_<chain>.json` | 既有池及原有快照；不加字段，不让新池占用旧 `max_snap` |
| `discovery_<chain>.json` | 新增 `rows`、`top_steady`、`top_wash`、规则与质量原因 |
| `discovery_registry_<chain>.json` | 原 registry 排除的双配置 quote 池，独立保存 |
| `discovery_snapshots_<chain>.json` | 双 quote 池的独立快照与历史 |
| `history.jsonl` | 保留旧键和旧值；每次原有一行中新增顶层 `discovery[chain]` 摘要 |

`top_steady` 默认取有限 eff_apr 最高的 20 个 steady 池；`top_wash` 取有效 wash_score 最高的 20 个池，并列按 key 排定。`rows` 覆盖本轮相关的全部快照池；没有足够指标的池保留原因和 null，不混成已评分候选。

runner 的 `_onchain_candidates` 仍只读旧 universe 的 `chains[chain].cands`，`_snapshot_sigma` 仍只读旧 snapshots。没有给 runner 增加入口、影子引擎或状态文件，也没有改配置、原 universe / entry_gate 或任何策略、风控和发送路径。

R2 在两链旧结果完成后，**先原子写盘 universe_onchain.json，再执行延后的 discovery sidecar**；旧 snapshots 也已按原路径更新。新 sidecar 的 RPC、计算或写盘等待不延迟旧 universe 的可见时间。`history.discovery[chain].sidecar_secs` 单独记录实际耗时，不更改旧 `chains[chain].secs` 的口径。新增状态坏掉或 sidecar 失败只记录新的错误类别，不能把旧扫描成功改成 chain error。

`tests/test_discovery_compatibility.py` 实际加载 git 中 `ea179f0` 的 OU/OS 两个模块，验证健康路径旧结果、universe / cands / snapshots 字节和 history 原有键值一致，以及新文件污染、坏写不影响 runner。R2 再对 join HTTP 400、坏 transactions 结构、分页中途失败逐项做旧版→新版→真实 runner 对照：两链共 5 个候选与非零 σ 保留，旧 cands / snapshots 字节一致，没有使用部分分页计数。故障调用数如实增加，不把新失败尝试伪装成旧计数。发布顺序测试在 sidecar 入口直接读取新一轮 universe 并调用 runner，之后模拟等待或抛错，旧文件仍然可用。

## steady 分类

这些是独立输出的标签，不是入池门或合约认证：

- `major_stable_pair`：两边符号都在明确的稳定币 / 主流币表中。稳定币包括 USDT、USDC、USDG、DAI、FDUSD 等；主流币包括 BTC / WBTC / BTCB、ETH / WETH、BNB / WBNB、SOL、XRP 等。单独 quote 是 USDT 不能把一个 meme 池归为此类。
- `tokenized_stock_hint`：固定股票 / ETF ticker 表，含 TSLA、NVDA、AAPL、SPY、QQQ、FXI 等；同时识别 ticker 加 `B`（例如 TSLAB）、加 `ON`（例如 FXIon，忽略大小写）以及 Robinhood 裸 ticker。每条命名规则都标明 `symbol_hint_identity_unverified`，不能从名字断定发行方、资产支持或合约身份。
- `low_volatility`：有足够历史时，已有 daily σ 估计值不超过 0.03，且近 24 小时价格宽度不超过 0.05。数值是影子分类的启发式参数，可以与命名标签重叠，不是链上规则或实际安全门。

符号表和阈值在 `rotation/discovery.py`，不改旧 `NON_MEME`、稳定币配置或候选过滤。eff_apr、TVL、vol24 沿用旧 `onchain_rows` 的测量：feeGrowthGlobal、当时活跃流动性、当前分摊、区间内快照占比和实际 fee tier；不从交易量广告 APR 推导一个新收益估计。eff_apr 使用年化倍数单位（1.98 对应约 198%）；TVL 仍是两倍 quote 余额估计，vol24 仍是由 LP 费用反推的日成交额，保留原方法的近似限制。

## 24 小时宽度及 σ

价格宽度为 `max(price) / min(price) - 1`，其中 `price ∝ sqrtPriceX96²`，只取当前时点之前的近 24 小时快照。至少 8 个唯一时点、覆盖至少 22 小时、相邻间隔不超过 4 小时、最新点不老于 3 小时；重复时点价格冲突、未来时点、非有限数或不足覆盖时给 null。22 小时容差用于 2 小时扫描的相位差，并在 metrics 暴露实际点数、跨度、最大间隔及最新年龄。

σ 直接复用既有 `sigma_from_snapshots`：可用历史内的小时标准化对数收益估计，沿用其最小点数 / 跨度与 0.25 上限。2 小时快照无法看见中间的尖峰；“宽度小”只指观察到的这些快照，不能当作完整 OHLC 范围。

## wash_score

对全部已快照池计算原始特征，不用它筛掉旧候选。使用原活动度抽样的相同 block windows，在同一批 HyperSync 请求中多取 log `data`、`topic0`、`transaction_hash`，以及 transaction 的 `hash`、`from`。使用 `join_mode: Default`，按 hash 关联发送者；不按数组位置，也不把 Swap 事件里的 router sender 当作成交者。关联缺失、冲突或字段非法时不给分。

只在新特征路径要求 `removed is False`：True、缺失、null 或类型错误都使该池 score 为 null，旧 counts 仍每条 log 计一次，并保留原有 flagged / canonical 审计行为。按 topic 检查完整的 5 / 7 个非索引 ABI word，并严格校验 int256、uint160 sqrtPrice、uint128 liquidity、int24 tick 及 PCS 的两个 uint128 fee；padding / 范围错误、sqrtPrice 为 0 或 tick 越出 v3 范围都无分。即使另有 20 条好样本，也不能删除坏样本后拼高分。

用 registry 的 quote_index 判断方向：quote 流入池为买入另一资产，quote 流出为卖出。比较同一 quote 腿的绝对原始数量，金额累计保持整数，输出十进制字符串。

五个 0–1 因子：

1. 笔数对称度：`2 × min(买笔数, 卖笔数) / 总笔数`。
2. 金额对称度：`2 × min(买 quote 原量, 卖 quote 原量) / 两者之和`。
3. 换手：`min((vol24 / TVL) / 50, 1)`。
4. 价格稳定度：`max(1 - price_width_24h / 0.10, 0)`。
5. 成交来源集中度：前 5 个 transaction.from 的 swap 笔数 / 有效 swap 笔数。

wash_score 是五因子的几何均值；任一因子为 0 则为 0。50 倍日换手、10% 宽度和前 5 名均为公开的形态尺度，不是 Alpha 规则或操纵认定。原始买卖笔数、金额、对称度、from 覆盖率及因子值都输出，便于调整和审查。

至少需要 20 条样本，并要求每条 log、quote_index、transaction.from、TVL / vol24、价格宽度等五因子必需输入完整、有效、有限。少量好样本不能掩盖坏样本；缺失时为 null，不能拿剩余因子拼高分。eff_apr 与 σ 是独立指标：缺失时单独显示 null，分别影响 steady 排名 / 低波动标签，不伪装成 wash 的额外因子。名称识别不提供 Alpha 列表成员身份，评分也不能确认对刷、操纵、可持续手续费或 LP 盈利。

## 双 quote 覆盖与成本

原 registry 只留一个配置 quote 的池；新代码复用**同一批** PoolCreated 日志，另存双 quote 池，不改旧 registry。每链最多额外快照 20 个双 quote 池，优先已有配置的 USD 参考池，再按抽样活跃度和保留历史选择；不占旧最多 600 池的配额。它们共用原 snapshot multicall 方法和实测 APR 方法，写入独立文件，新增最多 120 个池 / quote 子读，加上该 batch 的 2 个区块 / 时间读取，装在最多 1 个额外 Multicall 中。参考池 metadata 复用既有 quote_usd 读取，不另查一次。

升级已有 registry 缓存时不重扫全部创建历史：已有股票、主流币或 USDT/USDC 等单配置 quote 池直接复用旧快照；旧缓存遗漏的双配置 quote 池先补配置参考池，其余从后续创建日志积累。全新 registry 冷启动则能同时捕获该轮全部双 quote 创建事件。历史其他双 quote 池的完整回填未做，以免在验收期突然增加创建历史读取；这是覆盖边界，不是声称全链所有稳定币池已覆盖。

健康假场景每链每轮 2 个窗口时，HyperSync 请求保持 `2 → 2`，没有额外工厂或 metadata 请求；每链仅多 1 次独立 snapshot Multicall。接口和默认 join 依据 [HyperSync Query 官方说明](https://docs.envio.dev/docs/HyperSync/hypersync-query)；字段也核对了 [官方 Python 定义](https://github.com/enviodev/hypersync-client-python/blob/main/hypersync/__init__.py)。

R2 的 optional enrichment 每窗最多 **4 次 POST、20 秒窗口预算、0 重试**，生产 HTTP 的单次 socket timeout 不超过 **5 秒**，分块读取时反复检查 deadline。deadline 后不启动新请求；正在进行的单次 I/O 可能占完剩余的最多 5 秒 timeout，随后的普通请求仍遵守原 4.2 秒节奏。到达页数 / 时间上限、请求被拒或结构坏时，丢弃该整窗所有可选结果，从原 lo..hi 用原 5 个字段完整重拉；本链后续窗口禁用 join，整链 `samples=[]`，wash 不用部分样本排榜。新文件及 history 写 `enrichment_error`，steady 测量不依赖 join。

默认 12 窗最多 48 次 optional 尝试，但成功完整的窗直接复用 counts，不另读一次。第一次故障即关闭本链 enrichment，需要重读的额外尝试最多来自一个窗口（最多 4 次）。普通旧字段采集保留原完整窗口、分页、6 次尝试和 120 秒 HTTP timeout，不使用可选路径的部分 counts。故障假场景每链调用数：HTTP 400 `2→3`、坏 transactions `2→3`、第二页失败 `2→4`；失败尝试包含在真实 `hypersync_calls` 里。预算测试覆盖持续分页、耗尽时间、429/500/timeout 不重试，以及 native 分块读取 deadline。

CPU 合成基准使用 600 池、每池 13 个快照和 20 条 swap（总 12,000），5 次运行，当前严格 ABI 校验版本结果见 `reports/p2-discovery-validation.json`。它只衡量特征计算，不含远端延迟、真实分页或额外 Multicall 用时。

本实现者真实 HyperSync / HyperRPC 请求 **0 / 20**，没有读取 Keychain；本轮 R2 没有实网复测。补充试跑记录的 `98c4407` 临时目录试跑是 BSC 190 秒 / 25 次 HS、RH 140 秒 / 15 次，整轮 332 秒、旧 secs 合计 329 秒，TSLAB 出现在两张榜；这是管理方提供的原版试跑结果，不是本轮 R2 故障验证。R2 的故障回退与新增耗时键由离线真实旧模块 / runner 对照验证。没有改 launchd、runner、follower 或生产状态，未扩展 cf_daily，也未新增 steady 的 TVL 阅读下限（P3 仍待议）。
