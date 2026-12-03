# P1-R1 真实状态重放结果

数据截止 **2026-10-24 10:35:13 UTC**；起点 10-15 07:16:58 UTC。生产 SQLite 以 mode=ro 连接后 backup 到 worktree tmp，journal 固定在保存的 engine_now 以内：21,436 行，行情 2,040,192 条。生产目录只读，重放没有签名、发送或 RPC。

## 已有业主放行与部署效果

**修复独立于 since 生效。** 对 `0b25c54e8e464d449736784a1a87c548`（engine t=1792836190，即 10-24 10:03:10Z）之前，独立 f1cbb69 与新版各重建 2,035,160 条行情事件，fingerprint、kill、decisions、ledger、active、alerts、status.json、status.md、live_target、lifetime、检查轨迹 11 类产物全部逐字节相同。证据 `tmp/p1r/preowner-comparison.json`、`pre-old/`、`pre-new/`；fingerprint SHA-256 均为 `0b4185255d11645af7776c26704c8e0194ab162a34b788ebacc9b05dd0b8de3a`。

对完整 journal，新版 null 与未来 since（2099-01-01）结果彼此逐字节一致；已有放行后的两次风险检查均 halted=false。旧版最终 halted=true，新版 false。按部署时间填写 since 并重启后，既有 journal 放行会正确生效，**不需业主再执行一次 reset-halt**。这项结论对应此次固定数据截止；后续新的真实风险仍按规则处理。主槽/真钱目前仍空仓，历史已发生的撤出不被撤销；live_target 仍 flat=true，但 halted=false，继续等原定每日 00:00 UTC 检查。卫星槽的 hold 保留。

确认后的组合峰值为 $2242.90414675，不再回到旧高点 $2616.52591049；fingerprint 明确记录 reset_at=1792836190。纯函数和真实 alerts.log 用例另证明：放行后新的 ≥12% 回撤照常产生 HALT，即使没有中间的 CLEARED 检查，也产生新 kill_event；连续三轮均有独立告警，重复 drain 不重复写。

## 0b25c54e 之后的逐类差异（null / future）

| 产物 | 与旧版差异及原因 |
| --- | --- |
| kill | 85 → 86；仅追加 10:16:58Z 的 `portfolio_drawdown_halt` / NONE / `CLEARED:`，清除旧停机。原 13.63% HALT 事件保留。 |
| alerts | 原事件保持，增加上述清除事件对应的 kill_event；原 journal 没有新增 owner 请求。 |
| decisions | 1657 → 1769；仅新增 10:06:58Z 的 112 条卫星 blocked 决定：72 条物理级别 exit_slot、40 条 no_remint。原因均是逻辑槽仍被业主 hold。旧全局 HALT 曾掩盖各池级别，放行后发生一次决定状态转移；没有执行动作，也没有删除旧决定。 |
| status.json / status.md | engine.halted、owner_controls.halted 变 false，release_halt 为空；主槽/股票槽解除全局停机显示，卫星 held_slots 保留；kill 计数及 recent_alerts 对应多出的清除事件。 |
| live_target | halted true → false，flat 仍 true；原 exit 目标、活动池、仓位范围没有改写。 |
| fingerprint / 检查轨迹 | owner.halted=false、组合峰值重设并记录确认切点；管理决定状态随解除 HALT 变化，检查轨迹在放行后保持 false。 |
| ledger / books / active / lifetime | 全部逐字节或结构相同：807 账本行，活动历史不变，books 全量相同；没有补造交易、恢复历史仓位或改变收益。 |

逐条新增记录、每类比较布尔值及新状态见 `tmp/p1r/owner-comparison.json`；最终完整产物在 `tmp/p1r/{null,future}/result-v3/`。启动配置 hash 提示不属于交易重放比较；release 命令路径已统一为同一个副本路径。

## since=2026-10-15 的反事实

10-24 **06:19:20Z 告警 wall 对应 engine 06:16:58Z**（已与生产 alerts.log 原行绑定）。该拍旧规则 HALT_ALL，新规则只发 `portfolio_drawdown_alert`：峰值 $2616.53 → 权益 $2259.82，回撤 $356.70 / 13.6327%；主槽、股票槽保持 open，卫星槽已经由自身线退出且 held。主槽当拍权益 $996.50，较槽峰值 $1013.57 回撤 $17.07 / 1.6842%，不会触发 12% 硬闸。真钱 follower 的目标仍保持持仓，因此不会因这次组合亏损撤出。

新增事件仅两条：06:16:58Z 组合提醒；10:03:10Z 重放既有 owner reset-halt 确认该提醒。全程 `live_slot_drawdown_exit` **0 次**；主槽最大峰值回撤发生于 10-22 08:31:58Z，为 $1013.56618 → $972.04997，即 **$41.51621 / 4.09605%**（风险检查网格上的最大值）。活动池轮换历史与旧版相同。

截至 10:35:13Z，以下为标准规模 primary 的纸面金额；与基线的差额不是实际真钱收益：

| 槽 | 本金 | 旧版权益 / 至今盈亏 | 反事实权益 / 至今盈亏 | 权益差额 |
| --- | ---: | ---: | ---: | ---: |
| 主槽 | $1000.00 | $985.16 / $-14.84 (-1.4841%) | $995.77 / $-4.23 (-0.4233%) | $+10.61 |
| 卫星槽 | $999.00 | $764.70 / $-234.30 (-23.4537%) | $764.70 / $-234.30 (-23.4537%) | $+0.00 |
| 股票槽 | $501.00 | $495.03 / $-5.97 (-1.1924%) | $496.34 / $-4.66 (-0.9297%) | $+1.32 |

组合本金 $2500：旧版 $2244.88（$-255.12 / -10.2047%）→ 反事实 $2256.81（$-243.19 / -9.7277%），相差 +$11.92。卫星金额/状态完全不变；股票槽因避免全局撤出保留仓位，其原每池风险规则不变。

$90 纸面 dust 主槽：$87.88（-2.3569%）→ $88.92（-1.1956%），差额 +$1.05。这只是纸面 dust 回放，未重做真实成交、gas、滑点和实际钱包账，不能当成真钱反事实利润。

完整反事实证据 `tmp/p1r/counterfactual/result-v3/`，摘要与美元比较 `tmp/p1r/comparison-v2.json`（名称沿用中间脚本；输入路径均已切到最终 result-v3）。

## R1 验证和交接

最终产品代码全量：`PYTHONPATH=tmp/p1r PYTEST_PLUGINS=safety_plugin uv run pytest -q` → **781 passed / 34 skipped**（38.98s）。23 项新增风险层测试；签名 / Keychain 禁用，另有原有在线/环境跳过。风险层、旧风控及 owner 链回归也通过。未部署，未写 lpbot master / m4 / PROGRESS，未修改 exec/ 或 live/。

`risk_layers_since` 交付仍为 null。审查后由操作员填写部署 UTC 时间并重启。看板中文名、确认/放行字段见 [risk-layers.md](risk-layers.md)，已在任务线程交维护方安排 UI 更新。

## R2：组合提醒只约束人工审批

按管理方消息 `24ffba95-f8c5-469d-830e-58b771d42fb8` 修订：删除 `_live_entry_blocked` 及开仓、换池中的使用。提醒期间，主槽首次开仓、空仓后重入、换池、重铺照旧，真钱照常跟随。`no_live_increase/no_new_live_slot` 只表示禁止批准人工加仓、新开真钱槽，不参与自动执行。主槽硬闸及 hold 继续拦截；follower 与 live_target 格式未修改。配置注释、status.md 和告警说明同步明确此语义。

新增四组有提醒/无提醒对照：pending 开仓、idle 重入、重铺、idle 换池。旧版 00c82aa 上开仓/重入/换池失败（3 failed / 1 passed）；R2 修复后四组的账本、decisions 与完整 live_target 全部相同，提醒标记保持。原实际价格下跌触发硬闸、hold 后禁止换池和重入的测试仍通过。风险层专项 27 passed；全量 `PYTHONPATH=tmp/p1r PYTEST_PLUGINS=safety_plugin uv run pytest -q` 为 **785 passed / 34 skipped，39.16s**。签名/Keychain 禁用，另含原有在线/环境跳过，输出 `tmp/p1r/r2-pytest-full.txt`。

按要求完整重跑三组回放，复用 R1 的固定状态副本、同一 journal/config 和相同截止 10:35:13Z，均处理 2,040,192 条行情；没有重新采集生产数据。输出 `tmp/p1r/r2/{null,future,counterfactual}/`；逐类比较 `tmp/p1r/r2/comparison.json`：

| 场景 | 与 00c82aa / result-v3 比较 | 结果 |
| --- | --- | --- |
| null / future since，放行修复重放 | fingerprint、kill、decisions、ledger、active、alerts、status.json、live_target、lifetime、检查轨迹十类及 status.md | 全部逐字节相同：kill 86、decisions 1769、ledger 807。0b25c54e 后两次风险检查均 halted=false，卫星 hold 保留，live_target flat=true / halted=false；仍无需再次 reset-halt。 |
| since=2026-10-15，反事实 | decisions、ledger、active、status.json、live_target、lifetime、检查轨迹及 status.md | 全部逐字节相同：kill 86、decisions 1561、ledger 783。06:19Z 对应检查只提醒，不撤主槽/股票槽，真钱目标保持持仓。 |
| since=2026-10-15，反事实告警 | kill、alerts、fingerprint | 仅首次组合提醒的 detail 从“no new live exposure”改为“禁止批准人工追加资本或新开真钱槽，既有槽正常跟随”。把旧文案替换为新文案后，三类产物也完全一致。触发时间、数值、级别、确认及峰值不变。 |

经济结果无变化：主槽权益 $995.77，至今 −$4.23 / −0.4233%；卫星 $764.70，−$234.30 / −23.4537%；股票 $496.34，−$4.66 / −0.9297%；组合 $2256.81，−$243.19 / −9.7277%。相对原 f1cbb69 的组合差额仍为 +$11.92，属于纸面反事实。主槽历史最大回撤仍为 $41.51621 / 4.09605%，硬闸 0 次。

历史结果不变的原因是这段数据在组合提醒首次触发到已有业主确认之间，主槽各风险检查均为 open，没有触发 R1 错误拦截的空仓重入路径；R2 四组对照补上了这些必要场景。生产部署和两道审查仍由维护方安排；原有未跟踪 `REVIEW-P1R1.md` 保留。
