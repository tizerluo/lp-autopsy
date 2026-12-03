# 扫描器 APR 与 discovery 字段

`measured_apr` 保留为旧算法，`sampled_swap_fees_v1` 保留为抽样组件。最终方法是 `capped_legacy_sampled_k5_v1`：`min(legacy, 5 × sampled)`，两个组件必须都有分数。它复用现有的 12 个区块窗口及完整 Swap ABI 字段，不增加请求。生效键是 `targets.yaml` 的 `universe.entry.eff_apr_method_since`：`null` 或每池快照时点早于该值时，runner 读取的 `cands` 保留旧算法；discovery 文件直接使用最终方法，并写明 `eff_apr_method`。

抽样组件逐笔取正输入额 × canonical fee，按窗口端点相同的 `feeProtocol` 扣除协议分成；用该事件报告的交易后流动性，以 `lp_fee × L_probe // (L_after + L_probe)` 分配。只有事件价格在探针的 `[lower, upper)` 内才计入有效收益。探针在窗口起点定价并向外对齐 tickSpacing；手续费在窗口终点按每 raw token 的 USD 单价估值。结果除以已采样区块在测量区间中的覆盖比例，再按实际秒数年化。

最终方法分别对 `eff_apr`、`eff_apr_raw` 和 `lp_fees_usd_day` 取旧值与抽样组件 5 倍的较小值。`in_range` 是最终有效 APR / 最终 raw APR，表示截顶后的收入比，不是时间占比。最终 `vol24` 沿旧口径从截顶后的池 LP 费按费率和平均 LP 分成换算，避免只改变 APR 却留下原来爆炸的手续费及成交量。抽样组件自身的成交量仍直接取输入额。

同一批 1009 个窗口比较了 k=2/3/5，以及缺样本时保留旧分数/不给分数两种处理。选择 k=5 且缺样本不给分数：其总体 APR/对照中位为 0.91074999，优于 k=3 的 0.87253674；两者观测最大值同为 5.73712218。k=2 的最大值略低至 5.30932435，但中位降至 0.79176081。缺样本保留旧分数的三个方案都留下 2477.58154826 倍极值。各类别、两个手续费指标的完整数据见 `reports/scanner-apr-audit-2026-11-04.md` 的“方法选择”。k 是经验校准倍数，观测最大值不是对真实误差的硬上限。

这是区块抽样估计。Swap 的交易后 L 不是跨 tick 每一步的 L；输入额 × fee 没有还原每步取整；两个端点相同的协议配置也不证明中间未改变。PancakeSwap 日志的协议费字段在本项目中为累计信息，不按笔扣减。离线报告的逐笔对照按同一组明确假设使用完整日志；不能将它标成完整 tick 重放。旧算法包含非 Swap 的 feeGrowth 来源，新算法只统计 Swap。

覆盖区块取窗口与 `(prev.block, now.block]` 的交集，并对重叠窗口做并集。缺少窗口、没有可用 Swap、重复事件、不能定位到池的异常样本、缺失价格/区块/协议配置、协议配置变化、无效 ABI 或非有限数值都不给分数；不把未知当作零收益，不回退到旧的高分。缺字段的池保留名称和身份行，`apr_reason` 及 discovery 的 `reasons` 给出原因，APR 为 null；不删除整个池。

discovery 的 steady 名单要求：可用的日波动率 ≤ 3%、24h 价宽 ≤ 5%、有效 Swap 样本至少 20 笔、APR 不缺失。测量区间的 APR 样本也须至少 20 笔。20 是与已有 wash 样本门槛一致的展示规则，不是链上限制，也没有加入卫星准入的额外样本硬闸门。样本不足的池保留在 `rows` 与 `insufficient_samples`；高波动股票名称只保留 `tokenized_stock_hint` 标签。

`identity_verified`、`identity_source` 和 `rules.identity_allowlist_source` 当前为 `null`。本次离线输入没有可绑定发行方官方合约清单的证据，因此没有新增地址白名单。符号提示沿用 `docs/discovery-phase2.md` 的命名启发式，不能证明发行方、担保或合约身份。
