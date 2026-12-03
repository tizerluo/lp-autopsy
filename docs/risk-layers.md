# P1-R1 三层熔断

业主 2026-10-24 批准：纸面组合亏损降级提醒，真钱跟随槽有独立的回撤硬闸。配置位于 `config/risk.yaml` 的 `kill` 段；本次交付 `risk_layers_since: null`，部署由 operator 在两道审查通过后填写 UTC 时间。另按后续消息 bffa62ce 将“放行后被历史高点再次 HALT”修复并入本任务，**该 bug 修复不受 since 限制**。R2（消息 24ffba95）进一步明确：组合提醒只约束人工审批，主槽和真钱正常自动运作；下文已按此语义修订。

## 生效范围与动作

- `risk_layers_since`：含边界，从首个达到该时间的风控检查起启用三层规则。null、缺键、未来时间之前沿用原风险规则；但所有路径都会正确执行 journal 中已有的业主放行。不绕过未经业主放行的 HALT 或 hold。沿用原风控检查频率，不增加行情或 RPC 请求。
- `live_slot`：实际由真钱跟随的**逻辑槽**，当前为 `main`。改名只移动纸面的硬闸，不会改真钱 follower 的目标；部署方必须核对 follower 的目标，不能据此开通新真钱槽。
- `live_slot_drawdown_exit`：回撤比例，0.12 表示 12%，必须大于 0、小于 1。按 `risk_scale`（有 k1000 时选 k1000）、`primary` 的 `_slot_equity` 记峰值，包含 `_slot_off`。首次有权益且已生效的检查建立峰值；影子备选池及其他规模不贡献峰值。达到阈值后，仅退出该逻辑槽当前活动池的各规模/策略臂，hold 逻辑槽，阻止自动换池、重新开仓和重铺，不增加冷却。备选池的既有影子仓不被该事件撤出。
- `portfolio_drawdown_halt`：保留原比例键。since 前按旧规则 HALT_ALL；since 后触发 NONE 级的持久 `ALERT:` 提醒。提醒期间主槽正常开仓、空仓后重新开仓、换池、重铺，真钱照常跟随。`no_live_increase/no_new_live_slot` 仅是给人和 Agent 的建议性审批约束：提醒期间禁止批准人工追加资本或新开真钱槽；系统没有自动加仓入口，标记不参与执行门控。主槽硬闸、hold 及其他既有风险仍然拦截执行。

卫星总账线、每池触发器、周亏 8% 卫星止损继续使用原代码。HALT_ALL 事件处理路径保留。纸面主槽退出后，现有真钱 follower 读取 paper exit 撤出，无需改 follower。

## 业主确认和放行

```sh
python -m lpbot.ops.cli --state-dir /path/to/paper_state owner resume-slot main --note '业主已核对主槽风险，重新放行'
python -m lpbot.ops.cli --state-dir /path/to/paper_state owner reset-halt --note '业主已核对组合回撤，确认提醒'
```

`resume-slot main` 释放主槽硬闸，按**应用操作时**的槽权益重设该槽峰值。仍保留物理池自己的冷却和风险条件。组合提醒即使仍在，主槽也可正常重新开仓，真钱照常跟随；不必先确认组合提醒。

`reset-halt` 复用于组合提醒确认：操作的授权、排队、journal 先持久化、重放和回执均沿用已审查入口，不另造第二种确认协议。确认后清除组合提醒，按应用时的组合权益重设组合峰值；只允许确认时间之后的权益点更新峰值，历史高点不会在下次检查被重新读回。这个峰值修复对旧路径同样生效。无 HALT、无提醒时仍是无操作，不重设健康组合峰值；该命令不释放逻辑槽或物理池 hold。提醒恢复到阈值上方也不会自行消失。若确实已有 HALT，reset-halt 同时释放 HALT，与旧命令含义一致。

第一次放行前，峰值仍按完整历史求最大值，与 f1cbb69 一致。放行后从当前权益重新记峰值；如果 since 尚未生效，后来出现新一轮达到 12% 的回撤仍按旧规则 HALT_ALL。放行立即使旧组合 HALT 失效，不会再被 `_active` 中等待下一次检查才清除的旧事件挡住。新 HALT episode 即使沿用同名 `_active` 键，也会追加新的 KillEvent，runner 再写新的 `kill_event`，不会因中间没有清除检查而静默。journal 中已有的 0b25c54e 放行会在重启重放时正确生效，无需追加第二次业主放行；这不代表立刻开仓，主槽仍按原每日 00:00 UTC 检查。

主槽硬闸和组合提醒独立：主槽 hold 需要业主放行；组合提醒的确认只清除提醒并重设组合峰值，不是主槽恢复自动执行的前置条件。CLI 只写请求文件，不签名、不发送交易。峰值、hold、提醒均通过行情与 journal 按原顺序重建，`status.json` 不是决定是否放行的权威账本。

## 事件与看板接口

| trigger | 建议中文名 | level | 命令 |
| --- | --- | --- | --- |
| `live_slot_drawdown_exit` | 真钱跟随槽回撤止损 | exit_slot | `owner resume-slot main` |
| `portfolio_drawdown_alert` | 组合回撤提醒（待确认） | none | `owner reset-halt` |

两类事件均经 runner 的原 `kill_event` 通道进入 `alerts.log`。组合确认时产生同名 `CLEARED:` 事件。主槽事件的 `slot` 是逻辑槽名；看板不应把它当物理池地址或备选池风险。组合提醒的 NONE 不能表示“无需关注”：应按 `ALERT:` 与持久标记展示待确认。

仅 since 生效后，`status.json.owner_controls` 增加：

- `portfolio_drawdown_alert`：null 或 `{ts, drawdown, peak_usd, equity_usd, threshold, no_live_increase, no_new_live_slot, acknowledge}`。金额单位 USD，drawdown/threshold 为小数比例；时间和金额是首次触发时的证据，标记保持到确认。两个 no_* 标记为建议性人工审批约束，表示禁止批准人工加仓、新开真钱槽；不表示禁止自动开仓、重入、换池或重铺，不由 follower 读取执行。`acknowledge` 是带 state-dir、note 占位符的完整命令；确认不是自动跟随的前置条件。
- `live_slot_risk`：`{slot, scale, arm, peak_usd, equity_usd, drawdown, threshold, release}`。峰值和权益是最近一次风控检查的值，尚无权益时为 null。`release` 是完整 `resume-slot` 命令。
- `held_slots.main`：沿用现有 hold 结构及 release 命令；主槽的 `kill_level` 同时显示 `exit_slot`，不会被当前物理池 NONE 覆盖。

看板位于本任务可写目录外；上述中文名和字段已通过原任务线程交维护方安排 UI 更新，本分支只改 lpbot。

## 验证与回放

`tests/test_p1_risk_layers.py` 当前共 27 项：11.99% / 12% / 12.01% 边界，实际价格下跌、备选池不可逃逸、换池偏移，卫星亏损仅提醒、旧周亏规则，提醒恢复后保持、确认后的历史峰值不复活、重复确认无操作，以及真实 StoreSource + owner journal 的重启重建。追加覆盖 null / future / active 三种配置下的放行重设峰值；旧规则重新回撤触发 HALT、无中间清除检查时仍发新事件、真实 alerts.log 写入三轮 HALT 且重复 drain 不重复追加。R2 对开仓、重入、重铺、空仓后换池分别做有提醒/无提醒对照，断言账本、decisions 与完整 live_target 相同，标记仍存在；主槽硬闸 hold 的实际价格下跌反例仍会退出并阻止换池/重入。四组 R2 对照在修复前为 3 failed / 1 passed（开仓、重入、换池被误拦），修复后全部通过。

R2 全量命令 `PYTHONPATH=tmp/p1r PYTEST_PLUGINS=safety_plugin uv run pytest -q`：785 passed / 34 skipped（39.16s），风险层专项 27 passed。临时 safety_plugin 在 collection 前禁用交易签名和 Keychain 路径，另有原有在线/环境跳过；不宣称无限制全套通过。输出 `tmp/p1r/r2-pytest-full.txt`。R1 原结果 781 passed / 34 skipped 保留在 `tmp/p1r/pytest-full.txt`；R1 首轮历史 cfg_hash golden 失败原因与处理不变：null 新键改变测试配置哈希，`tests/conftest.py` 在收集前移除新增 opt-in 键，新增测试自行显式启用。

真实状态回放使用 `scripts/risk_layers_replay.py`，调用现成 `PaperRunner.build_engine()`；输入是 SQLite read-only backup 和 journal/snapshots/owner checkpoint 的独立副本，均在 `tmp/p1r/`。脚本拒绝打开 worktree tmp 外的状态目录，禁用 socket 连接；未调用 poll、refresh、CLI owner 或真钱代码。`f1cbb69` 基线由 git archive 独立导出 src/config/fixtures。各组固定相同 engine_now 和 wall，逐类输出 hash；仅重建启动产生的 config-hash 提示不参与比较，kill/switch 提醒由相同游标重新生成。release 命令的 state-dir 规范为同一副本路径。

原版证据保留在 `tmp/p1r/{baseline-result,null/result,future/result,counterfactual/result}`。后续追加放行修复后，以 `tmp/p1r/{pre-old,pre-new,null/result-v3,future/result-v3,counterfactual/result-v3}` 为准：pre-old / pre-new 停在同一 journal owner 行应用之前；旧版全程输出与新版放行后的差异另逐类列出。v2 三组全程重放在补齐放行立即解除旧 active level 时停止，未用于最终结论。美元对比及最终核对见 [risk-layers-replay.md](risk-layers-replay.md)。

R2 按要求复用同一固定状态、journal 和 config，重新完整回放 null / future / since=10-15，产物写入 `tmp/p1r/r2/{null,future,counterfactual}/`，与 R1 的 result-v3 逐类比较。follower 与 live_target 格式均未改；完整对比追加在上述结果记录的 R2 节。
