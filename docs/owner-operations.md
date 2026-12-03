# 纸面 runner 的业主操作

本入口由业主本人，或授权操作员按规范使用；本机状态目录的文件权限沿用本地操作权限。只操作 paper 引擎的风险闩锁，不处理实盘发送状态。

## CLI 与结果

```sh
python -m lpbot.ops.cli --state-dir /path/to/paper_state owner resume-slot satellite --note '业主已核对，放行逻辑槽' --request-id owner-20261023-01
python -m lpbot.ops.cli --state-dir /path/to/paper_state owner resume-pool bsc:0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa --note '业主已核对代币状态'
python -m lpbot.ops.cli --state-dir /path/to/paper_state owner reset-halt --note '业主已核对组合风险'
```

`resume-slot` 的目标是逻辑槽名，释放 KillSwitch 的逻辑槽 hold，同时通过 P1-T2 的 `resume_slot` 解除总账线布防；原始本金不变，权益严格回到线上才重新布防。`resume-pool` 的目标是目前归属某槽的 pool key，释放代币状态等风险退出留下的物理池 hold。二者互不代替，不清除物理池的 72h 冷却或仍生效的风险条件。`reset-halt` 解除 HALT 并按当前权益重设回撤峰值，不顺带放行槽或池；确认之前的历史点不会重建旧高点，此 bug 修复不受 since 限制。P1-R1 三层规则生效后该命令也用于确认组合回撤提醒。没有 HALT 或待确认提醒时仍为无操作，不重新锚定健康组合的峰值。P1-R1 主槽回撤 hold 的 `resume-slot` 会同时按当前槽权益重设主槽峰值，详见 [risk-layers.md](risk-layers.md)。

CLI 只原子写 `owner_requests/pending/<id>.json`，不创建 runner、不访问 SQLite、不请求 RPC。返回 `outcome=queued` 表示已排队。可在 runner 停止、甚至尚未初始化时入队；请求等待其初始化并执行下一步。运行中不需要重启，runner 每步开始只取一次完整请求快照，在本步引擎推进、数据覆盖与观察注入之后处理这批请求；快照之后到达的请求留到下一步，不在本步再次扫描。行情暂不可推进时，可在已保存的引擎时间应用操作。

默认生成 UUID；传 `--request-id` 可安全重试。相同 ID、动作、目标、by 与 note 返回已有排队或结果；复用 ID 改动作 / 目标 / note 会拒绝。应用结果在 `owner_requests/results/<id>.json`，可重复同一 CLI 查询已有结果；未知槽 / 池由 runner 拒绝，结果为 `rejected` 并发 `owner_action` 告警，不修改闩锁。note 必填、最多 2000 字符；请求 ID 仅允许字母数字与 `_.-`，最多 80 字符。

CLI 在发布前、读 pending 之后以及发布后都复查已有结果，覆盖原请求恰好完成的竞态；若发现冲突，只撤回自己刚发布的请求，不覆盖原回执。若冲突 pending 已进入 runner 快照，runner 将拒绝回执与原请求副本保存到 `owner_requests/rejected/<id>-<内容哈希>.json`，发独立拒绝告警后移除 pending，并继续后续请求。原 journal 与 `results/<id>.json` 保持原样。

## Journal 与重放

请求文件示例：

```json
{"id":"owner-20261023-01","action":"resume_slot","target":"satellite","by":"owner","note":"业主核对后放行","wall":1792720000}
```

runner 按请求 wall、再按 ID 排序，同批应用在相同的当前 `engine.now`；wall 不是回测时间，也不能指定历史生效点。journal 示例：

```json
{"kind":"owner","id":"owner-20261023-01","t":1792719900,"action":"resume_slot","target":"satellite","by":"owner","note":"业主核对后放行","wall":1792720010,"requested_wall":1792720000,"outcome":"applied","initial_journal_prefix":0}
```

未知目标等首次拒绝同样写入 journal，`outcome=rejected` 并附 `reason`；复用已提交 ID 的冲突只隔离，不向 journal 追加冲突行。通常重放逐行 `run_until(t)`，在该行位置应用业主操作，与同秒 observations / add / retire / coverage 的原顺序一致；拒绝记录不应用。相同 ID 的重复 journal 行只处理一次，journal 内相互冲突的 ID 仍明确报错。

初始时刻有一个兼容边界：旧 runner 可能在 initial timers 排空前，已向 journal 写入 start_ts 的观察。新 owner 行的 `initial_journal_prefix=N` 记录实际初始排空屏障之前的 N 行；重放先按原顺序应用这个 start_ts 前缀，再排空 timers，随后按通常的逐行屏障执行。步首快照非空时，实时屏障固定在本步注入前，处理中不再推进引擎。这样，即使首步中途到达 resume_pool，下一步释放后仍保留原本应有的 72h 冷却、仓位与 live_target。无 owner 历史不改变原屏障或 journal 字节；缺此字段的旧 owner 格式按 0 处理。

R3 在首次 owner 提交之前就保存屏障来源：`owner_requests/initial_barrier.json` 在新引擎初始 timers 尚未排空时、任何本步 journal 注入之前原子写入并 fsync 文件与目录；不必等待 pending 请求出现。随后只有屏障状态变化才写，不按检查或 step 重复写。例如：

```json
{"version":1,"start_ts":1791763200,"status":"pending","prefix":null}
{"version":1,"start_ts":1791763200,"status":"drained","prefix":1}
```

`pending` 表示初始 timers 尚待执行；`drained / prefix=N` 在执行 timers 前先持久提交该屏障意图，即使写完后立即中断，也能按 N 还原并执行。已有 pending、但尚无 owner journal 时，恢复先读取 sidecar：pending 状态的 start_ts 观察先应用、随后才执行初始 timers；drained 状态按固定 prefix 重放。后续 owner journal 仍保存同一 prefix，二者必须一致。

R4 的跨文件顺序：只有需要发布新的 sidecar 时，先 fsync 现有 journal 文件，再 fsync 状态目录，持久化被引用的前缀及 journal / owner_requests 的目录项；随后才原子写 sidecar、fsync sidecar 文件及其目录。pending 与 drained 发布共用这个入口。若前缀同步失败，不能发布新 checkpoint 或推进 timers / 执行业主操作；屏障不变的后续步骤不增加 journal fsync。journal 的行格式、内容以及 runner_state 字段均不改。

sidecar 损坏、start_ts / schema 不匹配、prefix 越界、pending 却已有未来时刻记录、或与 owner journal 冲突时明确报错，不提交 / 放行业主操作。没有 sidecar 的旧状态继续原重建语义；已运行多步、已过初始屏障时不补造 sidecar。无 owner 历史、无 pending 时也保留原重建屏障；只有实际采用该重建引擎的 runner 会同步现有 sidecar 的来源，纯离线 build 不写文件。`runner_state.json` 不增加字段；原 journal、fingerprint、status、live_target 的无操作内容保持不变，新增文件仅为上述 sidecar。

顺序是：验证请求 → 原子提交完整 journal 行并 fsync → 应用引擎 API → 写 `owner_action` 到 alerts.log → 写结果 → 删除 pending。业主操作频率低，提交时复制既有 journal 到同目录临时文件，再原子替换，避免中断留下半行业主指令；只有 runner 主线程写 journal，继续沿用一个状态目录只运行一个 runner 的使用方式。CLI 的 pending 文件也通过原子发布完成，多个 CLI 同时入队相同 ID 不覆盖彼此。

journal 是幂等依据；结果回执丢失也不重复应用。若在提交后、应用后或告警后中断，重启由 journal 恢复原时刻动作，再完成尚未收尾的请求。告警恢复先将不完整尾部隔离到 `owner_requests/recovery/alerts-tail-<哈希>.bin`，再从行首追加；完整 JSON 只缺换行时补换行。`owner_event_id` 区分正常结果与同 ID 的冲突拒绝，兼容旧 `request_id`。每次完成都确认有独立可解析的本条告警，并执行 alerts.log 的 fsync 和目录屏障；即使重试已找到 ID 也不跳过。随后才持久化结果并删除 pending。告警追加 / 尾部恢复由同一锁串行化，其他告警也不能拼进半行尾部。

操作结果会强制刷新 status，`owner_controls` 列出 held_slots / held_pools / halted 以及所需的释放命令；status.md 同步显示。无 hold / HALT 且无业主历史时保持原状态文件结构。

## 验证

`tests/test_p1_owner_ops.py` 使用离线池与真实 PaperRunner / StoreSource 重放，覆盖逻辑槽解除布防、物理池冷却保留、HALT 重置、同秒操作顺序、并发 / 重试、停机排队、非法请求、三处中断恢复和状态显示。无操作对照独立取自 `git archive cf160e7 src config`：既有 smoke runner 场景的 fingerprint / journal / 健康 status.json SHA-256 分别为：

```text
ee8df1d366da5669aefd0fbffd997bdbdd2d1beb134b3c40653a0929f0cb74bd
baf1791e05549707d9fa4d6f1ecd2ec5400bf6093d87420093cd2c910aed1b50
680cacb235b0e19712260e0707e3a0c5abf784140e7dcdf492c3a61959b9a589
```

03f39ea 验证：业主操作专项 27 passed / 0 failed；新增专项与原 runner 测试（补最后一项并发竞态前）43 passed / 1 skipped；全量 `uv run pytest -q` 为 701 passed / 0 failed / 16 skipped，36.75s。复用已批准 C100 环境，`UV_NO_SYNC=1 / UV_OFFLINE=1 / PYTHONDONTWRITEBYTECODE=1 / LPBOT_FORK_TESTS=0`，PATH 排除 macOS security，未创建或修改 `.venv`；同一环境原基线为 674 passed / 16 skipped。完整输出在忽略目录 `tmp/p1o/final-pytest.txt`。未操作生产状态目录或真实链上服务。

R2 验证：最初 6 个故障 / 竞态回归在 03f39ea 全部失败；修复后 `tests/test_p1_owner_ops_r2.py` 的 14 项通过，与原 owner / runner 测试合计 58 passed / 1 skipped。覆盖晚到请求延至下步、main k1000+dust 的重启冷却 / live_target 一致、发布前后完成竞态、冲突隔离后继续刷新、半行与缺换行的告警恢复、append 后 fsync 失败的同进程 / 重启恢复，以及其他告警不拼接损坏尾行。最终 `uv run pytest -q`：715 passed / 0 failed / 16 skipped，35.42s；环境与前轮相同，输出 `tmp/p1o/r2-final-pytest.txt`。

除既有 smoke 无操作对照外，另用独立 master cf160e7 在 `safe_target=start_ts` 注入 paused、随后推进 30s，核对无 owner 历史的旧首步边界：两步实时 fingerprint SHA-256 分别为 `092c18b5940b747193e2414327f2f30693b00918a4851bec885e62bca2b151b3`、`98969f50ad5be7bdba222f4366ccd3805fbdea3b5af35f26ef67f5a43ba91fe5`，journal 为 `3c602893b723c09fe27c4431b0e84821eb997f3a89e63f470e9965b7ace792d7`；R2 与 master 逐字节一致。

R3 验证：新增 `tests/test_p1_owner_ops_r3.py` 17 项，与原 owner / R2 / runner 回归合计 75 passed / 1 skipped。修改前，两项 A/B 测试复现「首步迟到排队后、首 owner 提交前重启」的分叉；修复后覆盖同一时刻、推进 300s、无新行情三条恢复路径，冷却、main k1000+dust 仓位、fingerprint 与 live_target 全相同。另覆盖 runner_state 尚未保存时中断、drained 写完但 timers 尚未执行时中断、损坏 / 冲突 sidecar 拒绝、120 步无 sidecar 旧状态升级及首次 owner 后再次重启。

无请求时，独立取 4a076b3 runner 的确定性首步 / 第二步对照，`runner_state.json / journal.jsonl / status.json / live_target.json` 八个 SHA-256 均逐字节相同，固化在 R3 测试中；既有 cf160e7 fingerprint / journal / status 对照仍通过。R3 不在 runner_state 加字段，新增元数据只在 sidecar。最终同一离线环境 `uv run pytest -q`：732 passed / 0 failed / 16 skipped，38.10s；完整输出 `tmp/p1o/r3-final-pytest.txt`。未创建或修改 `.venv`，未操作生产状态。

R4 验证：`tests/test_p1_owner_ops_r4.py` 新增 7 项，修改前 6 failed / 1 passed；修复后与原 owner / R2 / R3 / runner 回归合计 82 passed / 1 skipped。验证 pending / drained 发布之前 journal 文件及目录同步的顺序、允许丢失未同步尾部 / 目录项的 IO 模型下恢复、依赖 fsync 失败时不提前发布 checkpoint，以及稳定屏障不增加逐步同步。最终同一离线环境 `uv run pytest -q`：739 passed / 0 failed / 16 skipped，38.85s，输出 `tmp/p1o/r4-final-pytest.txt`；原无请求字节对照仍通过，journal 格式与 runner_state 字段不变。
