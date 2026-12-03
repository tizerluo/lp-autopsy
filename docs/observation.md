# 阶段 2 观察池

管理方在消息 `dd08b15e-6de3-44ee-97cd-a7b2e5ae4805` 确认：独立进程、独立状态；重新入选开新 admission episode；按每链成功扫描次数计数。部署和新增 launchd 任务由管理方执行。本提交的 `config/observation.yaml` 保留 `since: null`。

部署后使用：

```sh
uv run python -m lpbot.ops.cli --state-dir ../m4/observe_state observe run
uv run python -m lpbot.ops.cli --state-dir ../m4/observe_state observe status
uv run python -m lpbot.ops.cli --state-dir ../m4/observe_state observe report
uv run python -m lpbot.rotation.discovery_history ../m4/onchain_universe/discovery_history.jsonl
```

`--cfg-dir` 沿用现有全局选项。观察的常态日志显式使用公共端点；全局 `--hyperrpc` 不启用观察补洞，付费补洞只由下述配置控制。没有签名、发送交易、通知器调用或 live_target。since 为 null 或尚未到生效时刻，run / once / report 直接返回，不建目录、数据库、锁、线程，不读取历史名单，也不构造 RPC 客户端。配置文件读取本身是判断是否启用所必需的唯一读取。

## 名单和连续性

扫描器先照常发布原有文件；启用后再将每链 steady、wash 前 `top_n`（默认20）的结构化字段写入 `discovery_history.jsonl`。字段包括 key、名称、类别、APR/方法、vol/TVL、sigma、价宽、有效样本、wash_score 及明确的身份可疑/失效标记。失败扫描有单独记录，不伪造空榜。

成功记录必须来自本轮链扫描与本轮 discovery，不能带链错误、discovery error 或 enrichment_error。可选 quote-pair 附加快照失败不否定已取得的有效主名单。同一个 `(chain, scan_ts)` 只处理一次；内容冲突拒绝。半行保留到独立 quarantine 文件，完成行保持不变。

入选使用 steady / wash 并集，同一池两榜同时出现也只算一次。有效样本必须是整数且至少20；未核实身份（null）不等于可疑，不根据符号猜发行方。只有 `identity_suspect: true` 或 `invalidated: true` 才按明确可疑/失效处理。

默认12个成功扫描记录触发；第一到第十二通常相隔22小时，不另加24小时门槛。失败记录既不增长在榜次数，也不增长掉榜次数。掉榜只在成功记录中累计，默认12次请求退出；触发绑定首次达标的掉榜记录，不能被后续失败或一次补读中的重新在榜抹掉。扫描延迟发布时，退出不回退已经推进的引擎：触发扫描时间与实际退出时间分别记录。容量默认每链6、总12；先按首次达标时间、再按 key 排序，已有 episode 保留名额，不因后来高 APR 自动替换。暂时读取失败的候选不占用已入选名额。

## 隔离、记账和重放

现有 `runner.py` 不改、不读观察配置。观察进程不用主 runner 的 Store，也不向现有三个槽注册池。新配置文件不进入现有四文件 cfg_hash。每个池各自一个 PaperEngine / KillSwitch，采用 stock 的主臂参数及风险参数，另跑 ultra（±0.05%）和 ultra01（±0.01%）臂；默认两档 $90 / $1000，各臂各档是独立反事实，不能相加作为组合收益。

初次入场复用现有 wallet plan / C100 门槛和 `open_wallet`，计入从报价现金调为 LP 比例的 swap 与 gas。之后复用现有 deploy / exit 成本。主臂按 stock 的 UTC 每日检查；超窄臂初次入场后在 UTC 整点每小时检查，仍在区间不重铺，出区间才重铺。目标价宽按实际 sqrt price 向外对齐 tick spacing；粗 spacing 会形成更宽的实际区间，输出实际 tick bounds。

`narrow_half_widths: {ultra: 0.0005, ultra01: 0.0001}` 配置多条臂。臂名须为小写字母开头的32字符以内标识符，不能是 primary；宽度须有限、在0与1之间且互不重复。新键存在时优先；旧配置只有 `narrow_half_width` 时仍产生单条 ultra，未写宽度则兼容旧默认0.0005。臂名及宽度同时冻结在 genesis 的 half_widths 和 episode/config/observation.yaml，新 episode 的 strategy/shadow 也冻结对应臂名。旧 genesis 的 half_width 单臂按原样重放，不从当前配置补臂。只有 settings 而无 episode 的现有状态目录无需清空，升级会追加新 settings，未来 admission 从一开始带三臂。

价格1附近，spacing=1时两档tick分别为[-6,5]和[-2,1]；spacing=10时均为[-10,10]，spacing=60时均为[-60,60]。相同tick仍各自开仓、分费、记成本，JSON用 same_range_as 标注，status/周报的臂名单元格显示「取整后与 ultra 相同」，其余列不变。新增臂复用同一份行情与风险读取，不增加RPC；同假链双实例逐轮请求计数相同，原primary/ultra账本逐值相同。

两档是配置分配上限；既有流动性/退出门槛可能缩量或拒绝，实际初次入金单列。未投入的金额不当作亏损，未开仓不显示虚构的零收益。

手续费复用 PoolReplayer 的逐事件虚拟分费与真实活跃流动性；各反事实仓位分别按自己的 `Lv/(L+Lv)` 参与，不互相稀释。Flash 使用 episode 冻结策略中的已有生效键。`replay_health` 和 `fee_mismatches` 单列数据质量；unmatched Swap 或缺 bitmap 覆盖时的估计不能称作完整精确费用重放。纸面结果也不是实际成交收益。

观察 KillSwitch 不评估组合回撤/周亏，三层 live 风控关闭；原有逐池价格、流动性、TVL、token 状态和本地退出报价规则继续评估，只影响本池各臂两档。风险输入不可用时记录读取错误，不虚构可用读数。每小时复核 factory；明确不匹配请求退出，普通 RPC 失败不推断池失效。发生 kill 记录 `observe_kill`，错误记录 `observe_error`，只写 `observe_state/alerts.log`。现有 notifier 的 SOURCES 只指向 paper_state/alerts.log 和 live_state/live_alerts.log，因此不需要通知器补丁。

原始日志、检查点和 cursor 存在观察进程自己的 SQLite（FULL synchronous）。episode 的配置和 genesis 快照先原子落盘，再 fsync admission journal。扫描、入选、覆盖扩展、风险输入、推进、退出均进自己的 journal；重放不依赖当前名单文件。退出先记 durable journal，再撤出记账，避免崩溃重试重复扣成本。重新达标有新的 episode id、新的 $90/$1000；旧账和退出成本保留，汇总按 episode 列，不把新本金当盈利。

advance 默认每900秒检查点，并在 risk / coverage / retire / data_gap 前强制屏障。每轮用原子 `progress.json` 保存引擎最终水位；已提交的 raw Store 和 journal 先持久化，再写水位，最后发布 status。因此崩溃后的轮间尾部可确定性补回，不需要每个池每轮追加 advance。journal 或 progress 持久化不确定时停止本观察进程，不能继续发送补洞请求或记账。正常关闭会补齐最终检查点。

公共日志每轮重读最近64块；在已确认区间发现新增日志（包括原本完全没有本池日志的块）、旧日志消失或换 block hash，均视作历史修订。重新构造引擎并重跑 journal 与 progress 水位，已越过的小时决策也重新计算；清除退出 episode 的缓存汇总，更新 status 和已写周报。连续运行、同库 rebuild、全新进程重启须一致。该重叠范围不提供任意深度 reorg 的检测保证。

status 和 weekly 都在 observe_state，带达标/入选/退出时刻。P&L 从实际初次入金算起，含初始 swap/gas；新 episode 当周也包含这些入场成本。历史周报用当时 mark、费用、成本和动作次数，不能拿后来的费用或退出状态回填。尚无数据或未开仓显示 N/A；数据截止时刻和是否完整单列。

status 显示累计 P&L；周报显示期间 P&L/费用/成本，JSON 同时保留累计与 window 字段。当前周报随状态检查点周期更新，跨周写出上一周；手工 `observe report` 是取得观察状态锁后的离线重算，运行中可直接读已写的 status/weekly 文件，不另开第二个写入进程。

## 负载与边界

默认日志轮60秒，状态检查点300秒，逐池风险读取3600秒。每链一次地址列表 getLogs 和一次批量状态检查点；只有整批失败才退回逐池，坏池不阻止其他池推进。公共日志失败后按状态周期退避。真实 Rpc 复用现有单次、10秒超时的日志传输，不在观察内部叠加共享 Rpc 的五次传输重试。没有主 runner 的调用或等待链路；观察进程阻塞或退出不阻塞主 runner。共享公共端点的增加负载仍要计入部署预算，不能只以进程隔离代替负载评估。

成功单页工况下，C条链的日志轮 `3C` 次（主RPC head、日志源自己的head、getLogs），带状态轮 `4C` 次；公共批量与逐池回退共用本轮同一个日志源和其已确认head。风险轮每个观察池通常8次，代理实现读取可能增加。首次初始化通常每个去重池6次。12池/2链/2参考池的稳态估计为 `6/60 + 2/300 + 96/3600 = 0.133333` 次/秒；整批失败、分页、proxy、anchor、bitmap重试另计。与主 runner 同端点的分项、增幅、假链实测及30/90天增长在验证报告中列出，不能将离线耗时当作在线provider延迟。

## 历史窗口与可选补洞

`public_history_blocks` 默认 Robinhood=2000、BSC=null。2000来自当前公共端点的已知可用范围，不是共识规则；null只表示没有已知广告边界，不证明历史完整。已确认完整的cursor不会跳到新head。已知窗口外的未读区间在请求前标 data_gap；未确认完整的公共读取失败同样标记。受影响 episode（包括依赖该定价池的 episode）停止推进、风险注入与重铺，status JSON和Markdown显示缺口、最后记账时刻；不能把缺口当作零手续费。读取异常不转移到主 runner 的 feed/error计数。

日志终点取主RPC head与本轮实际日志源head的较小者，cursor不能超过日志源已确认水位；保留窗口的起点也按日志源自己的head计算。日志源落后或head读取失败时记data_gap并停账，已读取前缀可保存，但不能清除尚未读取的尾部；追平后从保留cursor补读，再恢复记账。普通公共日志和可选archive均使用同一源的head与getLogs，不把其他端点的head当作完整性证据。

`hyper_backfill_enabled: false` 默认关闭，是否开启由管理方和业主决定。开启后只对未读缺段用HyperRPC，常态和窗口内尾部仍用公共端点；同区间合并地址列表，整批失败才逐池回退。每次archive尝试先读该源head，确认能覆盖完整缺段再取日志，head也计为付费POST。每次实际 HyperRPC POST 前记录 `backfill_post`，超时/失败也不退计数。真实传输按已有5000块页拆分，日志数量上限会继续拆页；这不是每个请求的成功保证。`hyper_backfill_retry_seconds` 默认3600，并在重启后保留；不按变化的head绕过重试间隔。补洞和公共尾部都确认完成后才清 gap、恢复账本。普通公共日志恢复也可清除尚在可读范围内的 gap。

没有 active episode 使用的定价/旧池区间不构成资金暴露；新 admission 可以建立新 genesis，并显式记 `source_reanchor`，不会为闲置期间付费补数据。只要仍有任何 active episode 依赖该源，就不能重锚绕过其缺口。

补全日志并不自动补出停机期间缺失的外部风险读取或每个状态检查点。报告保留既有逐笔回放模型及其时间/USD估值假设；窗口外补洞与连续读取完全一致的测试使用完整、恒定块时钟的假数据，不据此声称能还原所有真实链下观察。正常无gap时每月补洞请求为0； outage 场景的逻辑页数、失败上界假设及每月估算见验证报告。
