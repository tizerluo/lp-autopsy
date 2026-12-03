# KS：股票池提醒、财报日历与价格回滞

只开发、未部署。`config/risk.yaml` 的三个新 `since` 均为 `null`；默认保留旧规则。
M4a 主臂不变，启用须按 代码审查与人工确认的部署流程，由操作员填当前 UTC 生效时刻，不能回填历史。

## R1

`kill.pool_drop_soft` 只作用于列出的 `classes` 和 `triggers`。启用后，股票池
`liquidity_drop` / `tvl_drop_24h` 发 `NONE` 的提醒开始与解除，不创建或延长冷却。
提醒生效前已启动的旧冷却保留。meme 的这两条规则保持原样。

`can_enter` / `entry_restricted` 独立于 `can_remint`，覆盖止损后换池、轮换、每周、直接 owner 换池。
同池 pending 首次开仓和 idle 重入也被拦；已有 open 仓位的撤后重铺照常进行。
所有候选池均受提醒限制时保留原池；独立价格、代币状态、退出成本或回撤硬闸仍能撤出。

新提醒进入 runner 持久化的逐池退出报价队列，下一轮只重读对应池的全仓退出报价，不额外刷新全池 token/TVL，
也不挪动小时刷新时钟。单次失败记录错误，随后仍有既有定时刷新兜底；没有每轮重试。
150bp / 1h 规则和无新报价的原有 fail-safe 均不改。

通知候选补丁在 `patches/ks-notifier.patch`；开始和解除各一封，独立非紧急队列，按池／trigger 的持久事件段去重。
生产 `../notify` 和 Worker 没有被修改。部署说明见 `ks-notify.md`。

## R2

`kill.event_calendar` 示例格式（仓库里的实际 `events` 仍为空）：

```yaml
event_calendar:
  since: null
  pre_exit_s: 1800
  events:
    - pool: robinhood:0x34d0dc122cf9a8eb296fc5e0d3a233625d7d19b7
      ts_utc: "2026-10-28T20:00:00Z"
      kind: earnings
      source: "发行方 IR 页面或已核对的来源说明"
```

只对 Robinhood、stock、相同 canonical pool key 生效。程序不联网抓事件。
额外日历定时器精确落在 `ts_utc-pre_exit_s` 和重新进入边界，不移动原 15 分钟风控网格。
`event_calendar_exit` 沿用普通 kill 的撤出记账与换池流程，但这条触发本身不启动 72h 冷却。

重新进入边界为事件之后第一个常规美股开盘（纽约 09:30）再过一小时。
用 `America/New_York` 换算夏令时：2026-10-29 为 14:30Z，11-02 为 15:30Z。
周末及标准 NYSE 全日休市跳过；临时紧急休市没有离线表。提前收市不改变当日常规开盘。
重入还要满足全部其它规则；财报后触发价格止损仍会启动通常的冷却，不因日历解除而清掉。

## R3

独立 `kill.price_clear_hysteresis.since` 只为 `drop_24h` 和 `drop_from_7d_high` 启用清除回滞。
首次止损阈值不变；触发后必须回到阈值的 90% 以内才解除。中间保持同一事件段，不重复开始或顺延冷却。
本条按 D3 同时适用于 stock 和 meme；旧 `clear_hysteresis` 的 since 和 triggers 均保留。

## 离线验证与研究

`scripts/ks_replay.py` 复用 KR 的离线禁网与真实 PaperRunner 重建方法。
所有 Runner 写入只落在 `.ks/runs/`；冻结输入来自 SQLite 的只读 backup，不直接让 Runner 打开源目录。
独立 `git archive 3033e58` 与新代码的未来 since 重放对比完整引擎 fingerprint。
新增 null 配置会产生正常 `config_changed`；旧字节金样继续固定旧配置，另测真实 null-key 升级行为。

报告入口：`reports/kill-rule-ab-2026-10-30.md` 与同名 JSON。真实网络／fork 测试保持 opt-in，
Keychain roundtrip 按任务用 `--deselect tests/test_exec_send.py::test_keychain_wallet_roundtrip` 排除。
