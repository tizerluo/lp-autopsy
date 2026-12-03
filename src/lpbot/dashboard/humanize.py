"""Plain-language wording for raw runner events as message trees (dashboard/messages.py); pure functions, no file access.

Each translated field comes twice: the Chinese text (legacy `title` / `body` / `label` / `plain`) and its message tree
under `t`, which the browser renders in the viewer's language.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from .messages import finite, msg, named, section, text

SLOT_NAMES = section("slot")
KINDS = section("kind")
TRIGGERS = section("trigger")
LEVELS = section("level")
# What each level means for the money, in the owner's words.
OUTCOMES = section("outcome")
LEVEL_SEVERITY = {"none": "info", "freeze": "warn", "no_remint": "warn", "exit_slot": "danger", "halt_all": "danger"}
ACTIONS = section("action")
SWITCH_REASONS = section("switch")
OWNER_ACTIONS = section("owner")
# lpbot risk/killswitch.py HOLD_TRIGGERS: these exits also hold the pool until the owner releases it (cooldown applies).
HOLD_TRIGGERS = {"token_paused", "token_frozen", "token_blacklisted", "token_implementation_changed", "sell_tax_max",
                 "top10_holder_jump_pp_1h"}
# A backup pool (neither a slot's active pool nor the live pool when the event fired) only leaves the candidate list.
BACKUP_OUTCOMES = section("backup")


def iso_time(ts):
    """Times inside alert text are returned as ISO (UTC) and formatted by the browser in the device time zone."""
    try:
        return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def until_ts(detail):
    match = re.search(r"until ts (\d{9,11})", detail or "")
    return int(match.group(1)) if match else None


# Chains lpbot runs on (config/chains.yaml). A chain name from the runner is shown only when it is one of these;
# anything else reads「链上数据」, so a raw string never reaches the page.
CHAINS = ("bsc", "robinhood")
# Chain-scoped triggers (killswitch.py _eval_ops: key chain:<chain>, level FREEZE, detail "<chain>: …").
CHAIN_TRIGGERS = {"feed_stale_s", "feed_stale", "rpc_price_disagreement", "gas_spike_x", "gas_spike"}


# Runner text (error / detail / reason / why) never reaches the API. An error's type may: the class name before the
# colon of "ValueError: …" (lpbot step_error / live_book_error), and only when it looks like one.
ERROR_TYPE = re.compile(r"[A-Z][A-Za-z]{1,39}")
STOP_REASONS = {"signal/stop": "alert.stop_signal", "deadline": "alert.stop_deadline"}  # lpbot ops/runner.py runner_stop
WEEK = re.compile(r"\d{4}-W\d{2}")  # runner.week_label


def error_body(raw):
    name = raw.split(":", 1)[0].strip() if isinstance(raw, str) and ":" in raw else ""
    return msg("alert.error_type", type=name) if ERROR_TYPE.fullmatch(name) else msg("alert.see_log")


def known_chain(raw):
    return raw if isinstance(raw, str) and raw in CHAINS else None


def detail_chain(detail):
    return known_chain(detail.split(":", 1)[0].strip()) if ":" in (detail or "") else None


def chain_name(raw):
    chain = known_chain(raw)
    return msg(f"chain.{chain}") if chain else msg("word.chain_data")


def subject(pool, pair, trigger="", detail=""):
    if pool in SLOT_NAMES:
        return msg(f"slot.{pool}")
    if pool is None and trigger in CHAIN_TRIGGERS:
        # Only the pools on that chain are frozen: name the chain, never "all slots".
        chain = detail_chain(detail)
        return msg("word.chain_of", chain=msg(f"chain.{chain}")) if chain else msg("word.chain_data")
    return pair or (msg("word.global") if pool is None else pool)


def trigger_name(trigger, default=True):
    """The trigger's name; an unknown id reads「风控」(the runner's id is not shown), an empty one too (or nothing when
    default is False)."""
    return named("trigger", trigger, msg("word.risk") if trigger or default else "")


def kill_body(trigger, value, threshold, detail):
    v, t = value, threshold
    if trigger in ("drop_24h", "drop_from_7d_high", "tvl_drop_24h", "liquidity_drop", "usd_stop", "slot_line"):
        return msg(f"kill.{trigger}", v=v, t=t)
    if trigger == "exit_quote_bps_no_remint" and finite(v):
        # bps from the runner, shown as a percentage of the position.
        return msg("kill.exit_quote", v=v, t=t) if finite(t) else msg("kill.alert_other")
    if trigger == "exit_quote_bps_exit_after_s":
        return msg("kill.exit_after", v=v)
    if trigger == "portfolio_week_loss_satellite_stop":
        # {until} is filled in by the browser from times.until (see times_of); no time zone is fixed here.
        until = until_ts(detail) and iso_time(until_ts(detail))
        return msg("kill.week_loss_until" if until else "kill.week_loss", v=v, t=t)
    if trigger == "portfolio_drawdown_halt":
        return msg("kill.drawdown_halt", v=v, t=t)
    if trigger == "live_slot_drawdown_exit":
        return msg("kill.live_slot_drawdown", v=v, t=t)
    if trigger == "portfolio_drawdown_alert":
        return msg("kill.drawdown_alert", v=v, t=t)
    if trigger == "stable_depeg_alert":
        return msg("kill.depeg_alert", v=v, t=t)
    if trigger == "anchor_deviation":
        # lpbot: "ALERT: sister-pool deviation > 2.0% for 1800s" (how long the gap has stayed over the line).
        run = re.search(r"\bfor (\d+)s\b", detail or "")
        return msg("kill.anchor_for", v=v, t=t, s=int(run.group(1))) if run else msg("kill.anchor", v=v, t=t)
    if trigger in ("feed_stale_s", "feed_stale"):
        chain = detail_chain(detail)
        return msg("kill.feed_stale", chain=msg(f"chain.{chain}"), v=v, t=t) if chain else msg("kill.feed_stale_any", v=v, t=t)
    if trigger in ("gas_spike_x", "gas_spike") and finite(v):
        return msg("kill.gas_line" if finite(t) else "kill.gas", v=v, t=t)
    # Token status flags (value 1.0, no line): the body says which flag, never the runner's detail or an address.
    if trigger in ("token_paused", "token_frozen", "token_blacklisted", "token_implementation_changed"):
        return msg(f"kill.{trigger}")
    if trigger == "sell_tax_max":
        return msg("kill.sell_tax", v=v, t=t)
    if trigger == "top10_holder_jump_pp_1h":
        # Percentage points: the largest minus the smallest top-10 share within the last hour (up or down).
        return msg("kill.top10", v=v, t=t)
    if trigger == "rpc_price_disagreement":
        return msg("kill.rpc_disagree", v=v, t=t)
    if trigger == "stable_depeg_exit":
        return msg("kill.depeg_exit", v=v, t=t)
    # Any trigger without wording of its own (or with unusable numbers): never the runner's raw text.
    return msg("kill.alert_other")


def times_of(row):
    """ISO values for the {placeholders} a body may contain."""
    detail = row.get("detail") if isinstance(row.get("detail"), str) else ""
    end = until_ts(detail)
    return {"until": iso_time(end)} if end and iso_time(end) else {}


def describe(row, names, role=None):
    """Return {category, severity, title, body, t: {title, body}} for one alerts.log object.

    role is "active" (a slot's active pool or the live pool at event time), "backup" (any other pool) or None (unknown
    or not pool-specific); backup-pool risk events are downgraded so they do not crowd out the ones that move money.
    """
    category, severity, title, body = wording(row, names, role)
    return {"category": category, "severity": severity, "title": text(title), "body": text(body),
            "t": {"title": title, "body": body}}


def wording(row, names, role):
    kind = row.get("kind") if isinstance(row.get("kind"), str) else ""
    pool = row.get("pool") if isinstance(row.get("pool"), str) else None
    pair = names.get(pool, pool) if pool else None
    text_of = lambda key: row.get(key) if isinstance(row.get(key), str) else ""  # noqa: E731
    if kind == "kill_event":
        trigger, level = text_of("trigger"), text_of("level")
        name = subject(pool, pair, trigger, text_of("detail"))
        if level == "none":
            # lpbot writes alert-only events at level NONE with an "ALERT:" detail (stable_depeg_alert,
            # portfolio_drawdown_alert); they are cautions, not "cleared". "CLEARED…" (or anything else) is a clearing.
            detail = text_of("detail")
            if detail.startswith("ALERT:"):
                body = kill_body(trigger, row.get("value"), row.get("threshold"), detail)
                return "risk", "warn", msg("alert.kill_title", name=name, trigger=trigger_name(trigger)), body
            if trigger == "portfolio_drawdown_alert" and detail.startswith("CLEARED"):
                return "risk", "info", msg("alert.drawdown_cleared_title", name=name), msg("alert.drawdown_cleared_body")
        # The live-slot stop names a logical slot, never a pool, so it is never a backup-pool event.
        if role == "backup" and level in BACKUP_OUTCOMES and trigger != "live_slot_drawdown_exit":
            body = kill_body(trigger, row.get("value"), row.get("threshold"), text_of("detail"))
            return ("risk", "notice", msg("alert.backup_title", name=name, trigger=trigger_name(trigger)),
                    msg("alert.with_outcome", body=body, outcome=msg(f"backup.{level}")))
        if level == "none":
            return ("risk", LEVEL_SEVERITY["none"], msg("alert.cleared_title", name=name, trigger=trigger_name(trigger, default=False)),
                    msg("alert.cleared_body"))
        title = msg("alert.kill_title", name=name, trigger=trigger_name(trigger))
        body = kill_body(trigger, row.get("value"), row.get("threshold"), text_of("detail"))
        # The live-slot stop's body already says what happened to the slot and real money.
        outcome = (None if trigger == "live_slot_drawdown_exit"
                   else msg("kill.held_outcome") if trigger in HOLD_TRIGGERS and level == "exit_slot"
                   else named("outcome", level, level))
        return ("risk", LEVEL_SEVERITY.get(level, "warn"), title,
                msg("alert.with_outcome", body=body, outcome=outcome) if outcome else body)
    if kind == "slot_switch":
        slot = named("slot", text_of("slot"), text_of("slot") or msg("word.slot"))
        prev = text_of("prev")
        reason = text_of("reason")
        return ("pool", "notice", msg("alert.switch_title", slot=slot, prev=names.get(prev, prev) or msg("word.empty"),
                                      pair=pair or msg("word.empty")),
                msg("alert.switch_reason", reason=named("switch", reason, msg("alert.see_log"))) if reason else "")
    if kind in ("pool_added", "universe_register"):
        slot = named("slot", text_of("slot"), text_of("slot"))
        label = text_of("name") or pair or ""
        return ("pool", "info", msg("alert.new_candidate" if kind == "universe_register" else "alert.tracking", label=label),
                msg("alert.candidate_of", slot=slot) if slot else "")
    if kind == "pool_retired":
        hours = row.get("window_h")
        return ("pool", "info", msg("alert.retired", pair=pair or ""),
                msg("alert.retired_window", h=hours) if finite(hours) else msg("alert.retired_plain"))
    if kind == "universe_scan":
        return ("system", "info", msg("alert.scan_title"),
                msg("alert.scan", rows=row.get("rows"), candidates=row.get("candidates"), added=row.get("added")))
    if kind == "owner_action":
        action = named("owner", text_of("action"), msg("word.action"))
        target = text_of("target")
        target = named("slot", target, names.get(target, target))
        # lpbot writes applied / rejected; the note is the owner's own words from the request (shown as written).
        outcome = named("owner_result", text_of("outcome"), msg("alert.see_log")) if text_of("outcome") else ""
        note = text_of("note")
        title = (msg("alert.owner_title", action=action, target=target) if not isinstance(target, str) or target.strip()
                 else msg("alert.owner_title_bare", action=action))
        body = (msg("alert.owner_result_note", outcome=outcome, note=note) if outcome and note
                else msg("alert.owner_result", outcome=outcome) if outcome else note)
        return "owner", "notice", title, body
    if kind == "halt_all":
        return "risk", "danger", msg("alert.halt_title"), msg("alert.halt_body")
    if kind == "feed_stale":
        return ("system", "warn", msg("alert.feed_down", chain=chain_name(row.get("chain"))),
                msg("alert.feed_down_body", age=row.get("age_s")))
    if kind == "feed_recovered":
        return "system", "info", msg("alert.feed_up", chain=chain_name(row.get("chain"))), ""
    if kind.startswith("live_"):
        # The follower's rows can carry tx hashes and raw errors: only the error type and the daily figures are shown.
        severity = "danger" if "error" in kind else "info"
        body = (error_body(row.get("error")) if kind in ("live_error", "live_book_error")
                else msg("alert.live_daily_body", pnl=row.get("pnl_usd"), dev=row.get("deviation_usd")) if kind == "live_daily"
                else msg("alert.see_log"))
        return "live", severity, named("alert", kind, msg("alert.live_other")), body
    reason = row.get("reason")
    system = {"runner_start": ("info", ""),
              "runner_stop": ("info", msg(STOP_REASONS.get(reason, "alert.see_log")) if isinstance(reason, str) else ""),
              "config_changed": ("info", msg("alert.config_changed_body")),
              "weekly_report": ("info", text_of("week") if WEEK.fullmatch(text_of("week")) else ""),
              "replay_unmatched": ("warn", msg("alert.replay_unmatched_body", n=row.get("unmatched"))),
              "coverage_extended": ("info", pair or ""),
              "step_error": ("warn", error_body(row.get("error"))),
              "rpc_error_burst": ("warn", chain_name(row.get("chain"))),
              "universe_error": ("warn", error_body(row.get("error"))),
              "universe_full": ("info", "")}
    if kind in system:
        severity, body = system[kind]
        return "system", severity, msg(f"alert.{kind}"), body
    return "system", "info", kind_name(kind), msg("alert.see_log")


def kind_name(kind):
    """A known event kind's name; any other kind is「未知事件」(the runner's kind string is not shown)."""
    return named("kind", kind, msg("kind._unknown"))


# A slot's last decision in plain words (lpbot strategy/daily_reset.py decide(), paper/engine.py, paper/management.py).
# A refused action keeps the strategy's reason ("out of range: remint") but did not happen, so the outcome comes first:
# "refused: <cause>" (management) and "<kind>_rejected" (ledger refusals on the legacy path, lpbot paper/ledger.py
# open_rejected / remint_rejected / reenter_rejected, written as the outcome by paper/engine.py).
REFUSALS = {"wait": "decision.refused_wait", "payback": "decision.refused_payback", "cap": "decision.refused_cap",
            "execution": "decision.refused_execution", "cash_restore": "decision.refused_cash_restore"}
REASONS = (("lazy hold", "decision.lazy_hold"), ("lazy remint", "decision.lazy_remint"),
           ("out of range", "decision.out_of_range"), ("strict arm", "decision.strict"), ("no position", "decision.open"),
           ("logical slot held for owner", "decision.slot_held"))


def decision_words(action, reason, outcome):
    """(label, plain) message trees; runner text never reaches the page (anything unmapped is "详情见日志")."""
    if outcome.endswith("_rejected"):
        return msg("action._refused"), msg("decision.rejected")
    if outcome.startswith("refused:"):
        cause = outcome.split(":", 1)[1].strip()
        return msg("action._refused"), msg(REFUSALS.get(cause, "decision.see_log"))
    label = named("action", action, msg("action._other") if action else "—")
    if not reason:
        return label, ""
    if reason.startswith("kill level"):
        level = reason.rsplit(" ", 1)[-1]
        return label, msg("decision.kill_level", level=msg(f"level.{level}")) if f"level.{level}" in LEVEL_KEYS else msg("decision.see_log")
    if reason.startswith("insufficient hourly samples"):
        return label, msg("decision.no_samples_open" if reason.endswith("cannot open") else "decision.no_samples_hold")
    return label, next((msg(key) for prefix, key in REASONS if reason.startswith(prefix)), msg("decision.see_log"))


LEVEL_KEYS = {f"level.{level}" for level in LEVELS}


def decision(raw):
    """Project a slot's last_decision to public, translated fields (None when absent)."""
    if not isinstance(raw, dict):
        return None
    action = raw.get("action") if isinstance(raw.get("action"), str) else ""
    reason = raw.get("reason") if isinstance(raw.get("reason"), str) else ""
    outcome = raw.get("outcome") if isinstance(raw.get("outcome"), str) else ""
    ts = raw.get("ts")
    when = None
    if finite(ts):
        try:
            when = datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            when = None
    label, plain = decision_words(action, reason, outcome)
    # UI-T13: the management rules check every 5 minutes but log a hold / refusal / block only when its signature
    # changes (lpbot paper/management.py:389-403), so `ts` is when this state BEGAN. Only rows written by the
    # management rules carry `trigger` (management.py:390-391); the legacy daily rule (stock slot) and the entry
    # restriction log every check (engine.py:1107, :1127-1137), so for them `ts` is the latest check.
    ongoing = "trigger" in raw and (action in ("hold", "blocked") or outcome.startswith("refused:"))
    return {"action": action, "label": text(label), "reason": reason, "plain": text(plain), "iso": when,
            "ongoing": ongoing, "t": {"label": label, "plain": plain}}
