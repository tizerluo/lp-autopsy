# 阶段一管仓：会计与预估口径

## 回本估计

手续费率使用本账 trailing window 内按赚取时美元计价的手续费，除以真实在区间内的小时数。没有有效的区间内时长时，费率不可得，不把缺数据记成零收益或免费回本。

累计手续费在实际池事件赚取时记录阶跃，保留窗口左边界前最后一个值；窗口 `(t − W, t]` 内的手续费不按五分钟网格或占用时长摊分。入区间 / 出区间转变以重放事件时间记录，当前段延续至检查时刻；历史不足一个窗口时使用已观察的部分。状态只保留窗口内的转变与手续费阶跃，以及左边界的一个前值。

候选重铺的成本由 `Ledger.remint_cost_usd` 只读预估：取现有两币持仓，按实际仓位上限留出闲置金额，复用 `_plan_rebalance` 的精确本地报价与滑点检查，再加账本相同的 gas。报价失败、部分成交、流动性舍入为零时不可得；不会先执行重铺来测成本。

令新区间的半对数宽度 `h = (tick_upper - tick_lower) × ln(1.0001) / 2`，日波动率为已有 hourly log-price sigma，美元规模为 `V`。采用对称区间中心附近的小变动近似：

```text
区间中心价值 V = 2 L √P × (1 − exp(−h/2))
美元 gamma = −L / (2 P^(3/2))
预期偏离损失 / 日 = −0.5 × gamma × P² × sigma_day²
预期偏离损失 / 小时 = V × sigma_day² / [192 × (1 − exp(−h/2))]
预期净收益 / 小时 = 实得手续费率 − 预期偏离损失率
回本小时数 = 预估重铺成本 / 预期净收益率
```

`192 = 8 × 24`；宽区间极限的日相对损失趋近 `sigma_day² / 8`。这只是区间中心的局部 gamma 近似，不预测方向，也不额外估计报价币自身的美元波动。净收益非正、sigma 缺失或成本不可报价时，回本时间为不可得。

设置 `payback_max_h` 时，必须净收益率大于零且回本时间不超过 H；设置为 `null` 时整个回本测试跳过，包括正收益要求。等待与回本仅管已有仓位的重铺，初次开仓与退出后再入场仍受原入场条件约束。各 book 独立统计、独立过门，所有 arm / scale 使用同一套管理规则；可逐槽覆盖配置。

## 美元止损线

本金保护线为实际入池基准 `B × (1 − X)`。最高值回撤线为 `peak × (1 − Z)`，只有 `peak ≥ B × (1 + A)` 后参与比较；最终取两条线的较高者。激活判断只容纳浮点舍入误差，不引入额外策略带宽。

同一 episode 内 `V = 当前持仓美元 + 本 episode 手续费美元 − 本 episode gas`。swap fee、滑点与额外退出损耗已嵌入币量，不能再减一次。启用后的首次开仓从报价币钱包做精确换币，B 是扣成本前的实际钱包支出，入场成本计入损失。启用前沿用旧开仓记账与事件，不能回写成本。同池重铺保留 B / peak；退出后再入场新建 episode，不带入旧 episode 的手续费 / gas。峰值在本池事件、同链 USD reference pool 事件及管理检查时更新。

动态 cap 小于入场钱包时，按原币量隔离该次未投入的余款 `episode.wallet0/1`，按实时价格同时从 B / V 的口径中排除；槽总账仍含所有余款与现金。再入场 B 为扣入场成本前的钱包美元减去未动用余款，若先从 USDT 反向换币，换汇损耗也在这笔钱包支出中，gas 计入新 episode 损失。隔离余款在同一 episode 的后续重铺中不自动追加投入；原已投入的本金在重铺时因 cap 调整回到钱包，仍属于同一 episode（B 不重置），避免把撤回仓位当成亏损。退出再入场时重新划分实际投入与未动用余款。

只有 pool 的 primary / risk_scale 触发美元止损，连续两个不同时刻检查低于线才撤出该 pool 的全部 arm / scale，并启动既有 72h 冷却。影子臂不能触发主策略退出。既有每周止损仍可禁止重铺，新美元止损仍可撤出。

## 调度与槽总账

`management.since = null` 不创建新调度；未来 since 之前只积累管理历史，原有事件顺序、账本、decisions 与 fingerprint 不变。启用后每槽默认每 300 秒检查，并保留每日检查；同槽同秒只执行一次。物理 kill 条件先求值，再执行当拍管理检查，随后才能做 kill_exit / weekly / rotate 换池；每日检查不在五分钟网格上时也在当拍换池前走管理门控。

### 按槽接管（P1MAIN，2026-11-04）

`management.slots.<slot>.since` 可指定独立UTC时刻。缺省或null严格继承全局since；具体时刻不得早于全局since。全局null仍关闭整个管理器。卫星不填写新键，保留原有调度、被动历史和基线；显式填写槽时刻的槽，在边界前完全走旧路径，不积累管理trail、episode、诊断、现金结算或管理调度动作，未生效槽的调度与line不进入fingerprint。

显式槽时刻提供确定性的接管边界：处理完同秒市场事件后，以当时各book的 `Ledger.valuation(...).equity` 为新episode的B和peak，记录当前累计fee/gas作为差分起点，以 `takeover_offsets = 当时权益 − 当时holdings` 保持接管瞬间V恰好等于B。后续V只随接管后的价格、费和gas变化；同episode重铺保留B/peak/offset，退出后重入仍走既有新episode逻辑并移除旧offset。trail在接管时清空，当前是否出区间从该刻重新计时；回本窗口只使用接管后的实得手续费和区间时长，不借用旧历史补足窗口。原持仓、币量、成本、账本历史和KillSwitch现有peak/hold/cooldown都不重置。

槽总账线的本金在接管时取 `_slot_equity`（含active book权益和历史换池 `_slot_off`），不追溯10-15的初次本金。普通继承全局时刻的既有槽仍按原首次实际注资基线。每槽在其显式时刻（即使不在五分钟网格上）先初始化，再做首次检查；之后每300秒检查。pending book在首次真正开仓时按既有wallet规则建episode；idle book不虚构LP episode，之后再入场创建新episode。

业主批准main用 `oor_wait_s:7200 / payback_max_h:24 / payback_window_h:24 / in_range_lazy_frac:null`，依据产品线 `reports/p1-main-oos-2026-11-04.md`。提交配置保持main `enabled:false / since:null`，由管理方部署时同时改为true并填部署UTC。null继承全局，因此不能只改enabled，否则会回溯10-23。usd_stop的10%本金/20%峰值线及main退出报价币继承不变。

启动防呆按管理方消息e7300690要求采取提醒而不阻断：runner保存各槽enabled状态；发现false→true且槽since为null或早于启动墙钟1小时，追加 `config_changed` 告警，并在status JSON/Markdown保留management_activation_warnings，直到配置修正或关闭。阈值恰好1小时不告警。旧状态没有enabled快照时，只对显式enabled:true的覆盖作“前态未知”提醒；线上卫星原为隐式全局启用，因此不会被误判。全局null或没有任何slot覆盖且没有该快照时不新增runner_state字段，保留旧启动文件逐字节回归。提醒不能代替填对时刻；不阻断是为避免升级时拖停现有runner与卫星。

槽权益使用 active primary / risk_scale 的连续美元权益，含 `_slot_off`；原始本金定义为「首次实际注入纸面槽的钱」，不是配置的名义额度或后续某次 LP 的规模，不随换池、重铺或再入场重置。损失达到 `Y` 即立即退出槽内全部在仓 book，沿用 kill switch 的 owner hold 并产生 kill 告警。hold 阻止 open / remint / reenter 与 rotate / weekly / kill_exit / owner 换池。只有业主 `resume_slot(<逻辑槽名>)` 释放，释放后本金不变、线解除布防，直到槽权益严格高于线才重新布防。两次状态变化写入账本、decisions 与诊断。

## 纸面 USDT 现金

`exit_asset.main = usdt` 只影响启用后的纸面会计。风险退出仍先走既有 `Ledger.exit`；报价币余额再经本链 `usd_ref_pool` 精确本地报价换成 USDT，另记第三资产现金与 swap / gas。USDT 按既有稳定币的 $1 口径估值，币量保留 token decimals；已经是 USDT 时直接搬账，不增加换汇成本。换汇失败仍完成风险退出，未售资产留在原币，并写入 `unsold`；不会用 10bp 估值冒充成交。

再入场先只读预检反向精确换汇、原入场上限和实际入池换币；任一失败保留 USDT 现金与闲置状态。预检通过才反向换回报价币并入场，反向换汇和入池的 swap / gas 均计入新 episode 的入场成本。未换出的原资产仍纳入估值。既有换池成本估值的 10bp 回退策略不改。

含现金的 book 也可能还有原币：换池估成本时分别取真实 `cash.amount`、原报价币余额、风险币余额；风险币精确报价为原池报价币后，才计入可换汇 / 入场的金额。仍不可售（异常、部分成交或覆盖拒绝）的风险残余按其全部美元价值计成本，不贡献虚构的换汇或入场资金。各报价币余额分别沿原连接池估值与 10bp 回退，纯现金的原估价口径、无现金的既有换池路径保持不变。

## R2 首次开仓预估

管理模式的 C100 首次入场使用 `plan_open_wallet`：先按份额等门控算额度，再把报价币钱包经 `int`、精确 swap 与 mint 舍入形成一份只读计划。C100 用这份计划的实际 mint 币量检查退出深度，开仓直接执行同一份计划，不再次报价或按另一套比例生成币量。旧 `open_initial` 的两币 `round` 预估仍只用于旧路径，关闭 / 生效前重放不改。

审查复现（两币 0 decimals、L=20000、$200、[-100,100]）：旧预估 98.559bp，但实际 mint(97,97) 的退出深度为 100.643bp；R2 会在 100bp 线上拒绝，不修改钱包或池状态。含 0/6/18 异精度、报价币位于两侧的参数化测试验证「预估通过 ⇒ 实际 mint 退出深度不超线」，并在执行阶段禁止第二次 swap 报价以验证计划复用。

这两项修复会改变开关打开后的行为：部分此前误放行的首次开仓会被拒；混合现金 / 原币 book 的换池成本与相应选择可能改变。真实历史影响须重新重放；默认 `since=null` 保持关闭，没有部署操作。

## 诊断与验证

`engine.management_stats` 沿用 `_QuoteDiagnostics`：最多 1000 条近期样本，`total / dropped / counts` 保留终身累计量；检查按 book 计数，`acted_remints / refused_wait / refused_payback / usd_stop / slot_line` 等各自计数。诊断不进入 fingerprint；启用后的 episode、窗口、调度和 hold 布防状态以及第三资产现金进入 fingerprint。

P2-3 日志按每个 book 的非动作状态去重：首次 hold 或持仓区间 / hold 原因类别变化时才写一条 decisions，区间内 tick 偏移和 sigma 数值变化不重复写。连续相同原因的 wait / payback / cap / 其他入场拒绝只记首次 decision，不记 ledger；kill / 整槽 hold 的重复 blocked 也同样去重。每本账只保留一个当前状态，原因变化、经过 hold 或发生实际动作后，新的拒绝会重新记一条。

所有检查继续累计 `checks`，所有 hold / refusal 次数（包含被抑制的次数）继续累计到 `holds / refused_*`；有界样本的 `decision_logged` 标明是否实际写了 decision。真正的 open / remint / reenter / exit、现金结算、止损与槽状态变化完整保留，退出后 unsold / 结算失败的会计凭据也保留。失败入场的账本方法仍保留原拒绝计数，但其刚产生的拒绝行不进入长期 ledger。关闭及生效前路径不去重，沿用旧行为。此项只影响日志与统计，不改交易门控和金额。

测试见 `tests/test_p1_management.py`。独立从 `git archive bc994ae src config` 导出的原引擎，在既有双池 rotation 场景重放 287 个事件后，fingerprint 的 repr SHA-256 为 `48419baa721b17df6b54db63cd745549be1acc048029482ac0ed18ba1105564e`；缺 management、null、future since 三种均一致。

67ba40f 验证：专项 48 passed；全量 `uv run pytest -q` 为 607 passed / 0 failed / 16 skipped（32.18s）。复用批准的 C100 虚拟环境，`UV_NO_SYNC=1`、离线运行、禁 fork，PATH 排除 macOS security，未创建或修改 `.venv`；对应旧基线为 559 passed / 16 skipped。

67ba40f 变异测试：把方案 C 的 `max` 改为 `min`，纯公式与引擎峰值止损两项均失败（2 failed）；移除回本拒绝条件，零收益与超过 H 的两项失败，允许入场两项仍通过（2 failed / 2 passed）。每次变异后恢复源码，当时源文件 SHA-256 为 `7a8f6925ae1adfd63502779012db29cf984af5e1ce7e3e18c6f66ed9aa0b6b64`，全量验证在恢复后执行。原始输出在本地忽略目录 `tmp/p1m/mutation-*.txt` 与 `tmp/p1m/final-pytest.txt`。

R2 验证：`tests/test_p1_management_r2.py` 新增 49 项，49 passed / 0 failed；首次修改前两个审查复现均失败（98.559bp 误放行、$499.25 未售风险腿只记 $2.294 换池成本）。修复后两项通过，另覆盖异精度 / 两种报价币方向 / 份额上限、计划只读与执行不再报价、风险腿异常 / 部分成交、分余额换汇、连接池 10bp 回退、纯现金原估价和目标入场失败的全额成本。最终同一离线环境执行 `uv run pytest -q`：656 passed / 0 failed / 16 skipped，30.37s；原始输出 `tmp/p1m/r2-final-pytest.txt`。缺键 / null / future since 的原 master fingerprint 回归仍通过。

P2-3 验证：`tests/test_p1_management_decisions.py` 新增 17 项，与 P1 / R2 相关测试合计 114 passed / 0 failed；全量同一离线环境 `uv run pytest -q` 为 673 passed / 0 failed / 16 skipped，34.01s，原始输出 `tmp/p1m/p2-3-final-pytest.txt`。静态 4 本账从 10 轮到 2000 轮检查，decisions 始终 8 条（4 open + 4 首次 hold），ledger 始终 4 条；连续 wait / payback / cap 的 2 本账检查 1500 轮，decisions 各场景均 4 条、ledger 仅 2 条 open，拒绝累计 3000 次。另验证原因转换、数值变化、kill / hold、初次 / 再入场拒绝、现金反向失败、真实动作完整性、持仓 / 权益 / 风险不受去重影响以及分段重放确定性；关闭兼容测试仍通过。

P3 审计字段：反向换汇执行拒绝在移除临时 ledger 行前深复制 `unsold`（token / amount / reason），真实原因优先取顶层 reason、其次 unsold.reason，进入拒绝 decision 的 `execution_reason / refusal_cause` 和有界诊断样本。同原因重复仍去重，原因变化重新写入。新增故障注入：预检报价成功、第二次执行报价抛 ValueError，book / 现金不变、ledger 不增，复制后的证据不受原拒绝行后续修改影响。修复前新测试因缺失 unsold 失败；修复后日志专项 18 passed / 0 failed，全量 `uv run pytest -q` 为 674 passed / 0 failed / 16 skipped，32.52s，输出 `tmp/p1m/p3-final-pytest.txt`。此改动只补审计字段。

历史边界（P1-T2）：当时只有 `PaperEngine.resume_slot(<逻辑槽名>)`，PaperRunner journal 尚无 owner resume 持久化操作。后续 P1-T4 已补纸面 runner 的请求队列、业主操作 journal 与 CLI，见 [业主操作说明](owner-operations.md)；逻辑槽放行同时解除总账线布防，物理池放行及 HALT 重置独立处理，仍不涉及 live / exec。

## 参考依据

- [本任务](../TASK.md)：默认配置、统计口径及验收要求。
- 第一阶段管仓设计说明：检查、回本、止损、总账与撤出资产。
- 治理与管理规则说明：2026-10-22「选池与管仓流程」。
- [账本](../src/lpbot/paper/ledger.py) 与 [v3 数学](../src/lpbot/v3math/) 的既有精确报价、持仓和成本会计。
