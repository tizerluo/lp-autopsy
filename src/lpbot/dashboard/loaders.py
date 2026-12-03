"""File readers and explicit public projections; never import or invoke lpbot."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

from .humanize import LEVELS, SLOT_NAMES, TRIGGERS, decision, describe, kind_name, times_of, until_ts
from .messages import msg, section as names_of, text

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES_DIR = REPO_ROOT / "fixtures/dashboard"
DATA_DIR = REPO_ROOT / "fixtures/dashboard_data"
ROOT = REPO_ROOT
SCALES = ("k1000", "dust")
SLOTS = ("main", "satellite", "stock")
PORTFOLIO_FIELDS = ("net", "net_pct", "total", "total_pct", "fees", "costs", "hodl")
LIVE_FIELDS = ("equity", "net", "net_pct", "pnl_usd", "deviation_usd")
SLOT_FIELDS = ("wtd_net_pct", "wtd_net_usd", "wtd_fee_pct", "wtd_cost_pct", "wtd_hodl_pct")
POOL_FIELDS = ("net", "net_pct", "total_pct", "fee_pct", "cost_pct", "hodl_pct", "days")
SLOT_EXTRA_FIELDS = ("equity", "slot_equity", "wtd_fees_usd", "wtd_costs_usd")
POOL_EXTRA_FIELDS = ("fees", "costs", "equity_a", "fee_tier", "n_remint", "n_exit")
LIVE_EXTRA_FIELDS = ("fees_uncollected_usd", "gas_usd")
# Money since inception (lpbot P1-T7 `lifetime` and `portfolio_daily.jsonl`); every field optional, never inferred here.
LIFETIME_FIELDS = ("start_ts", "days", "principal_usd", "equity_usd", "pnl_usd", "pnl_pct", "fees_usd", "costs_usd", "net_usd", "hodl_usd")
DAILY_FIELDS = ("equity_usd", "principal_usd", "pnl_usd", "fees_usd", "costs_usd", "net_usd", "hodl_usd")
# The runner prints release commands for held slots / pools; only these exact shapes are passed through.
RELEASE_COMMAND = re.compile(r"python -m lpbot\.ops\.cli --state-dir [\w./'-]+ owner "
                             r"(resume-slot [\w'-]+|resume-pool [\w:'-]+|reset-halt) --note '<owner reason>'")
# P1-R1 risk layers (lpbot docs/risk-layers.md), in status.json owner_controls once risk_layers_since has passed.
DRAWDOWN_ALERT_FIELDS = ("drawdown", "peak_usd", "equity_usd", "threshold")
LIVE_RISK_FIELDS = ("peak_usd", "equity_usd", "drawdown", "threshold")
ARMS = ("primary", "k0.5", "k2", "strict")
# Is the system watching (UI-T10, after E30: a feed outage stalled the paper engine for ~23.7 h unnoticed).
# The engine's lag is measured against now, so a runner that stopped writing status.json counts too. Normally it is
# 100–400 s (engine ~100 s behind its own snapshot, snapshot every 300 s), so slow starts at 15 minutes to leave
# room for an uneven snapshot cadence. Feeds: lpbot's own `stale` (no good poll
# for risk.yaml feed_stale_s = 600 s) or 30 minutes without one is down; a run of errors is slow.
HEALTH_CHAINS = ("bsc", "robinhood")
ENGINE_SLOW_S, ENGINE_STOPPED_S = 900, 1800
FEED_DOWN_S, FEED_SLOW_ERRORS = 1800, 5
SNAPSHOT_OLD_S = 900
CLOCK_SKEW_S = 60
LIVE_STALE_S = 1800
MAX_JSON_BYTES = 16 * 1024 * 1024
TAIL_BYTES = 512 * 1024
TAIL_LINES = 2000


@dataclass(frozen=True)
class Paths:
    status: Path = FIXTURES_DIR / "status.json"
    alerts: Path = FIXTURES_DIR / "alerts.log"
    live_status: Path = FIXTURES_DIR / "live_status.json"
    recon: Path = FIXTURES_DIR / "recon_daily.jsonl"
    books_dir: Path = FIXTURES_DIR
    decisions: Path = DATA_DIR / "decisions.json"
    tournament: Path = DATA_DIR / "tournament.json"
    portfolio_daily: Path = FIXTURES_DIR / "portfolio_daily.jsonl"
    # UI-T13: the candidate-pool observation process (lpbot observe/process.py status()) and the Main slot's
    # out-of-sample comparison of old and new rules.
    observe_status: Path = FIXTURES_DIR / "observe_status.json"
    main_oos: Path = DATA_DIR / "main_oos.json"
    # The follower's own log (why it last exited); by default next to live_status.json, as lpbot writes it.
    live_alerts: Path | None = None

    @property
    def live_alerts_path(self):
        return self.live_alerts or self.live_status.with_name("live_alerts.log")


# The live follower mirrors the paper main slot (lpbot live/recon.py:1 "main/dust slot"; config/strategy.yaml:20
# "main (live-mirrored)"). live_status.json does not name the slot, so with no open position this is how the
# dashboard still knows which slot real money follows.
LIVE_SLOT = "main"
# Why the follower last exited, from live_alerts.log `live_exit.why`; only this category leaves the server.
EXIT_REASONS = (("halted", lambda why: why == "halted"), ("pool_switch", lambda why: why.startswith("pool switch")))


class DataError(ValueError):
    """A missing field or unsupported snapshot shape; `message` is a message tree (dashboard/messages.py)."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message

    def __str__(self):
        return text(self.message)


def object_value(value, label):
    if not isinstance(value, dict):
        raise DataError(msg("msg.not_object", label=label))
    return value


def text_value(value, label):
    if not isinstance(value, str):
        raise DataError(msg("msg.not_text", label=label))
    return value


def local_text(value, label):
    """Text in a data file: a string, or {"zh": …, "en": …} (English optional; the page marks Chinese-only text)."""
    if isinstance(value, dict) and isinstance(value.get("zh"), str):
        if "en" in value and not isinstance(value["en"], str):
            raise DataError(msg("msg.not_text", label=f"{label}.en"))
        return {"zh": value["zh"], "en": value["en"]} if "en" in value else {"zh": value["zh"]}
    return text_value(value, label)


def zh_text(value):
    return value["zh"] if isinstance(value, dict) else value


def number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DataError(msg("msg.not_number", label=label))
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise DataError(msg("msg.not_finite", label=label))
    return value


def finite(value):
    try:
        number(value, msg("label.number"))
        return True
    except DataError:
        return False


def numbers(obj, fields):
    return {key: number(obj.get(key), key) for key in fields}


def optional_numbers(obj, fields):
    """Display-only extras: a missing or bad value becomes None instead of failing the section."""
    result = {}
    for key in fields:
        try:
            result[key] = number(obj.get(key), key) if isinstance(obj, dict) else None
        except DataError:
            result[key] = None
    return result


def portfolio_alert(raw, release, warnings):
    """owner_controls.portfolio_drawdown_alert: None, or the standing alert the owner must acknowledge.

    Not an object (and not null) makes the whole section unavailable: an unreadable alert must read as "to-do list
    unknown", never as "nothing to do". The two no_* flags are advisory limits on manual approvals only.
    """
    if raw is None:
        return None
    raw = object_value(raw, "portfolio_drawdown_alert")
    # When it fired, how far and against which line: without them the alert cannot be stated, so the section is
    # unavailable too ({} or a non-finite value is "unknown", not a to-do with blanks).
    for key in ("ts", "drawdown", "threshold"):
        number(raw.get(key), f"portfolio_drawdown_alert.{key}")
    return {**optional_numbers(raw, DRAWDOWN_ALERT_FIELDS), "iso": iso(moment(raw["ts"])),
            "no_live_increase": raw.get("no_live_increase") is True, "no_new_live_slot": raw.get("no_new_live_slot") is True,
            "acknowledge": release(raw.get("acknowledge"), warnings)}


def live_slot_risk(raw, warnings):
    """owner_controls.live_slot_risk: the live slot's drawdown from its peak at the last risk check (display only)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        warnings.append(msg("msg.not_object", label="live_slot_risk"))
        return None
    # Only values the system knows leave the server; anything else is a warning and unknown (never the raw string).
    if raw.get("slot") not in SLOTS:
        warnings.append(msg("msg.bad_value", label="live_slot_risk.slot"))
        return None

    def known(key, allowed):
        if raw.get(key) in allowed:
            return raw[key]
        warnings.append(msg("msg.bad_value", label=f"live_slot_risk.{key}"))
        return None
    slot = raw["slot"]
    return {"slot": slot, "label": SLOT_NAMES[slot], "scale": known("scale", SCALES), "arm": known("arm", ARMS),
            **optional_numbers(raw, LIVE_RISK_FIELDS)}


def feed_health(chain, feed, snapshot_age):
    """One chain's feed from status.json `feeds.<chain>`: state, seconds since the last good poll (now), errors in a row.

    `last_poll_ok_age_s` was measured when the snapshot was written, so the snapshot's own age is added. A snapshot
    older than SNAPSHOT_OLD_S, or stamped in the future (snapshot_age None), says nothing about the feed now: unknown.
    Only well-formed fields count as evidence (UI-T10 R3). "ok" needs all three: `stale` false (a bool),
    `errors.consecutive` a non-negative integer, `last_poll_ok_age_s` a finite non-negative number. "down" needs one
    reliable sign: `stale` true, a valid age past FEED_DOWN_S, or lpbot's null age (no good poll since start) with
    errors in a row. A malformed field with no reliable sign of trouble is unknown, never ok.
    """
    feed = feed if isinstance(feed, dict) else {}
    errors = feed.get("errors") if isinstance(feed.get("errors"), dict) else {}
    raw_age = feed.get("last_poll_ok_age_s")
    never = "last_poll_ok_age_s" in feed and raw_age is None
    ok_age = round(raw_age + snapshot_age) if finite(raw_age) and raw_age >= 0 and snapshot_age is not None else None
    run = errors.get("consecutive")
    run = int(run) if finite(run) and run >= 0 and run == int(run) else None
    stale = feed["stale"] if isinstance(feed.get("stale"), bool) else None
    last = errors.get("last_ts")
    if snapshot_age is None or snapshot_age > SNAPSHOT_OLD_S:
        state = "unknown"
    elif stale is True or (ok_age is not None and ok_age > FEED_DOWN_S) or (never and run is not None and run > 0):
        state = "down"
    elif stale is None or run is None or ok_age is None:
        state = "unknown"
    else:
        state = "slow" if run >= FEED_SLOW_ERRORS else "ok"
    return {"chain": chain, "state": state, "ok_age_seconds": ok_age, "consecutive_errors": run,
            "last_error_iso": iso(moment(last)) if finite(last) and 1e9 <= last < 1e10 else None}


def position_range(slot):
    """The paper position's range and where the current tick sits in it; None when flat or malformed."""
    position = slot.get("position")
    if not isinstance(position, dict):
        return None
    values = optional_numbers(position, ("tick_lower", "tick_upper", "price_lower", "price_upper"))
    values.update(optional_numbers(slot, ("tick",)))
    if None in (values["tick_lower"], values["tick_upper"]) or values["tick_upper"] <= values["tick_lower"]:
        return None
    in_range = slot.get("in_range")
    return {**values, "in_range": in_range if isinstance(in_range, bool) else None}


def live_position_range(ticks, main):
    """Live ticks against the pool's current tick (taken from the paper slot on the same pool).

    Prices reuse the paper slot's decimal scaling only; the bounds themselves always come from the live ticks.
    """
    lo, hi = ticks["tick_lower"], ticks["tick_upper"]
    if lo is None or hi is None or hi <= lo:
        return None
    tick = optional_numbers(main, ("tick",))["tick"]
    paper = position_range(main)
    prices = {"price_lower": None, "price_upper": None}
    if paper is not None and paper["price_lower"] is not None:
        try:
            scale = paper["price_lower"] / 1.0001 ** paper["tick_lower"]
            prices = {"price_lower": scale * 1.0001 ** lo, "price_upper": scale * 1.0001 ** hi}
            if not all(math.isfinite(value) for value in prices.values()):
                raise OverflowError
        except (OverflowError, ZeroDivisionError):
            prices = {"price_lower": None, "price_upper": None}
    return {"tick_lower": lo, "tick_upper": hi, "tick": tick, **prices,
            "in_range": (lo <= tick < hi) if tick is not None else None}


def moment(value):
    try:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        return datetime.fromtimestamp(number(value, msg("label.time")), UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise DataError(msg("msg.bad_time")) from exc


def iso(value):
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def reject_constant(value):
    raise DataError(msg("msg.json_nonfinite", value=str(value)))


def json_float(value):
    return number(float(value), msg("label.json_number"))


def read_json(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise DataError(msg("msg.too_big", name=path.name))
        return json.loads(raw, parse_constant=reject_constant, parse_float=json_float)
    except DataError:
        raise
    except FileNotFoundError as exc:
        raise DataError(msg("msg.missing_file", name=path.name)) from exc
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise DataError(msg("msg.bad_json", name=path.name)) from exc
    except OSError as exc:
        raise DataError(msg("msg.unreadable", name=path.name, error=exc.__class__.__name__)) from exc


def read_tail(path, *, max_bytes=TAIL_BYTES, max_lines=TAIL_LINES):
    """Seek from EOF: bounded bytes even for very large logs or single lines."""
    warnings = []
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            start = max(0, size - max_bytes)
            stream.seek(max(0, start - 1))
            raw = stream.read(max_bytes + (1 if start else 0))
    except FileNotFoundError as exc:
        raise DataError(msg("msg.missing_file", name=path.name)) from exc
    except OSError as exc:
        raise DataError(msg("msg.unreadable", name=path.name, error=exc.__class__.__name__)) from exc
    if start:
        raw = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
        warnings.append(msg("msg.tail_bytes", name=path.name, n=max_bytes))
    lines = raw.splitlines()
    if len(lines) > max_lines:
        warnings.append(msg("msg.tail_lines", name=path.name, n=max_lines))
        lines = lines[-max_lines:]
    rows, bad = [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line, parse_constant=reject_constant, parse_float=json_float)
            rows.append(object_value(row, msg("label.log_line")))
        except (ValueError, UnicodeError, RecursionError):
            bad += 1
    if bad:
        warnings.append(msg("msg.bad_lines", name=path.name, n=bad))
        if not rows:
            raise DataError(warnings[-1])
    return rows, warnings


def latest_file(directory, pattern):
    try:
        candidates = sorted(directory.glob(pattern), key=lambda p: p.name)
    except OSError as exc:
        raise DataError(msg("msg.books_dir")) from exc
    if not candidates:
        raise DataError(msg("msg.missing_file", name=pattern))
    return candidates[-1]


TOURNAMENT_SCHEMA = "lpbot-tournament/1"
VERDICTS = names_of("verdict")
ADOPTION = names_of("adoption")


def tournament_v1(raw):
    """Validate the tournament file (format documented in docs/design.md) and add USD figures; strict on shape.

    Text fields may be bilingual ({"zh": …, "en": …}, see local_text) and pass through as given.
    """
    def maybe_number(value, label):
        return None if value is None else number(value, label)

    def maybe_text(value, label):
        return None if value is None else local_text(value, label)

    def text_list(value, label):
        if not isinstance(value, list):
            raise DataError(msg("msg.not_array", label=label))
        return [local_text(item, label) for item in value]

    capital = number(raw.get("capital_usd"), "capital_usd")
    window = object_value(raw.get("window"), "window")

    def arm(value, label):
        value = object_value(value, label)
        pct = maybe_number(value.get("total_pct"), f"{label}.total_pct")
        return {"label": local_text(value.get("label"), f"{label}.label"), "total_pct": pct,
                "total_usd": None if pct is None else pct * capital / 100,
                "max_drawdown_pct": maybe_number(value.get("max_drawdown_pct"), f"{label}.max_drawdown_pct"),
                "note": maybe_text(value.get("note"), f"{label}.note")}

    if not isinstance(raw.get("slots"), list):
        raise DataError(msg("msg.not_array", label="slots"))
    slots = []
    for row in raw["slots"]:
        row = object_value(row, msg("label.slots_item"))
        slot = text_value(row.get("slot"), "slot")
        stability = object_value(row.get("stability"), "stability")
        adoption = object_value(row.get("adoption"), "adoption")
        verdict = text_value(stability.get("verdict"), "stability.verdict")
        status = text_value(adoption.get("status"), "adoption.status")
        if verdict not in VERDICTS or status not in ADOPTION:
            raise DataError(msg("msg.bad_enum"))
        since = adoption.get("since")
        slots.append({"slot": slot, "label": SLOT_NAMES.get(slot, slot),
                      "control": arm(row.get("control"), "control"), "best": arm(row.get("best"), "best"),
                      "recommended": arm(row.get("recommended"), "recommended"),
                      "stability": {"verdict": verdict, "label": VERDICTS[verdict],
                                    "text": local_text(stability.get("text"), "stability.text")},
                      "adoption": {"status": status, "label": ADOPTION[status],
                                   "since": None if since is None else iso(moment(since)),
                                   "text": local_text(adoption.get("text"), "adoption.text")},
                      "notes": text_list(row.get("notes", []), "notes")})
    return {"schema": TOURNAMENT_SCHEMA, "title": local_text(raw.get("title"), "title"),
            "as_of": iso(moment(raw.get("as_of"))), "source": text_value(raw.get("source"), "source"),
            "window": {"start": iso(moment(window.get("start"))), "days": number(window.get("days"), "window.days")},
            "capital_usd": capital, "yardstick": local_text(raw.get("yardstick"), "yardstick"),
            "setup": local_text(raw.get("setup"), "setup"), "slots": slots,
            "findings": text_list(raw.get("findings", []), "findings"),
            "limitations": text_list(raw.get("limitations", []), "limitations")}


# ---------- UI-T13: candidate-pool observation (lpbot observe/process.py `_summary` / `status`) ----------
# Three range groups per pool (observation.yaml:11, process.py:260-262) and two capital sizes (:10).
OBSERVE_ARMS = ("primary", "ultra", "ultra01")
OBSERVE_SCALES = ("usd1000", "usd90")
OBSERVE_STATES = ("open", "idle", "pending")
RETIRE_REASONS = ("dropped", "invalidated")  # selection.py:90-99
# status.json is written every state_seconds = 300 (observation.yaml); like the paper snapshot, 15 minutes is stale.
OBSERVE_STALE_S = 900
# The `window` of a book (process.py:475-500): total = equity − deposited (dollar P&L), net = equity − just holding.
# hodl = value of the deposit just held − deposited. The observation process deposits ALL capital in the pool's quote
# coin (lpbot ledger.py:409-415 plan_open_wallet, deposit[qi] = capital / u_quote; hodl from that deposit, :325, :453),
# so "net" here is vs. holding the quote coin, not a two-coin basket (unlike the main engine's "相对拿着不动").
# status.json carries no token metadata, so the page never names or classifies the quote coin .
OBSERVE_WINDOW = ("total", "total_pct", "net", "net_pct", "fees", "costs", "hodl", "hodl_pct")
SAME_USD = 0.005       # net and total within half a cent count as the same figure
SAME_PCT = 0.005       # quote-coin change (percentage points) the same across books
# Counters (read errors, failed scans, unmatched replays, fee mismatches) above this are not believable: shown as unknown.
MAX_COUNT = 10 ** 12
OBSERVE_COUNTS = ("n_open", "n_remint", "n_exit")
# Scanner hints in the selection row (row.category); a pool is grouped by the first hint that matches.
CATEGORY_HINTS = (("tokenized_stock_hint", "stock"), ("major_stable_pair", "stable"))


def observe_category(selection, pool):
    entry = selection.get(pool) if isinstance(selection, dict) else None
    row = entry.get("row") if isinstance(entry, dict) else None
    hints = row.get("category") if isinstance(row, dict) else None
    if not isinstance(hints, list):
        return None
    return next((group for hint, group in CATEGORY_HINTS if hint in hints), "coin")


def optional_time(value):
    if value is None:
        return None
    try:
        return iso(moment(value))
    except DataError:
        return None


def whole(value):
    return int(value) if finite(value) and float(value).is_integer() and value >= 0 else None


def counter(value):
    """A count from the file as an int, or None when it is not a whole number or not believable (> MAX_COUNT)."""
    n = whole(value)
    return n if n is not None and n <= MAX_COUNT else None


def count_sum(values, label, warnings):
    """Sum of believable counts (Python ints never overflow); an odd one is left out and reported once."""
    values = list(values)
    good = [counter(v) for v in values]
    if any(n is None for n in good):
        warnings.append(msg("msg.observe_range", label=msg(label)))
    return sum(n for n in good if n is not None)


def observe_book(raw):
    raw = object_value(raw, "book")
    arm, scale = text_value(raw.get("arm"), "arm"), text_value(raw.get("scale"), "scale")
    if arm not in OBSERVE_ARMS or scale not in OBSERVE_SCALES:
        raise DataError(msg("msg.bad_value", label="arm / scale"))
    window = raw.get("window") if isinstance(raw.get("window"), dict) else None
    bounds = raw.get("range")
    ticks = isinstance(bounds, list) and len(bounds) == 2 and all(finite(v) and float(v).is_integer() for v in bounds)
    bounds = [int(v) for v in bounds] if ticks else None
    same = raw.get("same_range_as")
    return {"arm": arm, "scale": scale, "state": raw.get("state") if raw.get("state") in OBSERVE_STATES else None,
            **optional_numbers({"allocation_usd": raw.get("allocation_usd"), "deposited_usd": raw.get("deposited_usd")},
                               ("allocation_usd", "deposited_usd")),
            **optional_numbers(window or {}, OBSERVE_WINDOW),
            **{key: whole(raw.get(key)) for key in OBSERVE_COUNTS},
            "range": bounds, "same_range_as": same if same in OBSERVE_ARMS and same != arm else None}


def observe_quote(books):
    """What "vs. holding the quote coin" compares with, without naming the coin (status.json has no token metadata).

    same: every one of the pool's books (all range groups × sizes) is there with both figures, and net equals total
    within SAME_USD — only then may the page list one figure. change_pct: the period's change in the quote coin's
    value (hodl_pct), only when every book that has it agrees within SAME_PCT."""
    complete = {(b["arm"], b["scale"]) for b in books if b["total"] is not None and b["net"] is not None}
    same = complete == {(a, s) for a in OBSERVE_ARMS for s in OBSERVE_SCALES} and all(
        abs(b["net"] - b["total"]) <= SAME_USD for b in books)
    changes = [b["hodl_pct"] for b in books if b["hodl_pct"] is not None]
    agree = bool(changes) and all(abs(c - changes[0]) <= SAME_PCT for c in changes)
    return {"same": same, "change_pct": changes[0] if agree else None}


def observe_episode(raw, selection, warnings):
    raw = object_value(raw, "episode")
    identity, pool = text_value(raw.get("id"), "id"), text_value(raw.get("pool"), "pool")
    if not isinstance(raw.get("books"), list):
        raise DataError(msg("msg.not_array", label="books"))
    books, skipped = [], 0
    for book in raw["books"]:
        try:
            books.append(observe_book(book))
        except DataError:
            skipped += 1
    gaps = raw.get("data_gap") if isinstance(raw.get("data_gap"), list) else []
    health = raw.get("replay_health") if isinstance(raw.get("replay_health"), dict) else {}
    unmatched = count_sum((v["unmatched"] for v in health.values() if isinstance(v, dict) and "unmatched" in v),
                          "label.observe_unmatched", warnings)
    mismatches = counter(raw.get("fee_mismatches", 0))
    if mismatches is None:
        warnings.append(msg("msg.observe_range", label=msg("label.observe_fee_checks")))
    entered, cutoff = optional_time(raw.get("entered_at")), optional_time(raw.get("data_cutoff"))
    days = None
    if entered and cutoff:
        days = max(0.0, (moment(cutoff) - moment(entered)).total_seconds() / 86400)
    retired = optional_time(raw.get("retired_ts"))
    name = raw.get("name") if isinstance(raw.get("name"), str) and raw.get("name") else pool
    return {"id": identity, "pool": pool, "chain": pool.split(":")[0], "name": name,
            "category": observe_category(selection, pool),
            "qualified_iso": optional_time(raw.get("qualified_ts")), "entered_iso": entered,
            "retired_iso": retired, "status": "active" if retired is None else "retired",
            "retire_reason": raw.get("retire_reason") if raw.get("retire_reason") in RETIRE_REASONS else None,
            "data_cutoff_iso": cutoff, "days": days,
            # The accounts stop at a data gap (process.py: accounting_stopped = bool(gaps)); either flag counts.
            "stopped": raw.get("accounting_stopped") is True or bool(gaps), "gaps": len(gaps),
            "unmatched": unmatched, "fee_mismatches": mismatches or 0,
            "quote": observe_quote(books), "books": books}, skipped


def observe_summary(episodes, warnings):
    """Simple averages per group, scale and range group, over every pool that has the figure (each pool is its own
    counterfactual with its own capital; this is not a portfolio return). Running means, so finite inputs stay finite;
    a mean that still is not finite is left empty with a warning ."""
    result, overflow = {}, False
    for by in ("category", "chain"):
        groups = {}
        for episode in episodes:
            key = episode[by] or "unknown"
            group = groups.setdefault(key, {"key": key, "pools": 0, "cells": {}})
            group["pools"] += 1
            for book in episode["books"]:
                cell = group["cells"].setdefault(book["scale"], {}).setdefault(book["arm"], {"n": 0, "total": 0.0, "total_pct": 0.0, "net_pct": 0.0})
                if book["total"] is None or book["total_pct"] is None or book["net_pct"] is None:
                    continue
                cell["n"] += 1
                for field in ("total", "total_pct", "net_pct"):
                    cell[field] += (book[field] - cell[field]) / cell["n"]
        rows = []
        for group in sorted(groups.values(), key=lambda g: (g["key"] == "unknown", g["key"])):
            cells = {}
            for scale, arms in group["cells"].items():
                cells[scale] = {}
                for arm, c in arms.items():
                    out = {"n": c["n"]}
                    for field in ("total", "total_pct", "net_pct"):
                        value = c[field] if c["n"] else None
                        if value is not None and not math.isfinite(value):
                            value, overflow = None, True
                        out[field] = value
                    cells[scale][arm] = out
            rows.append({"key": group["key"], "pools": group["pools"], "cells": cells})
        result[by] = rows
    if overflow:
        warnings.append(msg("msg.observe_range", label=msg("label.observe_average")))
    return result


# ---------- UI-T13: Main slot, old vs new rules out of sample (data/main_oos.json, copied from the report) ----------
MAIN_OOS_SCHEMA = "lpbot-main-oos/1"
OOS_FIGURES = ("usd1000_pct", "usd1000_usd", "net_pct", "fees_pct", "costs_pct", "max_drawdown_pct", "usd90_pct", "usd90_usd")


def main_oos_v1(raw):
    def maybe_number(value, label):
        return None if value is None else number(value, label)

    def text_list(value, label):
        if not isinstance(value, list):
            raise DataError(msg("msg.not_array", label=label))
        return [local_text(item, label) for item in value]

    window = object_value(raw.get("window"), "window")
    if not isinstance(raw.get("rows"), list):
        raise DataError(msg("msg.not_array", label="rows"))
    rows = []
    for row in raw["rows"]:
        row = object_value(row, "rows")
        if not isinstance(row.get("pick", False), bool):
            raise DataError(msg("msg.not_bool", label="pick"))
        rows.append({"label": local_text(row.get("label"), "rows.label"), "pick": row.get("pick", False),
                     **{key: maybe_number(row.get(key), f"rows.{key}") for key in OOS_FIGURES}})
    daily = object_value(raw.get("daily"), "daily")
    series = {}
    for key in ("current", "recommended"):
        values = daily.get(key)
        if not isinstance(values, list):
            raise DataError(msg("msg.not_array", label=f"daily.{key}"))
        series[key] = [number(v, f"daily.{key}") for v in values]
    if len(series["current"]) != len(series["recommended"]):
        raise DataError(msg("msg.oos_daily"))
    return {"schema": MAIN_OOS_SCHEMA, "title": local_text(raw.get("title"), "title"),
            "as_of": iso(moment(raw.get("as_of"))), "source": text_value(raw.get("source"), "source"),
            "window": {"start": iso(moment(window.get("start"))), "end": iso(moment(window.get("end"))),
                       "days": number(window.get("days"), "window.days")},
            "summary": local_text(raw.get("summary"), "summary"), "decision": local_text(raw.get("decision"), "decision"),
            "adopted_since": iso(moment(raw.get("adopted_since"))),
            "rows": rows, "hodl_note": local_text(raw.get("hodl_note"), "hodl_note"),
            "daily": {**series, "labels": {k: local_text(daily.get(f"{k}_label"), f"daily.{k}_label") for k in ("current", "recommended")},
                      "note": local_text(daily.get("note"), "daily.note")},
            "gains": text_list(raw.get("gains", []), "gains"),
            "limitations": text_list(raw.get("limitations", []), "limitations")}


def safe_describe(row, names, role):
    """Wording must never take the endpoint down; odd display fields fall back to a generic line."""
    try:
        return {**describe(row, names, role), "times": times_of(row)}
    except (OverflowError, ValueError, TypeError):
        kind = row.get("kind") if isinstance(row.get("kind"), str) else ""
        title, body = kind_name(kind), msg("alert.untranslatable")
        return {"category": "risk" if kind == "kill_event" else "system", "severity": "warn",
                "title": text(title), "body": text(body), "t": {"title": title, "body": body}, "times": {}}


def fold_repeats(items):
    """Collapse repeats of the same pool + trigger + level (newest first) into one row with a count."""
    folded, seen = [], {}
    for row in items:
        key = (row["kind"], row["pool"], row["trigger"], row["level"], row["severity"]) if row["kind"] == "kill_event" else None
        if key is not None and key in seen:
            first = seen[key]
            first["count"] += 1
            first["first_iso"] = row["iso"]
            continue
        row = {**row, "count": 1, "first_iso": row["iso"]}
        folded.append(row)
        if key is not None:
            seen[key] = row
    return folded


# Envelopes carry each message twice: Chinese text (error / warnings) and the message tree (error_t / warnings_t)
# that the browser renders in the viewer's language.
def available(data, warnings=None):
    warnings = warnings or []
    return {"available": True, "data": data, "error": None, "warnings": [text(w) for w in warnings],
            "error_t": None, "warnings_t": warnings}


def unavailable(reason):
    error = msg("msg.unavailable", reason=reason)
    return {"available": False, "data": None, "error": text(error), "warnings": [], "error_t": error, "warnings_t": []}


def section(reader):
    try:
        return reader()
    except (DataError, RecursionError) as exc:
        return unavailable(exc.message if isinstance(exc, DataError) else msg("msg.too_deep"))
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError) as exc:
        # Last line of defence: an unexpected shape must still produce a standard envelope, not an empty response.
        return unavailable(msg("msg.bad_shape", error=exc.__class__.__name__))


def live_capital(book):
    """Only two public numbers come out of the private book: principal and when the position opened.

    Principal follows lpbot.live.recon.capital(book): `capital_usd` (what the slot actually put in, C43) when present,
    otherwise `budget_usd` (books written before C43). The budget alone is only a cap and must not be used when a
    capital figure exists, or an underfunded open would show a phantom loss.
    """
    if not isinstance(book, dict):
        return {"principal_usd": None, "start_ts": None}, [msg("msg.no_book")]
    warnings = []
    source = "capital_usd" if book.get("capital_usd") is not None else "budget_usd"
    principal = book.get(source)
    if not (finite(principal) and principal > 0):
        principal = None
        warnings.append(msg("msg.no_principal", field=source))
    start = book.get("opened_ts")
    if not (finite(start) and 1e9 <= start < 1e10):
        start = None
        warnings.append(msg("msg.no_start"))
    return {"principal_usd": float(principal) if principal is not None else None,
            "start_ts": int(start) if start is not None else None}, warnings


def lifetime_block(value):
    """One lifetime record (portfolio or a slot): allowlisted numbers plus its start time as ISO."""
    block = optional_numbers(value if isinstance(value, dict) else {}, LIFETIME_FIELDS)
    start = block.pop("start_ts")
    block["start_iso"] = iso(moment(start)) if finite(start) and 1e9 <= start < 1e10 else None
    return block


class Store:
    def __init__(self, paths: Paths, now: Callable[[], datetime] | None = None):
        self.paths = paths
        self.now = now or (lambda: datetime.now(UTC))

    def freshness(self, timestamp, limit, label):
        """Age in seconds and whether it is stale. A time more than CLOCK_SKEW_S ahead proves nothing about being fresh
        (as in /api/health): age None, so the page says the times don't add up instead of "just now" (UI-T11)."""
        dt = moment(timestamp)
        warning = []
        age = self.age(dt, label, warning)
        if age is not None and age > limit:
            warning.append(msg("msg.stale", label=label, n=limit // 60))
        return {"data_iso": iso(dt), "age_seconds": age, "stale": bool(warning)}, warning

    def names(self):
        path = latest_file(self.paths.books_dir, "names_*.json")
        names = object_value(read_json(path), "names")
        if not all(isinstance(v, str) for v in names.values()):
            raise DataError(msg("msg.names_text"))
        return names, path.name

    def optional_names(self):
        try:
            names, _ = self.names()
            return names, []
        except DataError as exc:
            return {}, [msg("msg.names_unavailable", error=exc.message)]

    def paper(self):
        def load():
            raw = object_value(read_json(self.paths.status), "status")
            engine = object_value(raw.get("engine"), "engine")
            freshness, warnings = self.freshness(engine.get("iso"), 900, msg("label.paper_engine"))
            generated, generated_warnings = self.freshness(raw.get("generated_iso"), 900, msg("label.snapshot"))
            portfolio = object_value(raw.get("portfolio"), "portfolio")
            scales = {scale: section(lambda scale=scale: available(numbers(
                object_value(portfolio.get(scale), scale), PORTFOLIO_FIELDS))) for scale in SCALES}
            if not any(item["available"] for item in scales.values()):
                raise DataError(msg("msg.no_returns"))
            return available({**freshness, "stale": freshness["stale"] or generated["stale"],
                              "generated_iso": generated["data_iso"],
                              "snapshot_age_seconds": generated["age_seconds"],
                              "week_start": engine.get("week_start") if isinstance(engine.get("week_start"), str) else None,
                              "halted": engine.get("halted") is True, "portfolio": scales,
                              "lifetime": self.lifetime(raw)}, warnings + generated_warnings)
        return section(load)

    @staticmethod
    def lifetime(raw):
        """Paper money since inception per scale: {"portfolio": {...}, "slots": {...}}; waiting until lpbot exports it."""
        def scale_block(scale):
            def load():
                lifetime = raw.get("lifetime")
                if lifetime is None:
                    raise DataError(msg("msg.waiting_lifetime"))
                entry = object_value(object_value(lifetime, "lifetime").get(scale), f"lifetime.{scale}")
                slots = entry.get("slots") if isinstance(entry.get("slots"), dict) else {}
                return available({"portfolio": lifetime_block(entry.get("portfolio")),
                                  "slots": {name: lifetime_block(slots[name]) if isinstance(slots.get(name), dict) else None
                                            for name in SLOTS}})
            return section(load)
        return {scale: scale_block(scale) for scale in SCALES}

    def paper_daily(self):
        """portfolio_daily.jsonl: one row per UTC day; oldest first. Accepts {"scale": {"k1000": …}} or {"k1000": …}."""
        def load():
            try:
                rows, warnings = read_tail(self.paths.portfolio_daily, max_lines=400)
            except DataError as exc:
                raise DataError(msg("msg.waiting_daily", error=exc.message)) from exc
            items, bad = [], 0
            for row in rows:
                try:
                    scales = row.get("scale") if isinstance(row.get("scale"), dict) else row
                    item = {"date": text_value(row.get("date"), "date"), "data_iso": iso(moment(row.get("ts")))}
                    for scale in SCALES:
                        value = scales.get(scale)
                        if isinstance(value, dict):
                            slots = value.get("slots") if isinstance(value.get("slots"), dict) else {}
                            item[scale] = {**optional_numbers(value, DAILY_FIELDS),
                                           "slots": {name: optional_numbers(slots[name], DAILY_FIELDS)
                                                     for name in SLOTS if isinstance(slots.get(name), dict)}}
                    if not any(scale in item for scale in SCALES):
                        raise DataError(msg("msg.no_scale"))
                    items.append(item)
                except DataError:
                    bad += 1
            if bad:
                warnings.append(msg("msg.daily_skipped", n=bad))
            if not items:
                raise DataError(msg("msg.waiting_daily_empty"))
            items.sort(key=lambda item: item["data_iso"])
            return available({"items": items}, warnings)
        return section(load)

    def live(self):
        def load():
            raw = object_value(read_json(self.paths.live_status), "live_status")
            freshness, warnings = self.freshness(raw.get("ts"), 1800, msg("label.live_position"))
            evaluation = object_value(raw.get("eval"), "eval")
            public_eval = {**numbers(evaluation, LIVE_FIELDS), **optional_numbers(evaluation, LIVE_EXTRA_FIELDS)}
            if "broken" not in evaluation or not isinstance(evaluation["broken"], (str, bool, type(None))):
                raise DataError(msg("msg.bad_broken"))
            public_eval["broken"] = evaluation["broken"]
            if "position" not in raw:
                raise DataError(msg("msg.no_position"))
            position = raw["position"]
            # No position is a normal state: null, or {} as the follower writes it after a full exit (10-24 halt).
            flat = position is None or position == {}
            if not flat:
                object_value(position, "position")
                pool = text_value(position.get("pool"), "position.pool")
            else:
                pool = None
            live_ticks = optional_numbers(None if flat else position, ("tick_lower", "tick_upper"))
            broken = evaluation["broken"] not in (None, False)
            sync, state, live_range = (False, "broken", None) if broken else (None, "flat" if flat else "unknown", None)
            exit_info = None
            if flat:
                exit_info, exit_warnings = self.live_exit()
                warnings += exit_warnings
            try:
                status = object_value(read_json(self.paths.status), "status")
                slots = object_value(status.get("slots"), "slots")
                main = object_value(slots.get("main"), "main")
                if "active_pool" not in main:
                    raise DataError(msg("msg.no_main_pool"))
                target = main["active_pool"]
                if target is not None:
                    text_value(target, "main.active_pool")
                if flat:
                    pass  # nothing to compare: the range and sync state stay empty / "flat"
                elif pool is not None and pool == target:
                    # Same pool does not mean same range: the follower may still be rebalancing or may have
                    # kept its old position after a failed send. Only the live ticks describe the live range.
                    live_range = live_position_range(live_ticks, main)
                    paper = position_range(main)
                    if not broken:
                        if live_range is None or paper is None:
                            sync, state = None, "unknown"
                        elif (paper["tick_lower"], paper["tick_upper"]) == (live_range["tick_lower"], live_range["tick_upper"]):
                            sync, state = True, "same"
                        else:
                            sync, state = False, "range_mismatch"
                elif not broken:
                    sync, state = False, "pool_mismatch"
            except DataError as exc:
                warnings.append(msg("msg.sync_unknown", error=exc.message))
            names, name_warnings = self.optional_names()
            capital, capital_warnings = live_capital(raw.get("book"))
            warnings += capital_warnings
            return available({**freshness, "pool": pool, "pair": names.get(pool, pool), **capital,
                              "position_open": not flat, "exit": exit_info, "eval": public_eval,
                              "in_sync": sync, "sync_state": state, "range": live_range}, warnings + name_warnings)
        return section(load)

    def live_exit(self):
        """Why real money is flat: the newest open / rebalance / exit line of live_alerts.log, if it is an exit.

        Only {"why": "halted" | "pool_switch" | "other", "iso"} leaves the server (no tx hashes, no raw text)."""
        try:
            rows, warnings = read_tail(self.paths.live_alerts_path)
        except DataError as exc:
            return None, [msg("msg.exit_unknown", error=exc.message)]
        last = next((row for row in reversed(rows) if row.get("kind") in ("live_exit", "live_open", "live_rebalance")), None)
        if last is None or last.get("kind") != "live_exit":
            return None, warnings
        why = last.get("why") if isinstance(last.get("why"), str) else ""
        try:
            when = iso(moment(last.get("iso"))) if isinstance(last.get("iso"), (str, int, float)) else None
        except DataError:
            when = None
        if not isinstance(last.get("why"), str) or when is None:
            # Valid JSON with the wrong field types (why={}, iso=[]): say so instead of quietly showing "other" / no time.
            warnings = [*warnings, msg("msg.exit_malformed")]
        return {"why": next((name for name, test in EXIT_REASONS if test(why)), "other"), "iso": when}, warnings

    def reconciliation(self):
        def load():
            rows, warnings = read_tail(self.paths.recon, max_lines=31)
            public, bad = [], 0
            for row in rows:
                try:
                    evaluation = object_value(row.get("eval"), "eval")
                    public.append({"date": text_value(row.get("date"), "date"),
                                   "data_iso": iso(moment(row.get("ts"))),
                                   "eval": numbers(evaluation, LIVE_FIELDS)})
                except DataError:
                    bad += 1
            if bad:
                warnings.append(msg("msg.recon_skipped", n=bad))
                if not public:
                    raise DataError(warnings[-1])
            public.sort(key=lambda row: row["data_iso"], reverse=True)
            return available({"items": public}, warnings)
        return section(load)

    def overview(self):
        data = {"paper": self.paper(), "live": self.live(), "reconciliation": self.reconciliation(),
                "paper_daily": self.paper_daily()}
        return available(data)

    def slots(self):
        def load():
            raw = object_value(read_json(self.paths.status), "status")
            slots = object_value(raw.get("slots"), "slots")
            freshness, warnings = self.freshness(object_value(raw.get("engine"), "engine").get("iso"), 900, msg("label.slots"))
            snapshot, snapshot_warnings = self.freshness(raw.get("generated_iso"), 900, msg("label.snapshot"))
            freshness["stale"] |= snapshot["stale"]
            warnings += snapshot_warnings
            names, name_warnings = self.optional_names()
            warnings += name_warnings
            live = self.live()
            if not live["available"]:
                warnings.append(msg("msg.live_unknown"))
            else:
                warnings += live["warnings_t"]
            lifetime = self.lifetime(raw)

            def slot_lifetime(scale, name):
                block = lifetime[scale]
                return block["data"]["slots"][name] if block["available"] else None

            items = []
            for name in SLOTS:
                def load_slot(name=name):
                    slot = object_value(slots.get(name), name)
                    pool = slot.get("active_pool")
                    if pool is not None:
                        text_value(pool, "active_pool")
                    scales = object_value(slot.get("scales"), "scales")
                    public_scales = {key: {**numbers(object_value(scales[key], key), SLOT_FIELDS),
                                           **optional_numbers(scales[key], SLOT_EXTRA_FIELDS),
                                           "lifetime": slot_lifetime(key, name)}
                                     for key in SCALES if key in scales}
                    if not public_scales:
                        raise DataError(msg("msg.no_slot_returns"))
                    level = slot.get("kill_level") if isinstance(slot.get("kill_level"), str) else None
                    # With a live position, the slot whose pool it holds; with none, the slot the follower mirrors.
                    live_open = live["data"]["position_open"] if live["available"] else None
                    real_money = (None if live_open is None else (pool is not None and pool == live["data"]["pool"])
                                  if live_open else name == LIVE_SLOT)
                    return available({"slot": name, "pool": pool,
                                      "pair": text_value(slot.get("pair"), "pair"), "name": names.get(pool),
                                      "real_money": real_money, "live_open": live_open, "scales": public_scales,
                                      "class": slot.get("class") if isinstance(slot.get("class"), str) else None,
                                      "kill_level": level, "kill_label": LEVELS.get(level, level) if level else None,
                                      "book_state": slot.get("book_state") if isinstance(slot.get("book_state"), str) else None,
                                      "range": position_range(slot), "last_decision": decision(slot.get("last_decision"))})
                items.append({"slot": name, **section(load_slot)})
            return available({**freshness, "items": items}, warnings)
        return section(load)

    def pools(self):
        def load():
            path = latest_file(self.paths.books_dir, "books_*.json")
            raw = read_json(path)
            if not isinstance(raw, list):
                raise DataError(msg("msg.not_array", label="books"))
            names, warnings = self.optional_names()
            levels = self.pool_levels()
            rows, bad = [], 0
            for row in raw:
                try:
                    object_value(row, msg("label.pool_row"))
                    pool = text_value(row.get("pool"), "pool")
                    rows.append({"pool": pool, "pair": names.get(pool) or text_value(row.get("pair", pool), "pair"),
                                 **{key: text_value(row.get(key), key) for key in ("slot", "arm", "scale", "state")},
                                 **numbers(row, POOL_FIELDS), **optional_numbers(row, POOL_EXTRA_FIELDS)})
                    extra = rows[-1]
                    extra["total"] = (extra["total_pct"] * extra["equity_a"] / 100
                                      if extra["equity_a"] is not None else None)
                    extra["kill_level"] = levels.get(pool)
                except DataError:
                    bad += 1
            if bad:
                warnings.append(msg("msg.pools_skipped", n=bad))
                if not rows:
                    raise DataError(warnings[-1])
            return available({"source": path.name, "default_arm": "primary", "default_scale": "k1000",
                              "arms": sorted({row["arm"] for row in rows}),
                              "scales": sorted({row["scale"] for row in rows}), "items": rows}, warnings)
        return section(load)

    def alerts(self):
        def load():
            rows, warnings = read_tail(self.paths.alerts)
            names, name_warnings = self.optional_names()
            warnings += name_warnings
            roles = self.pool_roles(rows)
            now, items, bad = self.now(), [], 0
            for index, row in enumerate(rows):
                try:
                    timestamp = moment(row.get("iso"))
                    kind = text_value(row.get("kind"), "kind")
                    age = (now - timestamp).total_seconds()
                    if not 0 <= age <= 48 * 3600:
                        continue
                    pool = row.get("pool")
                    if pool is not None:
                        text_value(pool, "pool")
                    pair = names.get(pool, pool or "")
                    # Validated but never published: runner text (detail / reason) stays out of the API (it can
                    # carry addresses, tx hashes or URLs); the page reads only the translated message trees.
                    text_value(row.get("detail", row.get("reason", "")), "detail")
                    trigger = text_value(row.get("trigger", ""), "trigger")
                    level = text_value(row.get("level", ""), "level")
                    items.append({"iso": iso(timestamp), "kind": kind, "pool": pool, "pair": pair,
                                  "trigger": trigger, "level": level,
                                  "role": roles.get(index), **safe_describe(row, names, roles.get(index))})
                except DataError:
                    bad += 1
            if bad:
                warnings.append(msg("msg.alerts_skipped", n=bad))
                if not items and bad == len(rows):
                    raise DataError(warnings[-1])
            items.sort(key=lambda row: row["iso"], reverse=True)
            return available({"window_hours": 48, "items": fold_repeats(items)}, warnings)
        return section(load)

    def pool_roles(self, rows):
        """alerts.log row index -> "active" / "backup" for pool risk events, by replaying slot switches backwards.

        Start from today's active pools (plus the live pool) and undo each slot_switch going back in time, so every
        event is judged by the pool's role when it fired. A role that cannot be established is left out (unknown),
        which keeps the event's own severity: an unreadable source must never downgrade a risk event.
        """
        try:
            slots = object_value(object_value(read_json(self.paths.status), "status").get("slots"), "slots")
            active = set()
            for name in SLOTS:
                slot = object_value(slots.get(name), name)
                if "active_pool" not in slot or not isinstance(slot["active_pool"], (str, type(None))):
                    raise DataError(msg("msg.bad_active_pool", name=name))
                active.add(slot["active_pool"])
        except DataError:
            return {}
        try:
            position = object_value(read_json(self.paths.live_status), "live_status").get("position")
            live_pool = position.get("pool") if isinstance(position, dict) else None
        except DataError:
            live_pool = None
        live_pool = live_pool if isinstance(live_pool, str) else None

        def when(index):
            row = rows[index]
            try:
                return number(row.get("ts"), "ts") if row.get("ts") is not None else moment(row.get("iso")).timestamp()
            except DataError:
                return None

        stamps = {index: when(index) for index in range(len(rows))}
        # Newest first; at equal times undo the switch before judging the event that caused it.
        order = sorted((i for i in stamps if stamps[i] is not None),
                       key=lambda i: (stamps[i], rows[i].get("kind") == "slot_switch"), reverse=True)
        roles = {}
        for index in order:
            row, pool = rows[index], rows[index].get("pool")
            if row.get("kind") == "slot_switch":
                prev = row.get("prev")
                if not isinstance(pool, str) or not isinstance(prev, (str, type(None))):
                    # The active set cannot be rebuilt past a malformed switch: older events stay unknown.
                    break
                active.discard(pool)
                if prev is not None:
                    active.add(prev)
            elif row.get("kind") == "kill_event" and isinstance(pool, str) and pool not in SLOT_NAMES:
                roles[index] = "active" if pool in active or pool == live_pool else "backup"
        return roles

    def pool_levels(self):
        """pool -> current kill level from the paper snapshot; empty when the snapshot is unusable."""
        try:
            slots = object_value(object_value(read_json(self.paths.status), "status").get("slots"), "slots")
        except DataError:
            return {}
        levels = {}
        for slot in slots.values():
            if isinstance(slot, dict) and isinstance(slot.get("kill_levels"), dict):
                levels.update({pool: level for pool, level in slot["kill_levels"].items() if isinstance(level, str)})
        return levels

    def timed_stops(self):
        """Slot pauses with an end time are only announced in alerts.log (e.g. the satellite weekly-loss stop)."""
        rows, warnings = read_tail(self.paths.alerts)
        now, stops = self.now().timestamp(), {}
        for row in rows:
            trigger = row.get("trigger")
            end = until_ts(row.get("detail")) if isinstance(row.get("detail"), str) else None
            if row.get("kind") != "kill_event" or not isinstance(trigger, str) or end is None or end <= now:
                continue
            slot = next((name for name in SLOTS if name in trigger), None)
            stops[trigger] = {"slot": slot, "label": SLOT_NAMES.get(slot, names_of("word")["portfolio"]), "trigger": trigger,
                              "reason": TRIGGERS.get(trigger, trigger), "until_iso": iso(moment(end)),
                              "since_iso": iso(moment(row.get("iso")))}
        return sorted(stops.values(), key=lambda row: row["until_iso"]), warnings

    def controls(self):
        def release(value, warnings):
            if value is None:
                return None
            if isinstance(value, str) and RELEASE_COMMAND.fullmatch(value):
                return value
            warnings.append(msg("msg.release_hidden"))
            return None

        def load():
            raw = object_value(read_json(self.paths.status), "status")
            engine = object_value(raw.get("engine"), "engine")
            slots = object_value(raw.get("slots"), "slots")
            names, warnings = self.optional_names()
            rotation = raw.get("rotation") if isinstance(raw.get("rotation"), dict) else {}
            for info in rotation.values():
                pools = info.get("pools") if isinstance(info, dict) else None
                for pool, row in (pools or {}).items() if isinstance(pools, dict) else ():
                    if isinstance(row, dict) and isinstance(row.get("pair"), str):
                        names.setdefault(pool, row["pair"])
            owner = raw.get("owner_controls")
            held_slots, held_pools, release_halt = [], [], None
            drawdown_alert, live_risk = None, None
            if owner is not None:
                object_value(owner, "owner_controls")
                live_risk = live_slot_risk(owner.get("live_slot_risk"), warnings)
                drawdown_alert = portfolio_alert(owner.get("portfolio_drawdown_alert"), release, warnings)
                for name, info in object_value(owner.get("held_slots", {}), "held_slots").items():
                    info = object_value(info, msg("label.held_slots_item"))
                    armed = info.get("ledger_line_armed")
                    # The slot real money follows, held by its drawdown stop (not by a slot loss line).
                    live = live_risk is not None and name == live_risk["slot"] and armed is not False
                    held_slots.append({"slot": name, "label": SLOT_NAMES.get(name, name),
                                       "ledger_line_armed": armed if isinstance(armed, bool) else None, "live": live,
                                       "release": release(info.get("release"), warnings)})
                for pool, info in object_value(owner.get("held_pools", {}), "held_pools").items():
                    info = object_value(info, msg("label.held_pools_item"))
                    level = info.get("kill_level") if isinstance(info.get("kill_level"), str) else None
                    until = info.get("cooldown_until")
                    held_pools.append({"pool": pool, "pair": names.get(pool, pool), "kill_level": level,
                                       "kill_label": LEVELS.get(level, level) if level else None,
                                       "cooldown_until_iso": iso(moment(until)) if until is not None else None,
                                       "release": release(info.get("release"), warnings)})
                release_halt = release(owner.get("release_halt"), warnings)
            halted = engine.get("halted") is True or (isinstance(owner, dict) and owner.get("halted") is True)
            restricted = []
            for slot_name in SLOTS:
                slot = slots.get(slot_name)
                if not isinstance(slot, dict) or not isinstance(slot.get("kill_levels"), dict):
                    continue
                for pool, level in slot["kill_levels"].items():
                    if isinstance(level, str) and level != "none":
                        restricted.append({"pool": pool, "pair": names.get(pool, pool), "slot": slot_name,
                                           "slot_label": SLOT_NAMES.get(slot_name, slot_name), "kill_level": level,
                                           "kill_label": LEVELS.get(level, level),
                                           "active": pool == slot.get("active_pool")})
            restricted.sort(key=lambda row: (not row["active"], SLOTS.index(row["slot"]), row["pair"]))
            try:
                stops, stop_warnings = self.timed_stops()
                warnings += stop_warnings
            except DataError as exc:
                stops = []
                warnings.append(msg("msg.stops_unknown", error=exc.message))
            return available({"halted": halted, "release_halt": release_halt, "held_slots": held_slots,
                              "held_pools": held_pools, "restricted_pools": restricted, "timed_stops": stops,
                              "drawdown_alert": drawdown_alert, "live_slot_risk": live_risk,
                              "owner_items": int(halted) + int(drawdown_alert is not None) + len(held_slots) + len(held_pools)},
                             warnings)
        return section(load)

    def age(self, when, label, warnings):
        """Whole seconds from `when` to now; None (with a warning) when it lies beyond the allowed clock skew ahead."""
        seconds = (self.now() - when).total_seconds()
        if seconds < -CLOCK_SKEW_S:
            warnings.append(msg("msg.future", label=label))
            return None
        return max(0, round(seconds))

    def health(self):
        """Is the system watching: the paper engine's lag behind now, each whitelisted chain's feed, the follower's report.

        Only states, ages, counts and times leave the server. The feed's error text (`errors.last`) is never read: it
        carries URLs and addresses. Chains outside HEALTH_CHAINS are left out.
        """
        def load():
            raw = object_value(read_json(self.paths.status), "status")
            engine = object_value(raw.get("engine"), "engine")
            engine_at = moment(engine["ts"] if finite(engine.get("ts")) else engine.get("iso"))
            snapshot_at = moment(raw["generated_at"] if finite(raw.get("generated_at")) else raw.get("generated_iso"))
            warnings = []
            lag = self.age(engine_at, msg("label.paper_engine"), warnings)
            snapshot_age = self.age(snapshot_at, msg("label.snapshot"), warnings)
            feeds = raw.get("feeds")
            if not isinstance(feeds, dict):
                warnings.append(msg("msg.not_object", label="feeds"))
                feeds = {}
            chains = [feed_health(chain, feeds[chain], snapshot_age) for chain in HEALTH_CHAINS if chain in feeds]
            # A time in the future (beyond CLOCK_SKEW_S) proves nothing about being alive, and a snapshot stamped in
            # the future cannot vouch for the engine time inside it either: unknown, cause "clock" (UI-T10 R3).
            if lag is None or snapshot_age is None:
                lag, state, cause = None, "unknown", "clock"
            elif lag <= ENGINE_SLOW_S:
                state, cause = "ok", None
            else:
                state = "stopped" if lag > ENGINE_STOPPED_S else "slow"
                # Why it is behind, when that is known: the runner stopped writing, or a feed is down.
                cause = "snapshot" if snapshot_age > SNAPSHOT_OLD_S else (
                    "feed" if any(row["state"] == "down" for row in chains) else None)
            live = {"state": "unknown", "report_age_seconds": None, "data_iso": None, "cause": None}
            try:
                report_at = moment(object_value(read_json(self.paths.live_status), "live_status").get("ts"))
                age = self.age(report_at, msg("label.live_position"), warnings)
                live = {"state": "unknown" if age is None else "stale" if age > LIVE_STALE_S else "ok",
                        "report_age_seconds": age, "data_iso": iso(report_at), "cause": "clock" if age is None else None}
            except DataError as exc:
                warnings.append(msg("msg.follower_unknown", error=exc.message))
            states = {state, live["state"], *(row["state"] for row in chains)}
            overall = "bad" if states & {"stopped", "down"} else "warn" if states - {"ok"} or not chains else "ok"
            return available({"overall": overall,
                              "engine": {"state": state, "lag_seconds": lag, "data_iso": iso(engine_at),
                                         "snapshot_age_seconds": snapshot_age, "cause": cause},
                              "chains": chains, "live": live}, warnings)
        return section(load)

    def decisions(self):
        def load():
            raw = object_value(read_json(self.paths.decisions), "decisions")
            if not isinstance(raw.get("items"), list):
                raise DataError(msg("msg.not_array", label="decisions.items"))
            items, warnings = [], []
            for row in raw["items"]:
                object_value(row, msg("label.decision_item"))
                if not isinstance(row.get("owner_action"), bool):
                    raise DataError(msg("msg.not_bool", label="owner_action"))
                # Optional; missing means "now" so nothing the owner must see is hidden by default.
                priority = row.get("priority", "now")
                if priority not in ("now", "later"):
                    warnings.append(msg("msg.bad_priority", id=str(row.get("id"))))
                    priority = "now"
                # kind / title / note may be bilingual ({"zh": …, "en": …}); the id is an internal reference.
                items.append({"id": text_value(row.get("id"), "id"),
                              **{key: local_text(row.get(key), key) for key in ("kind", "title", "note")},
                              "owner_action": row["owner_action"], "priority": priority})
            items.sort(key=lambda row: not row["owner_action"])
            return available({"updated": text_value(raw.get("updated"), "updated"), "items": items}, warnings)
        return section(load)

    def observe(self):
        """Candidate-pool observation (UI-T13): a separate paper process that spends nothing and touches no slot."""
        def load():
            raw = object_value(read_json(self.paths.observe_status), "observe status")
            if raw.get("observation_only") is not True:
                raise DataError(msg("msg.not_observation"))
            if not isinstance(raw.get("episodes"), list):
                raise DataError(msg("msg.not_array", label="episodes"))
            freshness, warnings = self.freshness(raw.get("ts"), OBSERVE_STALE_S, msg("label.observe"))
            selection = raw.get("selection") if isinstance(raw.get("selection"), dict) else {}
            episodes, skipped = [], 0
            for item in raw["episodes"]:
                try:
                    episode, bad_books = observe_episode(item, selection, warnings)
                except DataError:
                    skipped += 1
                    continue
                skipped += bad_books
                episodes.append(episode)
            if skipped:
                warnings.append(msg("msg.observe_skipped", n=skipped))
            # The same odd counter can show up in several pools: say it once.
            seen, unique = set(), []
            for warning in warnings:
                key = json.dumps(warning, sort_keys=True, ensure_ascii=False)
                if key not in seen:
                    seen.add(key)
                    unique.append(warning)
            warnings[:] = unique
            # Accounts that stopped first, then pools still running (in admission order), then retired ones (newest first).
            running = sorted((e for e in episodes if e["status"] == "active"), key=lambda e: e["entered_iso"] or "")
            retired = sorted((e for e in episodes if e["status"] != "active"), key=lambda e: e["retired_iso"] or "", reverse=True)
            episodes = sorted(running + retired, key=lambda e: not e["stopped"])
            def counts(value, label):
                return count_sum(value.values(), label, warnings) if isinstance(value, dict) else 0
            active = [e for e in episodes if e["status"] == "active"]
            read_errors, failed_scans = counts(raw.get("errors"), "label.observe_errors"), counts(raw.get("failed_scans"), "label.observe_scans")
            return available({"since": optional_time(raw.get("since")), "freshness": freshness,
                              "episodes": episodes, "summary": observe_summary(episodes, warnings),
                              "active": len(active), "retired": len(episodes) - len(active),
                              "stopped": sum(e["stopped"] for e in episodes),
                              "max_days": max((e["days"] for e in active if e["days"] is not None), default=None),
                              "read_errors": read_errors, "failed_scans": failed_scans},
                             warnings)
        return section(load)

    def oos(self):
        """Main slot, old vs new rules out of sample (UI-T13); a hand-copied file, so a missing one just says so."""
        def load():
            raw = object_value(read_json(self.paths.main_oos), "main_oos")
            if raw.get("schema") != MAIN_OOS_SCHEMA:
                raise DataError(msg("msg.oos_schema"))
            return available(main_oos_v1(raw))
        return section(load)

    def tournament(self):
        def load():
            try:
                self.paths.tournament.stat()
            except FileNotFoundError:
                return available({"ready": False, "message": text(msg("msg.tournament_pending")),
                                  "message_t": msg("msg.tournament_pending"), "results": None})
            except OSError as exc:
                raise DataError(msg("msg.unreadable", name="tournament.json", error=exc.__class__.__name__)) from exc
            raw = read_json(self.paths.tournament)
            if isinstance(raw, dict) and raw.get("schema") == TOURNAMENT_SCHEMA:
                result = tournament_v1(raw)
                message = msg("msg.tournament_title", title=result["title"], date=result["as_of"][:10])
                return available({"ready": True, "message": text(message), "message_t": message, "results": result})
            message = msg("msg.tournament_raw")
            return available({"ready": True, "message": text(message), "message_t": message, "results": raw})
        return section(load)
