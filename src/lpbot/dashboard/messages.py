"""Server wording as message trees, rendered in the viewer's language by the browser (docs/design.md §7).

A message is {"key": "<catalog key>", "params": {...}}. msg() projects the params onto the template's placeholders
before anything is serialised, so a runner field that was never public cannot ride along to the API:
- a param the template has no placeholder for is dropped;
- a number placeholder ("{v:pct1}", "{n:count}") keeps only a finite number, anything else becomes None ("—");
- a text placeholder ("{name}") keeps only a string, a bilingual data text {"zh": …, "en": …} (no other keys), or a
  nested message, which is rebuilt the same way (its key must be in ZH, unknown keys and params are dropped).
A placeholder with no param is left as "{name}" for the browser to fill from the alert's `times` (device time zone).

ZH below renders the legacy Chinese fields (title / body / error / warnings); static/js/i18n/zh.js holds the same
templates for the browser and tests/test_ui8.py keeps the two identical. English lives only in static/js/i18n/en.js.
"""

from __future__ import annotations

import math
import re

ZH = {
    # ---------- names shared with the browser ----------
    "slot.main": "主槽", "slot.satellite": "卫星槽", "slot.stock": "股票槽",
    "kind.kill_event": "风控触发", "kind.runner_start": "纸面程序启动", "kind.runner_stop": "纸面程序停止",
    "kind.slot_switch": "槽位换池", "kind.config_changed": "配置更新", "kind.pool_added": "新增池",
    "kind.pool_retired": "池已退役", "kind.universe_register": "候选池登记", "kind.universe_scan": "候选池扫描",
    "kind.weekly_report": "周报生成", "kind.replay_unmatched": "模拟和链上记录对不上",
    "kind.coverage_extended": "价格覆盖范围扩展", "kind._unknown": "未知事件",
    "trigger.drop_24h": "24 小时跌幅",
    "trigger.drop_from_7d_high": "距 7 日高点跌幅",
    "trigger.exit_quote_bps_no_remint": "撤出成本太高·暂停重铺",
    "trigger.exit_quote_bps_exit_after_s": "撤出成本一直太高·撤出",
    "trigger.tvl_drop_24h": "24 小时资金量骤降",
    "trigger.liquidity_drop": "价格附近的资金被抽走",
    "trigger.portfolio_week_loss_satellite_stop": "组合周亏止损",
    "trigger.portfolio_drawdown_halt": "组合回撤全停",
    "trigger.token_paused": "代币合约已暂停",
    "trigger.token_frozen": "代币已冻结",
    "trigger.token_blacklisted": "代币黑名单限制",
    "trigger.token_implementation_changed": "代币合约被升级或改动",
    "trigger.sell_tax_max": "卖出税太高",
    "trigger.top10_holder_jump_pp_1h": "前十大户持仓一小时内大幅变动",
    "trigger.anchor_deviation": "和同股票另一池价差过大",
    "trigger.stable_depeg_alert": "稳定币脱锚预警",
    "trigger.stable_depeg_exit": "稳定币脱锚·撤出",
    "trigger.feed_stale": "行情数据过期",
    "trigger.feed_stale_s": "行情数据过期",
    "trigger.gas_spike": "Gas 费用骤升",
    "trigger.gas_spike_x": "Gas 费用骤升",
    "trigger.rpc_price_disagreement": "两个数据源报价对不上",
    "trigger.usd_stop": "美元止损",
    "trigger.slot_line": "槽级总账线",
    "trigger.live_slot_drawdown_exit": "真钱跟随槽回撤止损",
    "trigger.portfolio_drawdown_alert": "组合回撤提醒（待确认）",
    "level.none": "已解除", "level.freeze": "冻结操作", "level.no_remint": "暂停重铺",
    "level.exit_slot": "退出槽位", "level.halt_all": "全局停机",
    "outcome.none": "风险解除，恢复正常", "outcome.freeze": "这条链上的池暂停常规新操作，仓位不动；更严重的风控要求撤出时照常撤出",
    "outcome.no_remint": "现有仓位保留，但不再重铺", "outcome.exit_slot": "已撤出这个池",
    "outcome.halt_all": "全部撤出并停机，需要你确认放行",
    "backup.exit_slot": "已从候选里撤出（纸面）", "backup.no_remint": "暂停作为候选（纸面）",
    "backup.freeze": "暂停作为候选（纸面）",
    "action.hold": "持有不动", "action.remint": "重铺", "action.blocked": "被风控拦下", "action.exit": "撤出",
    "action.open": "开仓", "action.reenter": "重新入场", "action.wait": "等待", "action.settle_usdt": "换回 USDT",
    "action.slot_line": "槽级总账线停槽", "action._refused": "暂不操作", "action._other": "其他操作",
    "switch.kill_exit": "原池触发风控撤出", "switch.rotate": "轮换到得分更高的池", "switch.retire": "原池退役",
    "switch.owner": "业主操作", "switch.T0": "初始配置",
    "owner.resume-slot": "放行槽", "owner.resume-pool": "放行池", "owner.reset-halt": "确认组合回撤提醒 / 解除全局停机",
    "verdict.stable": "稳定", "verdict.mixed": "方向一致、细节证据不足", "verdict.unsupported": "不支持改",
    "adoption.adopted": "已采用", "adoption.observing": "观察中", "adoption.unchanged": "维持现状",
    "word.global": "全局", "word.risk": "风控", "word.chain_data": "链上数据", "word.chain_of": "{chain} 链",
    "chain.bsc": "BSC", "chain.robinhood": "Robinhood", "word.slot": "槽位", "word.empty": "空",
    "word.action": "操作", "word.portfolio": "组合",
    # ---------- alerts (humanize.describe) ----------
    "alert.kill_title": "{name}：{trigger}",
    "alert.backup_title": "备选池 {name}：{trigger}",
    "alert.cleared_title": "{name}：{trigger}已解除",
    "alert.cleared_body": "指标已回到警戒线以内",
    "alert.drawdown_cleared_title": "{name}：组合回撤提醒已解除",
    "alert.drawdown_cleared_body": "你已确认，提醒消失；组合最高点从确认时的金额重新算",
    "alert.with_outcome": "{body}。{outcome}",
    "kill.drop_24h": "24 小时下跌 {v:pct1}（警戒线 {t:pct0}）",
    "kill.drop_from_7d_high": "比 7 日高点低 {v:pct1}（警戒线 {t:pct0}）",
    "kill.tvl_drop_24h": "池子资金量 24 小时减少 {v:pct1}（警戒线 {t:pct0}）",
    "kill.liquidity_drop": "价格附近流动性比日中位数少 {v:pct1}（警戒线 {t:pct0}）",
    "kill.exit_quote": "现在撤出要付 {v:bps}% 的成本（线 {t:bps}%），先不重铺",
    "kill.exit_after": "撤出成本超线已持续 {v:min}，按规则撤出",
    "kill.week_loss": "本周组合亏损 {v:pct2}（线 {t:pct0}）",
    "kill.week_loss_until": "本周组合亏损 {v:pct2}（线 {t:pct0}）；卫星槽暂停到 {until}",
    "kill.drawdown_halt": "组合回撤 {v:pct2}（线 {t:pct0}），全部停机",
    "kill.feed_stale": "{chain} 行情已 {v:min}没有更新（线 {t:min}）", "kill.feed_stale_any": "行情已 {v:min}没有更新（线 {t:min}）",
    "kill.usd_stop": "仓位价值 {v:usd} 跌破止损线 {t:usd}",
    "kill.slot_line": "槽的总账 {v:usd} 跌破槽级总账线 {t:usd}；槽已停，需要你确认放行",
    "kill.live_slot_drawdown": "从最高点回撤 {v:pct2}（线 {t:pct0}）。纸面已撤出当前池并停住这个槽；真钱会按这个目标跟着撤出，实际状态看真钱仓位卡；需要你确认放行",
    "kill.drawdown_alert": "三个槽合计从最高点回撤 {v:pct2}（线 {t:pct0}）。只是提醒，不撤任何池，真钱照常跟随；需要你确认",
    "kill.depeg_alert": "稳定币偏离 1 美元 {v:pct2}（预警线 {t:pct0}）。只是预警，不撤任何池",
    "kill.anchor": "这只股票和它另一个池的价差 {v:pct1}（线 {t:pct0}）",
    "kill.anchor_for": "这只股票和它另一个池的价差 {v:pct1}（线 {t:pct0}），已持续 {s:min}",
    "kill.alert_other": "风控提醒，详情见日志",
    "kill.token_paused": "这个池的代币合约处于暂停状态，可能卖不出去",
    "kill.token_frozen": "代币转账被冻结（代币本身、我们的钱包或这个池）",
    "kill.token_blacklisted": "这个池或我们的钱包上了代币的黑名单",
    "kill.token_implementation_changed": "代币合约的代码或管理员和当初记录的不一样了",
    "kill.sell_tax": "模拟卖出要交 {v:pct1} 的税（线 {t:pct0}）",
    "kill.top10": "前十大户的持仓占比一小时内变动了 {v:x1} 个百分点（线 {t:x0} 个）",
    "kill.rpc_disagree": "两个数据源给的价格差了 {v:pct2}（线 {t:pct1}）",
    "kill.depeg_exit": "稳定币偏离 1 美元 {v:pct2}（线 {t:pct0}）",
    "kill.held_outcome": "已撤出这个池并停住，等你确认放行（放行后仍有冷却）",
    "kill.gas": "gas 是平时的 {v:x1} 倍",
    "kill.gas_line": "gas 是平时的 {v:x1} 倍（线 {t:x0} 倍）",
    "alert.switch_title": "{slot}换池：{prev} → {pair}",
    "alert.switch_reason": "原因：{reason}",
    "alert.new_candidate": "新候选池：{label}",
    "alert.tracking": "加入跟踪：{label}",
    "alert.candidate_of": "放入{slot}的候选",
    "alert.retired": "池已退役：{pair}",
    "alert.retired_window": "最近 {h:count} 小时表现不达标，不再参与轮换",
    "alert.retired_plain": "不再参与轮换",
    "alert.scan_title": "候选池扫描",
    "alert.scan": "扫描 {rows:count} 个池，{candidates:count} 个达到候选，新加入 {added:count} 个",
    "alert.owner_title": "业主操作：{action} {target}",
    "alert.owner_title_bare": "业主操作：{action}",
    "alert.owner_result": "结果 {outcome}",
    "alert.owner_result_note": "结果 {outcome}；{note}",
    "alert.halt_title": "全局停机",
    "alert.halt_body": "所有槽已撤出并停止操作，确认原因后在本机执行命令放行",
    "alert.feed_down": "{chain} 行情中断",
    "alert.feed_down_body": "已 {age:min} 没有新数据",
    "alert.feed_up": "{chain} 行情恢复",
    "alert.live_daily": "真钱每日对账", "alert.live_error": "真钱跟随出错", "alert.live_book_error": "真钱账本出错",
    "alert.live_other": "真钱事件",
    "alert.runner_start": "纸面程序启动", "alert.runner_stop": "纸面程序停止",
    "alert.config_changed": "参数已更新", "alert.config_changed_body": "参数文件有变化，纸面程序已按新参数运行",
    "alert.weekly_report": "周报已生成",
    "alert.replay_unmatched": "模拟和链上记录对不上",
    "alert.replay_unmatched_body": "累计 {n:count} 处，纸面的准确度会受影响",
    "alert.coverage_extended": "价格覆盖范围已扩展",
    "alert.step_error": "纸面程序出错一次", "alert.rpc_error_burst": "链上数据接口连续出错",
    "alert.universe_error": "候选扫描出错", "alert.universe_full": "候选池已满",
    "alert.untranslatable": "事件详情格式异常，未能翻译",
    "alert.see_log": "详情见日志",
    "alert.error_type": "错误类型 {type}，详情见日志",
    "alert.live_daily_body": "真钱当天损益 {pnl:susd}，与纸面偏差 {dev:usd}",
    "alert.stop_signal": "收到停止指令",
    "alert.stop_deadline": "到了设定的运行时长",
    "owner_result.applied": "已执行",
    "owner_result.rejected": "被拒绝，没有生效",
    # ---------- a slot's last decision ----------
    "decision.lazy_hold": "价格离区间中心不远，不动省成本",
    "decision.out_of_range": "价格出了区间，重铺",
    "decision.kill_level": "风控级别「{level}」，不操作",
    "decision.lazy_remint": "价格离区间中心太远，重铺",
    "decision.strict": "每次检查都按现价重铺",
    "decision.open": "还没有仓位，开仓",
    "decision.no_samples_hold": "价格记录还不够，先不动",
    "decision.no_samples_open": "价格记录还不够，先不开仓",
    "decision.slot_held": "槽已停（槽级总账线），等你确认放行",
    "decision.refused_wait": "价格出了区间，先等一等再决定要不要重铺",
    "decision.refused_payback": "预计短时间内回不了本，这次不重铺",
    "decision.refused_cap": "可用的钱不够，这次不操作",
    "decision.refused_execution": "模拟成交没通过（比如滑点太大），这次不操作",
    "decision.refused_cash_restore": "换回原来币种的检查没通过，这次不开仓",
    "decision.see_log": "详情见日志",
    "decision.rejected": "执行被拒（状态未变）",
    # ---------- data envelopes (loaders) ----------
    "msg.unavailable": "数据不可用：{reason}",
    "msg.not_object": "{label} 应为对象",
    "msg.not_text": "{label} 应为文本",
    "msg.not_number": "{label} 应为数值",
    "msg.not_finite": "{label} 不是有限数值",
    "msg.not_array": "{label} 应为数组",
    "msg.not_bool": "{label} 应为布尔值",
    "msg.bad_time": "时间戳无效",
    "msg.json_nonfinite": "JSON 中包含非有限数值 {value}",
    "msg.too_big": "{name} 超出 16 MiB 读取上限",
    "msg.missing_file": "缺少文件 {name}",
    "msg.bad_json": "{name} JSON 格式错误",
    "msg.unreadable": "{name} 无法读取（{error}）",
    "msg.tail_bytes": "{name} 仅读取末尾 {n:count} 字节，较早记录可能未覆盖",
    "msg.tail_lines": "{name} 仅保留末尾 {n:count} 行",
    "msg.bad_lines": "{name} 跳过 {n:count} 行格式错误的记录",
    "msg.books_dir": "无法读取池统计目录",
    "msg.bad_enum": "stability.verdict 或 adoption.status 不在约定取值内",
    "msg.bad_value": "{label} 的值不在约定范围内，按未知处理",
    "msg.too_deep": "JSON 嵌套过深",
    "msg.bad_shape": "数据格式异常（{error}）",
    "msg.no_book": "真钱本金与起始时间不可用（文件中没有 book）",
    "msg.no_principal": "真钱本金不可用（{field} 缺少或无效）",
    "msg.no_start": "真钱起始时间不可用（opened_ts 缺少或无效）",
    "msg.stale": "{label} 数据已过期（超过 {n:count} 分钟）",
    "msg.future": "{label} 数据时间在未来，请检查时钟",
    "msg.names_text": "names 映射值应为文本",
    "msg.names_unavailable": "池名称数据不可用：{error}",
    "msg.no_returns": "portfolio 的 k1000 / dust 均缺少有效收益数据",
    "msg.waiting_lifetime": "等待数据：纸面「至今」的账还没开始导出",
    "msg.waiting_daily": "等待数据：纸面每天的记录还没开始导出（{error}）",
    "msg.waiting_daily_empty": "等待数据：纸面每天的记录里还没有能用的数据",
    "msg.no_scale": "没有任何规模的数据",
    "msg.daily_skipped": "纸面逐日记录跳过 {n:count} 行字段错误的记录",
    "msg.bad_broken": "eval.broken 缺少或格式错误",
    "msg.no_position": "缺少 position 字段",
    "msg.no_main_pool": "缺少 main.active_pool",
    "msg.sync_unknown": "纸面仓位数据不可用，无法完整核对同步：{error}",
    "msg.recon_skipped": "逐日对账跳过 {n:count} 行字段错误的记录",
    "msg.live_unknown": "真钱数据不可用，槽位资金属性未知",
    "msg.no_slot_returns": "缺少槽位收益",
    "msg.pools_skipped": "池统计跳过 {n:count} 行字段错误的记录",
    "msg.alerts_skipped": "告警跳过 {n:count} 行字段或时间错误的记录",
    "msg.bad_active_pool": "{name}.active_pool 缺少或格式错误",
    "msg.release_hidden": "放行命令格式未识别，已隐藏，请看 status.md",
    "msg.exit_unknown": "真钱撤出原因不可用：{error}",
    "msg.exit_malformed": "最近一次真钱撤出记录格式不对，原因或时间按未知处理",
    "msg.follower_unknown": "真钱跟随状态未知：{error}",
    "msg.stops_unknown": "告警日志不可用，无法判断限时暂停：{error}",
    "msg.bad_priority": "待决项 {id} 的 priority 无效，按 now 处理",
    "msg.tournament_pending": "擂台结果尚未就绪",
    "msg.tournament_title": "{title}（截至 {date}）",
    "msg.tournament_raw": "擂台结果（临时 JSON 格式）",
    "msg.not_observation": "这不是候选池观察进程的状态文件（observation_only 不是 true）",
    "msg.observe_skipped": "候选池观察跳过 {n:count} 条格式不对的记录",
    "msg.oos_schema": "主槽对比文件的格式不认识（schema 应为 lpbot-main-oos/1）",
    "msg.oos_daily": "逐日累计里两组的天数不一样",
    "msg.observe_range": "候选池观察里「{label}」有数值超出合理范围，已按未知处理",
    "msg.unserializable": "数据里有无法输出的数值（{error}），这一块暂时显示不了",
    "label.time": "时间", "label.number": "数值", "label.json_number": "JSON 数值", "label.log_line": "日志行",
    "label.slots_item": "slots 项", "label.held_slots_item": "held_slots 项", "label.held_pools_item": "held_pools 项",
    "label.pool_row": "池统计行", "label.decision_item": "待决项",
    "label.paper_engine": "纸面引擎", "label.snapshot": "状态快照", "label.live_position": "真钱仓位", "label.slots": "槽位",
    "label.observe": "候选池观察", "label.observe_average": "分组平均", "label.observe_errors": "读取错误次数",
    "label.observe_scans": "扫描失败次数", "label.observe_unmatched": "重放对不上的笔数", "label.observe_fee_checks": "手续费核对次数",
}

PLACEHOLDER = re.compile(r"\{(\w+)(?::(\w+))?\}")


def finite(value):
    """Displayable number: rejects bools, non-numbers and integers too large for a float (10**400)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and abs(value) < 1e15
    except OverflowError:
        return False


def is_message(value):
    return isinstance(value, dict) and isinstance(value.get("key"), str) and isinstance(value.get("params"), dict)


def is_bilingual(value):
    return (isinstance(value, dict) and isinstance(value.get("zh"), str) and set(value) <= {"zh", "en"}
            and isinstance(value.get("en", ""), str))


MAX_DEPTH = 6  # nested messages in the catalog go 3 deep; anything deeper is not ours


def placeholders(key):
    """{name: format or None} for one template, e.g. kill.usd_stop -> {"v": "usd", "t": "usd"}."""
    return {name: fmt or None for name, fmt in PLACEHOLDER.findall(ZH[key])}


def text_param(value, depth):
    if isinstance(value, str):
        return value
    if is_bilingual(value):
        return dict(value)
    if is_message(value) and value["key"] in ZH and depth < MAX_DEPTH:
        return build(value["key"], value["params"], depth + 1)
    return None


def build(key, params, depth=0):
    projected = {}
    for name, fmt in placeholders(key).items():
        if name in params:
            value = params[name]
            projected[name] = (value if finite(value) else None) if fmt else text_param(value, depth)
    return {"key": key, "params": projected}


def msg(key, **params):
    if key not in ZH:
        raise KeyError(key)
    return build(key, params)


def section(prefix):
    """{id: Chinese text} for one name group, e.g. section("trigger") -> {"drop_24h": "24 小时跌幅", …}."""
    return {key[len(prefix) + 1:]: value for key, value in ZH.items() if key.startswith(prefix + ".") and "._" not in key}


def named(prefix, key, fallback):
    """The catalog name for prefix.key when there is one, else the fallback (a literal or another message)."""
    return msg(f"{prefix}.{key}") if isinstance(key, str) and f"{prefix}.{key}" in ZH else fallback


def count(value):
    return f"{value:.0f}" if float(value).is_integer() else f"{value:g}"


FORMATS = {
    "pct0": lambda v: f"{v * 100:.0f}%", "pct1": lambda v: f"{v * 100:.1f}%", "pct2": lambda v: f"{v * 100:.2f}%",
    "bps": lambda v: f"{v / 100:.2f}",  # basis points from the runner shown as a percentage
    "usd": lambda v: f"${v:,.2f}",
    # Gains and losses: always signed, minus is U+2212 (docs/copy-guide.md §4); same thresholds as ui.js usdText.
    "susd": lambda v: f"{'−' if v < -0.004 else '+' if v > 0.004 else ''}${abs(v):,.2f}",
    "min": lambda v: f"{v / 60:.0f} 分钟", "count": count,
    "x0": lambda v: f"{v:.0f}", "x1": lambda v: f"{v:.1f}",
}


def text(message):
    """Chinese text of a message (or a literal string); unknown placeholders stay for the browser to fill."""
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    if is_bilingual(message):
        return message["zh"]
    params = message["params"]

    def fill(match):
        name, fmt = match.groups()
        if name not in params:
            return match.group(0)
        value = params[name]
        if value is None:
            return "—"
        if isinstance(value, (int, float)):
            return FORMATS[fmt or "count"](value)
        return "—" if fmt else text(value)
    return PLACEHOLDER.sub(fill, ZH[message["key"]])
