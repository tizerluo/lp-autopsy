#!/usr/bin/env python3
"""lpbot operator notifier: dispatch urgent alerts immediately and batch notices into periodic digests.

Run periodically via cron, systemd timer, or launchd. Read-only on lpbot state. Each run:
  1. reads new lines of paper alerts.log and live live_alerts.log (byte offsets in state.json; the first run
     starts at the end of each file, so history is never mailed; an over-long line is skipped with a warning);
  2. classifies each line from its structured fields only (never raw error text, addresses, hashes or URLs) as
     urgent / notice / ignore, and appends every urgent + notice event to events.jsonl (for agents);
  3. health checks: processes, paper/live status freshness, engine progress and chain feeds;
  4. mails urgent events at once and notices as a digest every DIGEST_S, through the lpbot-notify Worker (token
     from Keychain, never on argv or disk). Mail goes in batches under MAX_MAIL chars; only a batch the Worker
     accepted is removed from the queue. A repeat of the same urgent key within MUTE_S is not mailed but is still
     logged and counted; the key carries the error class, action, broadcast and pause state, so an escalation
     mails at once. Failed sends back off (1, 2, 4 … 30 minutes); delivery is at-least-once (a lost response can
     repeat a mail, which carries its batch id).
If mail fails it shows a macOS notification (at most every 30 minutes).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
M = Path(os.environ.get("LPBOT_STATE_ROOT", "./state"))
SOURCES = {"paper": M / "paper/alerts.log", "live": M / "live/live_alerts.log"}
STATUS = M / "paper/status.json"
LIVE_STATUS = M / "live/live_status.json"
STATE = Path(os.environ.get("LPBOT_NOTIFY_STATE", str(M / "notify_state.json")))
EVENTS = Path(os.environ.get("LPBOT_NOTIFY_EVENTS", str(M / "notify_events.jsonl")))
URL = os.environ.get("LPBOT_NOTIFY_URL", "")
DASHBOARD = os.environ.get("LPBOT_DASHBOARD_URL", "http://127.0.0.1:8790")
MUTE_S = 6 * 3600          # the same urgent key mails at most once per 6 hours (still logged and counted)
DIGEST_S = 6 * 3600        # notices are mailed together at most every 6 hours
STALE_S = 15 * 60          # status.json older than this means the runner is not publishing
ENGINE_LAG_S = 30 * 60     # generated_at - engine.ts; the publisher can be alive while the engine is stuck
FEED_DOWN_S = 30 * 60
LIVE_STALE_S = 30 * 60     # normal RPC-heavy follower cycles can exceed 13 minutes; see README evidence
UNKNOWN_S = 30 * 60        # missing/invalid progress must eventually alert, even when the process stays alive
RECOVER_S = 600            # only a sustained healthy episode clears the alarm and its mute
REPLAY_STALE_S = 3600      # paper events whose engine_ts is older than 1h are catchup replay; suppress non-urgent mail
RPC_WINDOW_S = 3600
RPC_BURST_COUNT = 3
MAX_READ = 2 * 1024 * 1024
MAX_MAIL = 12000           # chars per mail body; the Worker rejects anything over 20000
MAX_QUEUE = 1000           # per queue; beyond it the oldest are dropped and counted in the next mail
BACKOFF_MAX_S = 1800
NOTIFY_EVERY_S = 1800      # macOS fallback notification throttle
PROCS = {"runner": "lpbot.*(ops\\.cli|run)", "follower": "lpbot.*(live\\.follower|live follow)"}
RELEASE = "请在本机通过 lpbot owner 命令确认并放行。"
SLOT_ZH = {"main": "主槽", "satellite": "卫星槽", "stock": "股票槽"}
LEVEL_ZH = {"exit_slot": "撤出这个池", "no_remint": "暂停重铺", "freeze": "冻结操作", "halt_all": "全局停机"}
CHAIN_ZH = {"bsc": "BSC", "robinhood": "Robinhood"}
WORD = re.compile(r"[a-z][a-z0-9_]{0,48}")
# These are accepted only when the kill switch's structured R1 marker is exact.
# Neither detail nor pool identifiers are ever rendered in mail or events.
SOFT_POOL_DROP_TITLES = {
    "liquidity_drop": "股票池流动性提醒：暂停换进",
    "tvl_drop_24h": "股票池TVL提醒：暂停换进",
}


def now() -> int:
    return int(time.time())


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    os.replace(tmp, STATE)


def read_new(name: str, path: Path, state: dict) -> tuple[list[dict], bool]:
    """(new complete JSON lines since the saved offset, skipped an over-long line). Rotation restarts at 0."""
    offsets = state.setdefault("offsets", {})
    try:
        st = path.stat()
    except OSError:
        return [], False
    saved = offsets.get(name)
    if saved is None:                                   # first run: start at the end, never mail history
        offsets[name] = {"ino": st.st_ino, "pos": st.st_size}
        return [], False
    pos = saved["pos"] if saved.get("ino") == st.st_ino and saved["pos"] <= st.st_size else 0
    skipping = bool(saved.get("skipping")) and pos != 0
    with path.open("rb") as fh:
        fh.seek(pos)
        chunk = fh.read(MAX_READ)
    skipped = False
    if skipping or (len(chunk) == MAX_READ and b"\n" not in chunk):
        # Inside a line longer than MAX_READ: drop through to the next newline so later events are not blocked.
        nl = chunk.find(b"\n")
        skipped = True
        if nl < 0:
            offsets[name] = {"ino": st.st_ino, "pos": pos + len(chunk), "skipping": True}
            return [], skipped
        pos, chunk = pos + nl + 1, chunk[nl + 1:]
    end = chunk.rfind(b"\n") + 1                        # keep a half-written last line for the next run
    offsets[name] = {"ino": st.st_ino, "pos": pos + end}
    rows = []
    for raw in chunk[:end].splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows, skipped


def active_pools() -> dict[str, str]:
    try:
        slots = json.loads(STATUS.read_text()).get("slots", {})
        return {s.get("active_pool"): name for name, s in slots.items() if isinstance(s, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


# ---------- structured fields only: nothing free-form from the logs reaches mail or events ----------
def word(value) -> str:
    """A short lowercase identifier (trigger / level / action name), else "?"."""
    return value if isinstance(value, str) and WORD.fullmatch(value) else "?"


def chain_id(value) -> str:
    return value if isinstance(value, str) and value in CHAIN_ZH else "unknown"


def soft_pool_drop_key(row: dict, trigger: str) -> str | None:
    """Opaque per-pool episode key; source pool text never reaches output."""
    pool = row.get("pool")
    if not isinstance(pool, str) or not pool or len(pool) > 256:
        return None
    digest = hashlib.sha256(pool.encode()).hexdigest()[:16]
    return f"soft_pool_drop:{trigger}:{digest}"


def seconds(value) -> float | None:
    """Only finite structured numbers; never coerce arbitrary log text or booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) and value >= 0 else None
    except (OverflowError, ValueError):
        return None


def error_class(text) -> str:
    """The exception class at the start of a runner error ("SendRefused: …" → "SendRefused"), else "Error"."""
    m = re.match(r"([A-Z][A-Za-z]{1,39}):", text) if isinstance(text, str) else None
    return m.group(1) if m else "Error"


def num(value, kind: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    return f"{value * 100:.2f}%" if kind == "pct" else f"${value:,.2f}"


def iso(row) -> str:
    v = row.get("iso")
    return v if isinstance(v, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", v) else "时间未知"


def measure(row) -> str:
    """Trigger value vs threshold: USD for slot / ledger lines, a percentage otherwise."""
    trig = word(row.get("trigger"))
    kind = "usd" if trig in ("slot_line", "usd_stop") else "pct"
    return f"{trig}：{num(row.get('value'), kind)}（线 {num(row.get('threshold'), kind)}）"


def exit_reason(why) -> str:
    why = why if isinstance(why, str) else ""
    if why == "halted":
        return "全局停机"
    if why.startswith("pool switch"):
        return "主槽换池"
    if "paper exit" in why or why == "exit":
        return "纸面主槽撤出"
    return "其他原因"


def classify(source: str, row: dict, active: dict[str, str]):
    """(severity, key, title, detail, actions) or None."""
    kind = row.get("kind")
    when = iso(row)
    if source == "paper":
        level = word(row.get("level"))
        chain = chain_id(row.get("chain"))
        label = CHAIN_ZH.get(chain, "一条链")
        if kind == "rpc_error_burst":
            return ("notice", None, f"{label} 数据源连续出错", f"{when} 一轮读取多次失败。", [])
        if kind == "feed_stale" or (kind == "kill_event" and row.get("trigger") == "feed_stale_s"
                                    and level == "freeze" and not row.get("pool")):
            if kind == "kill_event" and row.get("chain") is None:
                detail = row.get("detail")
                # Legacy chain-level kills have no chain field. Map only exact allowlisted prefixes;
                # never copy any detail text into the event or mail.
                chain = next((name for name in CHAIN_ZH
                              if isinstance(detail, str) and detail.startswith(name + ":")), "unknown")
                label = CHAIN_ZH.get(chain, "一条链")
            return ("notice", None, f"{label} 数据源中断，常规操作暂停", f"{when} 链上数据暂时不新鲜。", [])
        if kind == "feed_recovered":
            return None  # a recovery hint; health() must confirm 10 minutes of valid healthy samples
        if kind == "kill_event" and level == "none":
            trig = word(row.get("trigger"))
            title = SOFT_POOL_DROP_TITLES.get(trig)
            detail = row.get("detail")
            key = soft_pool_drop_key(row, trig) if title else None
            # The marker is intentional. A legacy hard-kill clear has
            # "CLEARED: <trigger>" and must not be reclassified as an R1 notice.
            if key and isinstance(detail, str) and detail.startswith(f"ALERT: pool_drop_soft {trig};"):
                return ("notice_now", key, title,
                        f"{when} 此项提醒暂停该池换进；本提醒本身不触发撤出或限制重铺，其他风控仍照常生效。", [], "start")
            if key and detail == f"CLEARED: ALERT: pool_drop_soft {trig}":
                return ("notice_now", key, title.replace("暂停换进", "此项已解除"),
                        f"{when} 此项提醒已解除，其他换进限制仍以风控状态为准。", [], "clear")
        if kind == "kill_event" and str(row.get("detail", "")).startswith("CLEARED"):
            # A clear / owner confirmation ends an episode: report it as good news and unmute that key, so a new
            # breach right after the confirmation mails at once .
            trig = word(row.get("trigger"))
            key = {"portfolio_drawdown_alert": "portfolio_drawdown_alert", "portfolio_drawdown_halt": "halt_all"}.get(trig)
            if key is None:
                return None
            title = "组合回撤提醒已确认，提醒解除" if key == "portfolio_drawdown_alert" else "全局停机已解除"
            return ("cleared", key, title, f"{when} 已解除。", [])
        if kind == "halt_all" or (kind == "kill_event" and level == "halt_all"):
            what = measure(row) if kind == "kill_event" else "停机生效"
            return ("urgent", "halt_all", "全局停机：所有纸面槽撤出，真钱会跟着撤出",
                    f"{when} {what}。放行前不会重新开仓。", ["reset_halt"])
        if kind == "kill_event" and "owner resume required" in str(row.get("detail", "")):
            slot = word(row.get("pool"))
            return ("urgent", f"held:{slot}", f"{SLOT_ZH.get(slot, '一个槽')}停住，等你放行", f"{when} {measure(row)}",
                    [f"resume_slot:{slot}"])
        if kind == "kill_event" and word(row.get("trigger")) in ("live_slot_drawdown_exit", "portfolio_drawdown_alert"):
            trig = word(row.get("trigger"))
            title = "真钱跟随槽回撤止损：撤出并停住，等你放行" if trig == "live_slot_drawdown_exit" else "组合回撤提醒：不加仓，等你确认"
            return ("urgent", trig, title, f"{when} {measure(row)}", ["owner_review"])
        if kind == "kill_event" and level in ("exit_slot", "no_remint", "freeze") and row.get("pool") in active:
            slot = active[row.get("pool")]
            return ("notice", None, f"{SLOT_ZH.get(slot, slot)}在用的池触发风控：{LEVEL_ZH[level]}", f"{when} {measure(row)}", [])
        if kind == "runner_stop":
            return ("notice", None, "纸面 runner 停止过", f"{when}（supervisor 会自动拉起）", [])
        return None
    if kind == "live_exit":
        return ("urgent", f"live_exit:{row.get('ts')}", "真钱已全部撤出",
                f"{when} 原因：{exit_reason(row.get('why'))}。资金留在钱包里，等主槽下次开仓时再跟随进场。", [])
    if kind == "live_error":
        cls = error_class(row.get("error") or row.get("why"))
        action = word(row.get("action")) if row.get("action") is not None else "?"
        sent = isinstance(row.get("broadcasts"), int) and not isinstance(row.get("broadcasts"), bool) and row["broadcasts"] > 0
        paused = row.get("paused") is True
        key = f"live_error:{cls}:{action}:{'sent' if sent else 'unsent'}:{'paused' if paused else 'running'}"
        detail = (f"{when} 动作 {action}，错误类型 {cls}；"
                  + ("已有交易发出后失败，需要核对链上状态；" if sent else "没有交易发出；")
                  + ("跟随已暂停。" if paused else "跟随仍在运行，会重试。"))
        return ("urgent", key, "真钱跟随出错" + ("（已暂停）" if paused else ""), detail, ["owner_review"])
    if kind == "live_paused":
        inflight = "in flight" in str(row.get("why", ""))
        return ("urgent", f"live_paused:{'inflight' if inflight else 'other'}", "真钱跟随已暂停",
                f"{when} " + ("跟随程序停止时有一笔操作在途，需要核对后恢复。" if inflight else "需要核对后恢复。"), ["owner_review"])
    if kind in ("live_open", "live_rebalance"):
        return ("notice", None, "真钱开仓" if kind == "live_open" else "真钱重铺", f"{when}", [])
    return None


def health(state: dict | None = None) -> list[tuple]:
    """Three-state health: unknown cannot clear an episode; only 600s of explicit health can."""
    state = state if state is not None else {}
    t, out = now(), []
    active = state.setdefault("health_active", {})
    unknown = state.setdefault("health_unknown_since", {})
    healthy = state.setdefault("health_good_since", {})

    def condition(key, mode, title, detail, recovered, unknown_title):
        had_alarm = bool(active.get(key) or key in state.get("muted", {}))
        if mode == "healthy":
            if not had_alarm and key not in unknown:
                healthy.pop(key, None)
                return
            since = healthy.setdefault(key, t)
            if t < since:
                healthy[key] = t
                return
            if t - since >= RECOVER_S:
                active.pop(key, None)
                healthy.pop(key, None)
                unknown.pop(key, None)
                if had_alarm:
                    out.append(("cleared", key, recovered, "已连续 10 分钟确认状态正常。", []))
            return
        healthy.pop(key, None)
        if mode == "unknown":
            since = unknown.setdefault(key, t)
            if t < since:
                since = unknown[key] = t
            elapsed = t - since
            if not had_alarm and elapsed < UNKNOWN_S:
                return
            title, detail = unknown_title, f"已连续 {elapsed / 60:.1f} 分钟无法确认进度；原有提醒继续保留。"
        else:
            unknown.pop(key, None)
        active[key] = True
        out.append(("urgent", key, title, detail, ["owner_review"]))

    for name, pattern in PROCS.items():
        alive = subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0
        if not alive:
            out.append(("urgent", f"down:{name}", f"{'纸面 runner' if name == 'runner' else '真钱跟随程序'}没有在运行",
                        "进程不存在；launchd 通常会自动拉起，几分钟后仍未恢复需要 operator 处理。", ["owner_review"]))
    read_failed = False
    try:
        status = json.loads(STATUS.read_text())
        if not isinstance(status, dict):
            raise ValueError("invalid status")
    except (OSError, ValueError, TypeError):
        status = {}
        read_failed = True
    generated = seconds(status.get("generated_at"))
    age = t - generated if generated is not None else None
    publishing = age is not None and 0 <= age <= STALE_S
    mode = "bad" if read_failed else "unknown" if age is None or age < 0 else "bad" if age > STALE_S else "healthy"
    condition("stale_status", mode, "读不到纸面状态文件" if read_failed else "纸面状态超过 15 分钟没有更新",
              "状态文件缺失或损坏。" if read_failed else f"最后更新于 {age / 60:.1f} 分钟前。" if age is not None else "发布时间不可用。",
              "纸面状态发布已恢复", "无法确认纸面状态发布时间")
    engine = status.get("engine")
    engine_ts = seconds(engine.get("ts")) if isinstance(engine, dict) else None
    lag = generated - engine_ts if generated is not None and engine_ts is not None else None
    valid_engine = (lag is not None and lag >= 0 and age is not None and age >= 0 and engine_ts <= t)
    engine_mode = "bad" if valid_engine and lag >= ENGINE_LAG_S else "healthy" if valid_engine and publishing else "unknown"
    condition("engine_lag", engine_mode, "纸面引擎停住了：真钱仓位暂时没有风控在盯",
              f"引擎落后状态发布时间 {lag / 60:.1f} 分钟。" if lag is not None else "引擎时间不可用。",
              "纸面引擎已恢复，风控评估继续", "无法确认纸面引擎进度")

    feeds = status.get("feeds")
    grouped = {}
    seen = set(state.setdefault("feed_chains", []))
    seen.update(k.split(":", 1)[1] for k in active if k.startswith("feed_down:"))
    rank = {"healthy": 0, "unknown": 1, "bad": 2}
    if isinstance(feeds, dict):
        for name, feed in feeds.items():
            chain = chain_id(name)
            seen.add(chain)
            feed = feed if isinstance(feed, dict) else {}
            poll_age = seconds(feed.get("last_poll_ok_age_s"))
            stale = feed.get("stale")
            errors = feed.get("errors")
            consecutive = errors.get("consecutive") if isinstance(errors, dict) else None
            if stale is True or (poll_age is not None and poll_age > FEED_DOWN_S):
                mode = "bad"
            elif (publishing and stale is False and poll_age is not None
                  and type(consecutive) is int and consecutive >= 0):
                mode = "healthy"
            else:
                mode = "unknown"
            if rank[mode] > rank.get(grouped.get(chain), -1):
                grouped[chain] = mode
    state["feed_chains"] = sorted(seen)
    for chain in sorted(seen):
        label = CHAIN_ZH.get(chain, "一条链")
        condition(f"feed_down:{chain}", grouped.get(chain, "unknown"), f"{label} 数据源中断",
                  "数据源已标记中断，或成功读取已超过 30 分钟；风控评估可能受影响。",
                  f"{label} 数据源已恢复", f"{label} 数据源进度无法确认")
    try:
        live = json.loads(LIVE_STATUS.read_text())
        live_ts = seconds(live.get("ts")) if isinstance(live, dict) else None
    except (OSError, ValueError, TypeError):
        live_ts = None
    live_age = t - live_ts if live_ts is not None else None
    live_mode = "unknown" if live_age is None or live_age < 0 else "bad" if live_age > LIVE_STALE_S else "healthy"
    condition("stale_live", live_mode, "真钱跟随状态超过 30 分钟没有更新",
              f"最后更新于 {live_age / 60:.1f} 分钟前；需要核对跟随程序。" if live_age is not None else "跟随时间不可用。",
              "真钱跟随状态已恢复更新", "无法确认真钱跟随进度")
    return out


def rpc_burst(row: dict, state: dict, t: int):
    """Persist a rolling hour across one-shot invocations; retain only the three most recent timestamps."""
    chain = chain_id(row.get("chain"))
    windows = state.setdefault("rpc_bursts", {})
    if row.get("kind") == "feed_recovered":
        state.setdefault("health_active", {})[f"feed_down:{chain}"] = True
        return None
    if row.get("kind") != "rpc_error_burst":
        return None
    ts = seconds(row.get("ts"))
    if ts is None or not t - RPC_WINDOW_S <= ts <= t:
        return None  # delayed log history cannot establish a current outage
    state.setdefault("health_good_since", {}).pop(f"feed_down:{chain}", None)
    window = sorted(windows.get(chain, []) + [ts])[-RPC_BURST_COUNT:]
    windows[chain] = window
    if len(window) < RPC_BURST_COUNT:
        return None
    label = CHAIN_ZH.get(chain, "一条链")
    return ("urgent", f"rpc_burst:{chain}", f"{label} 数据源持续出错",
            f"{iso(row)} 最近 1 小时内已有至少 3 轮读取连续失败；需要核对数据源和风控评估。", ["owner_review"])


def money_line() -> str:
    parts = []
    try:
        ev = json.loads(LIVE_STATUS.read_text()).get("eval", {})
        if isinstance(ev.get("equity"), (int, float)):
            pnl = ev.get("pnl_usd") or 0.0
            parts.append(f"真钱：${ev['equity']:.2f}（至今 {pnl:+.2f} 美元，{pnl / 90 * 100:+.2f}%，本金 $90）")
    except (OSError, ValueError, AttributeError):
        pass
    try:
        pf = json.loads(STATUS.read_text())["lifetime"]["k1000"]["portfolio"]
        parts.append(f"纸面（标准规模）：本金 ${pf['principal_usd']:,.2f}，现在 ${pf['equity_usd']:,.2f}"
                     f"（{pf['pnl_usd']:+,.2f} 美元，{pf['pnl_pct']:+.2f}%）")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "\n".join(parts)


def token() -> str:
    env_tok = os.environ.get("LPBOT_NOTIFY_TOKEN", "").strip()
    if env_tok:
        return env_tok
    if sys.platform != "darwin":
        return ""
    try:
        return subprocess.run(["security", "find-generic-password", "-s", "lpbot-notify", "-a", "lpbot", "-w"],
                              capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _send_webhook(url: str, subject: str, text: str) -> bool:
    body = json.dumps({"subject": subject, "text": text}, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "lpbot-notify/1.0"}
    tok = token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    try:
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            if not raw:
                return 200 <= resp.status < 300
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and "ok" in parsed:
                    return parsed.get("ok") is True
            except ValueError:
                pass
            return 200 <= resp.status < 300
    except Exception:
        return False


def _send_telegram(bot_token: str, chat_id: str, subject: str, text: str) -> bool:
    msg = f"{subject}\n\n{text}"[:4000]
    body = json.dumps({"chat_id": chat_id, "text": msg}, ensure_ascii=False).encode()
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "lpbot-notify/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read()).get("ok") is True
    except Exception:
        return False


def send(subject: str, text: str) -> bool:
    url = URL.strip()
    tg_token = os.environ.get("LPBOT_TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.environ.get("LPBOT_TELEGRAM_CHAT_ID", "").strip()
    if not url and not (tg_token and tg_chat):
        return True  # local events.jsonl-only mode when no remote channel is configured
    ok = True
    if url:
        ok = _send_webhook(url, subject, text) and ok
    if tg_token and tg_chat:
        ok = _send_telegram(tg_token, tg_chat, subject, text) and ok
    return ok


def mac_notify(state: dict, title: str) -> None:
    if sys.platform != "darwin":
        return
    if now() - state.get("last_mac", 0) < NOTIFY_EVERY_S:
        return
    state["last_mac"] = now()
    script = f'display notification "{title.replace(chr(34), "")[:120]}" with title "lpbot 通知发送失败"'
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True)
    except FileNotFoundError:
        pass


def entry(e: dict) -> str:
    lines = [f"■ {e['title']}", f"  {e['detail']}"]
    if e.get("repeats"):
        lines.append(f"  （同类事件此前 6 小时内又出现 {e['repeats']} 次，未逐条发信）")
    if any(a == "reset_halt" or a.startswith("resume_slot") for a in e["actions"]):
        lines.append(f"  需要你决定是否放行。{RELEASE}")
    return "\n".join(lines) + "\n"


def batches(events: list[dict]) -> list[list[dict]]:
    out, cur, size = [], [], 0
    for e in events:
        n = len(entry(e))
        if cur and size + n > MAX_MAIL:
            out.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += n
    if cur:
        out.append(cur)
    return out


def compose(events: list[dict], header: str, batch_id: str, dropped: int) -> str:
    lines = [header, ""]
    if dropped:
        lines += [f"⚠ 发信失败期间积压过多，另有 {dropped} 条较早的事件没能发出（见本机 events.jsonl）。", ""]
    lines += [entry(e) for e in events]
    money = money_line()
    if money:
        lines += ["现在的钱：", money, ""]
    lines += [f"看板：{DASHBOARD}", f"（本机通知器自动发出；时间为 UTC；批次 {batch_id}，重复收到同一批次可忽略。）"]
    return "\n".join(lines)


def deliver(state: dict, queue: str, subject_for, header: str, *, one_per_batch: bool = False) -> None:
    """Send the queue batch by batch. A batch is fixed (events + id) once first tried, so a retry after a lost
    response resends exactly the same mail with the same batch id; new events wait for later batches."""
    flight_key = f"inflight_{queue}"
    while state.get(flight_key) or state.get(queue):
        if now() < state.get("retry_at", 0):
            return
        flight = state.get(flight_key)
        if not flight:
            pending = state.get(queue, [])
            batch = [pending[0]] if one_per_batch else batches(pending)[0]
            flight = {"events": batch, "dropped": state.get("dropped", 0),
                      "id": hashlib.sha256("|".join(e["id"] for e in batch).encode()).hexdigest()[:10]}
            state[flight_key], state[queue], state["dropped"] = flight, pending[len(batch):], 0
            save_state(state)   # persist the fixed batch before the first send 
        batch = flight["events"]
        if send(subject_for(batch), compose(batch, header, flight["id"], flight["dropped"])):
            state[flight_key], state["fails"] = None, 0
        else:
            state["fails"] = state.get("fails", 0) + 1
            state["retry_at"] = now() + min(BACKOFF_MAX_S, 60 * 2 ** (state["fails"] - 1))
            mac_notify(state, subject_for(batch))
            return


def enqueue(state: dict, queue: str, e: dict) -> None:
    q = state.setdefault(queue, [])
    q.append(e)
    if len(q) > MAX_QUEUE:
        state["dropped"] = state.get("dropped", 0) + len(q) - MAX_QUEUE
        del q[:len(q) - MAX_QUEUE]


def main() -> int:
    state = load_state()
    t = now()
    state.setdefault("last_digest", t)                 # the first digest waits a full DIGEST_S
    windows = state.setdefault("rpc_bursts", {})
    for chain in list(windows):
        windows[chain] = [ts for ts in windows[chain] if t - RPC_WINDOW_S <= ts <= t]
        if not windows[chain]:
            del windows[chain]
    active = active_pools()
    fresh: list[dict] = []
    for name, path in SOURCES.items():
        rows, skipped = read_new(name, path, state)
        for row in rows:
            c = classify(name, row, active)
            if name == "paper":
                c = rpc_burst(row, state, t) or c
            if c:
                ts = row.get("ts") if isinstance(row.get("ts"), int) else t
                ets = seconds(row.get("engine_ts")) if name == "paper" else None
                stale_replay = ets is not None and t - ets > REPLAY_STALE_S
                detail = c[3]
                if stale_replay and c[0] == "urgent":
                    et_iso = datetime.fromtimestamp(int(ets), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    detail = f"实际发生于 {et_iso}（历史重放追认）；{detail}"
                fresh.append({"severity": c[0], "key": c[1], "title": c[2], "detail": detail, "actions": c[4],
                              "source": name, "kind": word(row.get("kind")), "ts": ts,
                              "episode_phase": c[5] if len(c) > 5 else None,
                              **({"stale_replay": True} if stale_replay else {})})
        if skipped:
            fresh.append({"severity": "urgent", "key": f"overlong:{name}", "title": "日志里有一行过长，已跳过",
                          "detail": f"{'纸面' if name == 'paper' else '真钱'}日志出现超过 2 MiB 的一行；跳过后继续读后面的事件。",
                          "actions": ["owner_review"], "source": name, "kind": "overlong", "ts": t})
    for c in health(state):
        fresh.append({"severity": c[0], "key": c[1], "title": c[2], "detail": c[3], "actions": c[4],
                      "source": "health", "kind": "health", "ts": t})
    muted = state.setdefault("muted", {})
    soft_episodes = state.setdefault("soft_pool_drop_episodes", {})
    EVENTS.parent.mkdir(parents=True, exist_ok=True)
    with EVENTS.open("a") as fh:
        for e in fresh:
            e["id"] = f"{e['source']}:{e['kind']}:{e['ts']}:{e['key'] or ''}"
            if e["severity"] == "cleared":
                muted.pop(e["key"], None)
                if e["key"].startswith("feed_down:"):
                    muted.pop(e["key"].replace("feed_down:", "rpc_burst:", 1), None)
                    state["rpc_bursts"].pop(e["key"].split(":", 1)[1], None)
                e["severity"], e["key"] = "notice", None
            elif e["severity"] == "urgent" and e["key"]:
                m = muted.get(e["key"])
                if m and t - m["at"] < MUTE_S:
                    m["repeats"] = m.get("repeats", 0) + 1
                    e["muted"] = True
                else:
                    e["repeats"] = m.get("repeats", 0) if m else 0
                    muted[e["key"]] = {"at": t, "repeats": 0}
            elif e["severity"] == "notice_now":
                phase, old = e.get("episode_phase"), soft_episodes.get(e["key"])
                accepted = ((phase == "start" and old != "active")
                            or (phase == "clear" and old == "active"))
                if accepted:
                    soft_episodes[e["key"]] = "active" if phase == "start" else "cleared"
                else:
                    e["muted"] = True
            if e.get("stale_replay") and e["severity"] != "urgent":
                e["muted"] = True
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
            if not e.get("muted"):
                queue = ("pending_urgent" if e["severity"] == "urgent" else
                         "pending_notice_now" if e["severity"] == "notice_now" else "pending_notice")
                enqueue(state, queue, e)
    for key in [k for k, m in muted.items() if t - m["at"] >= 7 * 86400]:
        del muted[key]
    deliver(state, "pending_urgent",
            lambda b: ("【紧急】LP：" + "；".join(dict.fromkeys(e["title"] for e in b)))[:150], "发生了需要你知道的事：")
    deliver(state, "pending_notice_now", lambda b: "LP 提醒：换进限制更新", "发生了需要你知道的提醒：", one_per_batch=True)
    if (state.get("pending_notice") or state.get("inflight_pending_notice")) and t - state.get("last_digest", 0) >= DIGEST_S:
        deliver(state, "pending_notice", lambda b: f"LP 汇总：{len(b)} 条一般提醒", "过去一段时间的一般提醒：")
        if not state.get("pending_notice") and not state.get("inflight_pending_notice"):
            state["last_digest"] = t
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
