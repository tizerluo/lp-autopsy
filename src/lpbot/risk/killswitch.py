"""Kill switch (architecture spec §5.2). Every threshold is read from risk_cfg["kill"] — nothing is hard-coded here.

Semantics
- Comparators follow the table: drops / liquidity drop / drawdown / durations use `>=`; costs, taxes, deviations, ops use `>`.
- Condition triggers are *active* while true. `evaluate` emits one KillEvent when a trigger becomes active and one
  KillEvent with level NONE and detail "CLEARED: ..." when it stops; nothing while the state is unchanged.
  Alert-only triggers (stable_depeg_alert) are emitted with level NONE and detail "ALERT: ...".
- `liquidity_drop` (replaces the old single-burn pulse, which fired on normal market-maker churn / JIT liquidity): active
  in-range liquidity must stay >= `share` below the time-weighted median of the trailing `baseline_window_s` (taken
  BEFORE the last `hold_s`) for `hold_s` continuous seconds. Mint/burn churn that reverts within hold_s never fires.
- Any new EXIT_SLOT event starts the slot cooldown (cooldown_after_exit_s). Token-status exits additionally *hold* the
  slot until `resume_slot(slot, by="owner")`. HALT_ALL is sticky until `reset_halt(by="owner")`.
- The weekly satellite stop (NO_REMINT) lasts until the next Monday 00:00 UTC.
- Clear hysteresis (C79, `clear_hysteresis`): listed triggers, once active, clear only at <= (1 - frac) x threshold.
- Level of a slot = max(active triggers that apply, EXIT_SLOT while in cooldown/held, HALT_ALL when halted).
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from lpbot.risk.observations import Observations, PortfolioObs, Point, SlotObs
from lpbot.types import KillEvent, KillLevel

DAY = 86400
EPS = 1e-9
NY = ZoneInfo("America/New_York")
_RANK = {KillLevel.NONE: 0, KillLevel.FREEZE: 1, KillLevel.NO_REMINT: 2, KillLevel.EXIT_SLOT: 3, KillLevel.HALT_ALL: 4}
def _utc_ts(v) -> int:
    """'2026-10-22T06:00:00Z' (or a YAML datetime; naive = UTC) -> epoch seconds."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v)
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (occurrence - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    edge = date(year + (month == 12), 1 if month == 12 else month + 1, 1) - timedelta(days=1)
    return edge - timedelta(days=(edge.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    return d + timedelta(days=1 if d.weekday() == 6 else -1 if d.weekday() == 5 else 0)


def _easter(year: int) -> date:
    # Gregorian computus; NYSE Good Friday is two days earlier.
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day0 = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day0 + 1)


def us_equity_holidays(year: int) -> set[date]:
    """Full-day regular NYSE closures needed for calendar re-entry, computed offline."""
    return {
        # NYSE does not close on the preceding Friday for a Saturday New Year's Day.
        date(year, 1, 2) if date(year, 1, 1).weekday() == 6 else date(year, 1, 1),
        _nth_weekday(year, 1, 0, 3),       # MLK day
        _nth_weekday(year, 2, 0, 3),       # Presidents day
        _easter(year) - timedelta(days=2), # Good Friday
        _last_weekday(year, 5, 0),         # Memorial day
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),       # Labor day
        _nth_weekday(year, 11, 3, 4),      # Thanksgiving
        _observed(date(year, 12, 25)),
    }


def next_us_equity_reentry(event_ts: int) -> int:
    """First regular NYSE opening after the event, plus one hour, including NY DST."""
    event = datetime.fromtimestamp(event_ts, timezone.utc)
    day = event.astimezone(NY).date()
    for _ in range(370):
        opening = datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY)
        if day.weekday() < 5 and day not in us_equity_holidays(day.year) and opening.astimezone(timezone.utc) > event:
            return int((opening + timedelta(hours=1)).timestamp())
        day += timedelta(days=1)
    raise ValueError("could not find US equity re-entry session")


# token-status exits park the slot until the owner resumes it (table: "槽暂停，等业主处理")
HOLD_TRIGGERS = {"token_paused", "token_frozen", "token_blacklisted", "token_implementation_changed",
                 "sell_tax_max", "top10_holder_jump_pp_1h"}


def _ge(x: float, t: float) -> bool:
    return x >= t - EPS


def _gt(x: float, t: float) -> bool:
    return x > t + EPS


def next_monday_utc(ts: int) -> int:
    """First Monday 00:00 UTC strictly after ts."""
    dt = datetime.fromtimestamp(ts, timezone.utc)
    day0 = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    nxt = day0 + timedelta(days=7 - dt.weekday())
    return int(nxt.timestamp())


def week_start_utc(ts: int) -> int:
    dt = datetime.fromtimestamp(ts, timezone.utc)
    return int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()) - dt.weekday() * DAY


def _upto(points: list[Point], now: int) -> list[Point]:
    return sorted((p for p in points if p[0] <= now), key=lambda p: p[0])      # stable: same-ts order is kept


def drop_24h(points: list[Point], now: int) -> float | None:
    """Fractional drop of the latest point vs the latest point at least 24h older (None = not enough history)."""
    pts = _upto(points, now)
    if not pts:
        return None
    ref = [p for p in pts if p[0] <= now - DAY]
    if not ref or ref[-1][1] <= 0:
        return None
    return 1.0 - pts[-1][1] / ref[-1][1]


def drop_from_7d_high(points: list[Point], now: int) -> float | None:
    pts = [p for p in _upto(points, now) if p[0] >= now - 7 * DAY]
    if not pts:
        return None
    hi = max(p[1] for p in pts)
    return None if hi <= 0 else 1.0 - pts[-1][1] / hi


@dataclass
class _SlotState:
    klass: str = ""
    chain: str = ""
    cooldown_until: int = 0
    held: bool = False
    over_since: int | None = None
    last_events: list[KillEvent] = field(default_factory=list)


class KillSwitch:
    def __init__(self, risk_cfg: dict, satellite_slots: tuple[str, ...] = ("satellite",)):
        cfg = copy.deepcopy(risk_cfg)
        self.k: dict = cfg["kill"]
        self.cooldown_s: int = int(cfg["cooldown_after_exit_s"])
        self.satellite_slots = tuple(satellite_slots)
        self._slots: dict[str, _SlotState] = {}
        self._active: dict[tuple[str, str], KillEvent] = {}
        self._now = 0
        self._peak: float | None = None
        self._peak_reset_at: int | None = None
        self._last_equity: float | None = None
        self._halt_event: KillEvent | None = None
        self._sat_event: KillEvent | None = None
        self._sat_until = 0
        self._drawdown_alert: dict | None = None
        self._live_peak: float | None = None
        self._live_equity: float | None = None
        self._live_exit: KillEvent | None = None
        since = self.k.get("risk_layers_since")
        self._layers_since = None if since is None else _utc_ts(since)
        if self._layers_since is not None:
            threshold = self.k.get("live_slot_drawdown_exit", .12)
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 < threshold < 1:
                raise ValueError("kill.live_slot_drawdown_exit must be a fraction strictly between 0 and 1")
        self.log: list[KillEvent] = []                 # every emitted event (the kill_log)

    def layers_active(self, now: int) -> bool:
        return self._layers_since is not None and now >= self._layers_since

    @property
    def drawdown_alert(self) -> dict | None:
        return copy.deepcopy(self._drawdown_alert)

    def observe_live_slot(self, slot: str, now: int, equity: float | None) -> KillEvent | None:
        """Logical-slot equity already includes active-pool offsets; never use backup/shadow-book peaks."""
        if not self.layers_active(now) or equity is None or not math.isfinite(equity):
            return None
        self._live_equity = equity
        self._live_peak = equity if self._live_peak is None else max(self._live_peak, equity)
        if self._live_peak <= 0 or self.is_held(slot):
            return None
        dd = 1 - equity / self._live_peak
        threshold = self.k.get("live_slot_drawdown_exit", .12)
        if not _ge(dd, threshold):
            return None
        event = self.trigger_exit(slot, now, "live_slot_drawdown_exit", dd, threshold, hold=True, cooldown=False,
                                  detail=f"live slot {slot}: equity USD {equity:.8g}, peak USD {self._live_peak:.8g}, "
                                         f"drawdown {dd:.2%}; owner resume-slot {slot} required")
        self._live_exit = event
        return event

    # ------------------------------------------------------------------ state queries
    def _st(self, slot: str) -> _SlotState:
        return self._slots.setdefault(slot, _SlotState())

    def _is_satellite(self, slot: str) -> bool:
        return slot in self.satellite_slots or self._st(slot).klass == "meme"

    def _applies(self, scope: str, slot: str) -> bool:
        if scope == "*":
            return True
        kind, _, name = scope.partition(":")
        if kind == "slot":
            return name == slot
        if kind == "chain":
            return self._st(slot).chain == name
        if kind == "sat":
            return self._is_satellite(slot)
        return False

    def level(self, slot: str, now: int | None = None) -> KillLevel:
        now = self._now if now is None else now
        if self._halt_event is not None:
            return KillLevel.HALT_ALL
        lv = KillLevel.NONE
        for (scope, _t), ev in self._active.items():
            if ev.trigger == "portfolio_drawdown_halt" and self._halt_event is None:
                continue  # owner reset is effective immediately; the next evaluation emits CLEARED
            if self._applies(scope, slot) and _RANK[ev.level] > _RANK[lv]:
                lv = ev.level
        st = self._slots.get(slot)
        if st and (st.held or now < st.cooldown_until) and _RANK[KillLevel.EXIT_SLOT] > _RANK[lv]:
            lv = KillLevel.EXIT_SLOT
        return lv

    def can_open(self, slot: str, now: int | None = None) -> bool:
        """A new position may be opened only with no active trigger, no cooldown/hold, no halt."""
        return self.level(slot, now) == KillLevel.NONE

    def is_soft_pool_alert(self, pool: str, now: int | None = None) -> bool:
        """Whether a live R1 pool-drop episode blocks entering this pool, but not its re-mint."""
        now = self._now if now is None else now
        for trigger in ("liquidity_drop", "tvl_drop_24h"):
            ev = self._active.get((f"slot:{pool}", trigger))
            if ev is not None and ev.level == KillLevel.NONE and ev.detail.startswith("ALERT: pool_drop_soft "):
                cfg = self.k.get("pool_drop_soft") or {}
                since = cfg.get("since")
                if since is not None and now >= _utc_ts(since):
                    return True
        return False

    def entry_restricted(self, pool: str, now: int | None = None) -> bool:
        """KS-only candidate-entry restriction, independent of legacy hard kill level.

        This is intentionally separate from ``can_open``: a central owner/manual switch guard must still notice a
        concurrent R1 soft alert when another hard trigger has already made ``can_open`` false. Calendar applicability
        uses the pool class/chain most recently observed by ``evaluate``; an engine has populated that cache before it
        offers a pool as a switch candidate.
        """
        now = self._now if now is None else now
        if self.is_soft_pool_alert(pool, now):
            return True
        st = self._slots.get(pool)
        return bool(st is not None and self._calendar_event(now, pool, st.klass, st.chain) is not None)

    def can_enter(self, pool: str, now: int | None = None) -> bool:
        """A candidate switch/open gate. R1/R2 entry restrictions never block re-minting an existing pool."""
        return self.can_open(pool, now) and not self.entry_restricted(pool, now)

    def can_remint(self, slot: str, now: int | None = None) -> bool:
        """Re-mints are blocked at NO_REMINT and above (FREEZE blocks every new action)."""
        return self.level(slot, now) == KillLevel.NONE

    def cooldown_until(self, slot: str) -> int:
        return self._st(slot).cooldown_until

    def last_events(self, slot: str) -> list[KillEvent]:
        return list(self._st(slot).last_events)

    def is_held(self, slot: str) -> bool:
        state = self._slots.get(slot)
        return bool(state and state.held)

    def trigger_exit(self, slot: str, now_ts: int, trigger: str, value: float, threshold: float, *,
                     hold: bool = False, cooldown: bool = True, detail: str | None = None) -> KillEvent:
        """Paper management exit pulse using the same cooldown / owner-held state as evaluated kills."""
        self._now = int(now_ts)
        state = self._st(slot)
        if cooldown:
            state.cooldown_until = max(state.cooldown_until, now_ts + self.cooldown_s)
        if hold:
            state.held = True
        event = KillEvent(now_ts, slot, trigger, KillLevel.EXIT_SLOT, value, threshold,
                          detail if detail is not None else f"{trigger}: USD value {value:.8g}, line {threshold:.8g}"
                          + ("; owner resume required" if hold else ""))
        state.last_events.append(event)
        self.log.append(event)
        return event

    @property
    def halted(self) -> bool:
        return self._halt_event is not None

    # ------------------------------------------------------------------ owner actions
    def reset_halt(self, by: str) -> None:
        """Owner-only. Clears HALT_ALL and re-bases the drawdown peak to the latest equity."""
        if by != "owner":
            raise PermissionError("HALT_ALL can only be reset by the owner")
        self._halt_event = None
        self._peak = self._last_equity
        self._peak_reset_at = self._now
        if self._drawdown_alert is not None:
            self._active.pop(("*", "portfolio_drawdown_alert"), None)
            self.log.append(KillEvent(self._now, None, "portfolio_drawdown_alert", KillLevel.NONE, None,
                                      self._drawdown_alert["threshold"], "CLEARED: portfolio_drawdown_alert; owner reset-halt"))
        self._drawdown_alert = None

    def resume_slot(self, slot: str, by: str) -> None:
        """Owner-only. Releases a slot held after a token-status exit (cooldown still applies)."""
        if by != "owner":
            raise PermissionError("held slots can only be resumed by the owner")
        self._st(slot).held = False
        if self._live_exit is not None and self._live_exit.slot == slot:
            self._live_peak = self._live_equity
            self._live_exit = None

    # ------------------------------------------------------------------ evaluation
    def evaluate(self, now_ts: int, obs: Observations) -> list[KillEvent]:
        self._now = now_ts
        cur: dict[tuple[str, str], KillEvent] = {}
        pulses: list[KillEvent] = []
        for name, st in self._slots.items():
            if name not in obs.slots:
                # C97: a slot left out of an evaluation has its triggers CLEARED below, so its exit-quote episode ends
                # too; a stale over_since would let a later excess exit at once on the old start (Codex C79 R3)
                st.over_since = None
        for name, so in obs.slots.items():
            st = self._st(name)
            st.klass, st.chain = so.klass, so.chain or st.chain
            self._eval_slot(now_ts, name, so, st, cur, pulses)
        self._eval_stables(now_ts, obs, cur)
        self._eval_portfolio(now_ts, obs.portfolio, cur)
        self._eval_ops(now_ts, obs.portfolio, cur)

        events: list[KillEvent] = []
        for key, ev in cur.items():
            old = self._active.get(key)
            if old is None or ev.level != old.level or (ev.level == KillLevel.HALT_ALL and ev is not old):
                # A fresh halt after an owner reset is a new episode even if no evaluation cleared the old key.
                events.append(ev)
        for key, old in self._active.items():
            if key not in cur:
                detail = (f"CLEARED: ALERT: pool_drop_soft {old.trigger}" if old.detail.startswith("ALERT: pool_drop_soft ")
                          else f"CLEARED: {old.trigger}")
                events.append(KillEvent(now_ts, old.slot, old.trigger, KillLevel.NONE, None, old.threshold,
                                        detail))
        self._active = cur
        events += pulses

        for ev in events:
            if ev.level == KillLevel.EXIT_SLOT and ev.slot is not None and ev.trigger != "event_calendar_exit":
                st = self._st(ev.slot)
                st.cooldown_until = max(st.cooldown_until, ev.ts + self.cooldown_s)
                if ev.trigger in HOLD_TRIGGERS:
                    st.held = True
            if ev.slot is not None:
                self._st(ev.slot).last_events.append(ev)
        self.log.extend(events)
        return events

    # ------------------------------------------------------------------ rules
    def _put(self, cur, scope: str, ev: KillEvent) -> None:
        cur[(scope, ev.trigger)] = ev

    def _keep(self, now: int, cur, scope: str, trigger: str, value: float | None, thr: float,
              listed: str | None = None) -> bool:
        """C79 clear hysteresis: from clear_hysteresis.since on, a listed trigger that was active at the previous
        evaluation stays active (same event: no CLEARED, no new event, no cooldown re-start) while its value is still
        above (1 - frac) x threshold. A missing value clears as before. `listed` = the trigger whose listing applies
        (a companion follows its parent). Returns True when the trigger was kept."""
        frac = self._hy_frac(now, listed or trigger)
        old = self._active.get((scope, trigger))
        if old is None or value is None or frac is None or not value > thr * (1.0 - frac) + EPS:
            return False
        cur[(scope, trigger)] = old
        return True

    def _hy_frac(self, now: int, trigger: str) -> float | None:
        """The C79 clear band of `trigger` at `now` (None = no hysteresis: off, before since, or not listed)."""
        for key in ("clear_hysteresis", "price_clear_hysteresis"):
            hy = self.k.get(key) or {}
            since = hy.get("since")
            if since is not None and now >= _utc_ts(since) and trigger in (hy.get("triggers") or ()):
                return float(hy.get("frac", 0.0))
        return None

    def _pool_drop_soft(self, now: int, klass: str, trigger: str) -> bool:
        cfg = self.k.get("pool_drop_soft") or {}
        since = cfg.get("since")
        return (since is not None and now >= _utc_ts(since) and klass in (cfg.get("classes") or ())
                and trigger in (cfg.get("triggers") or ()))

    def _calendar_event(self, now: int, pool: str, klass: str, chain: str) -> dict | None:
        cfg = self.k.get("event_calendar") or {}
        since = cfg.get("since")
        if since is None or now < _utc_ts(since) or klass != "stock" or chain != "robinhood":
            return None
        for item in cfg.get("events") or ():
            if not isinstance(item, dict) or item.get("pool") != pool:
                continue
            ts = item.get("ts_utc")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                event_ts = int(ts)
            elif ts is not None:
                event_ts = _utc_ts(ts)
            else:
                continue
            pre_exit = int(cfg.get("pre_exit_s", 1800))
            reentry = next_us_equity_reentry(event_ts)
            if event_ts - pre_exit <= now < reentry:
                return {"event_ts": event_ts, "reentry_ts": reentry, "kind": str(item.get("kind", "event")),
                        "source": str(item.get("source", ""))}
        return None

    def next_calendar_transition(self, now: int) -> int | None:
        """Next R2 activation or release boundary after ``now`` for an engine timer; no I/O or clock access."""
        cfg = self.k.get("event_calendar") or {}
        since = cfg.get("since")
        if since is None:
            return None
        since_ts = _utc_ts(since)
        choices: list[int] = []
        for item in cfg.get("events") or ():
            if not isinstance(item, dict) or not isinstance(item.get("pool"), str) or not item["pool"].startswith("robinhood:0x"):
                continue
            ts = item.get("ts_utc")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                event_ts = int(ts)
            elif ts is not None:
                event_ts = _utc_ts(ts)
            else:
                continue
            start = max(since_ts, event_ts - int(cfg.get("pre_exit_s", 1800)))
            reentry = next_us_equity_reentry(event_ts)
            if reentry <= start:
                continue
            if now < start:
                choices.append(start)
            elif now < reentry:
                choices.append(reentry)
        return min(choices, default=None)

    def _eval_slot(self, now: int, name: str, so: SlotObs, st: _SlotState, cur, pulses) -> None:
        k, scope = self.k, f"slot:{name}"
        kc = k[so.klass]

        def ev(trigger, level, value, thr, detail=""):
            return KillEvent(now, name, trigger, level, value, thr, detail)

        # Scheduled Robinhood stock event: a planned exit has no 72h cooldown, but remains an EXIT_SLOT gate until
        # the next regular NYSE open plus one hour. Config is static/offline; no calendar networking occurs here.
        calendar = self._calendar_event(now, name, so.klass, so.chain)
        if calendar is not None:
            self._put(cur, scope, ev("event_calendar_exit", KillLevel.EXIT_SLOT, float(calendar["event_ts"]),
                                     float(calendar["reentry_ts"]),
                                     f"event calendar {calendar['kind']}: planned exit; re-entry after {calendar['reentry_ts']}"))

        # price drops -> exit
        d24 = drop_24h(so.prices, now)
        if d24 is not None and _ge(d24, kc["drop_24h"]):
            self._put(cur, scope, ev("drop_24h", KillLevel.EXIT_SLOT, d24, kc["drop_24h"], f"{so.klass} 24h drop {d24:.2%}"))
        else:
            self._keep(now, cur, scope, "drop_24h", d24, kc["drop_24h"])
        d7 = drop_from_7d_high(so.prices, now)
        if d7 is not None and _ge(d7, kc["drop_from_7d_high"]):
            self._put(cur, scope, ev("drop_from_7d_high", KillLevel.EXIT_SLOT, d7, kc["drop_from_7d_high"],
                                     f"{so.klass} drop from 7d high {d7:.2%}"))
        else:
            self._keep(now, cur, scope, "drop_from_7d_high", d7, kc["drop_from_7d_high"])

        # exit quote cost: no-remint immediately, exit after continuous exit_quote_bps_exit_after_s. From
        # exit_quote_fresh_reading_since on (C89), a quoted reading (exit_cost_ts set: the hourly injected quote) times
        # the excess on READING times: exit needs a reading taken >= exit_after_s after the first reading over the
        # threshold that is still over. Before it the timer ran on evaluation times, and one stale reading carried
        # over a 15-minute evaluation grid could reach the hour on its own (E17, C83). Fail-safe: with no fresh
        # reading (refresh failing, pool dropped from the refresh) the excess still exits at 2x exit_after_s
        thr = k["exit_quote_bps_no_remint"]
        fs = k.get("exit_quote_fresh_reading_since")
        fresh = so.exit_cost_ts is not None and fs is not None and now >= _utc_ts(fs)
        if so.exit_cost_bps is not None and _gt(so.exit_cost_bps, thr):
            at = int(so.exit_cost_ts) if fresh else now
            since = so.exit_cost_over_since if so.exit_cost_over_since is not None else (
                st.over_since if st.over_since is not None else at)
            if (st.over_since is not None and so.exit_cost_over_since is not None
                    and (scope, "exit_quote_bps_no_remint") in self._active
                    and self._hy_frac(now, "exit_quote_bps_no_remint") is not None):
                # C79: an episode kept through the band keeps its start (only while it is still active: a cleared
                # episode, e.g. the slot omitted from an evaluation, must not be revived)
                since = min(since, st.over_since)
            st.over_since = since
            self._put(cur, scope, ev("exit_quote_bps_no_remint", KillLevel.NO_REMINT, so.exit_cost_bps, thr,
                                     f"exit cost {so.exit_cost_bps:.0f}bp"))
            hold = k["exit_quote_bps_exit_after_s"]
            if at - since >= hold or (fresh and now - since >= 2 * hold):
                stale = at - since < hold
                span = now - since if stale else at - since
                self._put(cur, scope, ev("exit_quote_bps_exit_after_s", KillLevel.EXIT_SLOT, float(span), float(hold),
                                         f"exit cost {so.exit_cost_bps:.0f}bp for {span}s"
                                         + (" (no fresh reading: 2x fail-safe)" if stale else "")))
        elif self._keep(now, cur, scope, "exit_quote_bps_no_remint", so.exit_cost_bps, thr):
            # C79: a reading just under the threshold (E17: 155 -> 147bp) keeps the no-remint and its exit timer
            # (over_since) running; escalating to EXIT still needs a reading over the threshold. An exit already
            # active stays with it
            self._keep(now, cur, scope, "exit_quote_bps_exit_after_s", so.exit_cost_bps, thr,
                       listed="exit_quote_bps_no_remint")
        else:
            st.over_since = None

        # token status
        t = so.token
        for flag, trig in ((t.paused, "token_paused"), (t.frozen, "token_frozen"), (t.blacklisted, "token_blacklisted"),
                           (t.implementation_changed, "token_implementation_changed")):
            if flag:
                self._put(cur, scope, ev(trig, KillLevel.EXIT_SLOT, 1.0, None, trig))
        if so.klass == "meme":
            if t.sell_tax is not None and _gt(t.sell_tax, k["sell_tax_max"]):
                self._put(cur, scope, ev("sell_tax_max", KillLevel.EXIT_SLOT, t.sell_tax, k["sell_tax_max"],
                                         f"sell tax {t.sell_tax:.2%}"))
            pts = [p for p in _upto(so.top10_pct, now) if p[0] >= now - 3600]
            if len(pts) >= 2:
                jump = max(p[1] for p in pts) - min(p[1] for p in pts)
                if _gt(jump, k["top10_holder_jump_pp_1h"]):
                    self._put(cur, scope, ev("top10_holder_jump_pp_1h", KillLevel.EXIT_SLOT, jump,
                                             k["top10_holder_jump_pp_1h"], f"top10 moved {jump:.1f}pp in 1h"))

        # pool anomalies
        tv = drop_24h(so.tvl, now)
        if tv is not None and _ge(tv, k["tvl_drop_24h"]):
            soft = self._pool_drop_soft(now, so.klass, "tvl_drop_24h")
            self._put(cur, scope, ev("tvl_drop_24h", KillLevel.NONE if soft else KillLevel.EXIT_SLOT, tv, k["tvl_drop_24h"],
                                     ("ALERT: pool_drop_soft tvl_drop_24h; " if soft else "") + f"TVL -{tv:.1%} in 24h"))
        else:
            kept = self._keep(now, cur, scope, "tvl_drop_24h", tv, k["tvl_drop_24h"])  # C79 (E21: 40.03 / 39.91 / 40.07 %)
            # When R1 turns on during the legacy C79 clear band, carry the episode as the one soft-alert episode
            # rather than retaining its old EXIT level. The historic cooldown remains, but never gets extended.
            if kept and self._pool_drop_soft(now, so.klass, "tvl_drop_24h"):
                old = self._active.get((scope, "tvl_drop_24h"))
                if old is not None and old.level != KillLevel.NONE:
                    self._put(cur, scope, ev("tvl_drop_24h", KillLevel.NONE, tv, k["tvl_drop_24h"],
                                             f"ALERT: pool_drop_soft tvl_drop_24h; TVL -{tv:.1%} in 24h"))
        drop = self._liquidity_drop(now, so.active_liq)
        if drop is not None:
            ld = k["liquidity_drop"]
            soft = self._pool_drop_soft(now, so.klass, "liquidity_drop")
            self._put(cur, scope, ev("liquidity_drop", KillLevel.NONE if soft else KillLevel.EXIT_SLOT, drop, ld["share"],
                                     ("ALERT: pool_drop_soft liquidity_drop; " if soft else "") + f"active liquidity {drop:.1%} below its {ld['baseline_window_s']}s median "
                                     f"for >= {ld['hold_s']}s"))

        # anchor deviation (stock only): continuous for anchor_deviation_s -> no re-mint, alert
        if so.klass == "stock" and so.anchor_dev:
            pts = _upto(so.anchor_dev, now)
            run_start = None
            for ts, dev in reversed(pts):
                if _gt(abs(dev), k["anchor_deviation"]):
                    run_start = ts
                else:
                    break
            if run_start is not None and now - run_start >= k["anchor_deviation_s"]:
                self._put(cur, scope, ev("anchor_deviation", KillLevel.NO_REMINT, abs(pts[-1][1]), k["anchor_deviation"],
                                         f"ALERT: sister-pool deviation > {k['anchor_deviation']:.1%} for {now - run_start}s"))

    def _liquidity_drop(self, now: int, pts_in: list[Point]) -> float | None:
        """Smallest relative drop of the active liquidity over the last hold_s seconds, if every moment of that window
        (and the current value) is >= `share` below the baseline median; else None (also None without enough history)."""
        ld = self.k["liquidity_drop"]
        share, hold, base_w = ld["share"], ld["hold_s"], ld["baseline_window_s"]
        pts = _upto(pts_in, now)
        t_hold = now - hold
        if not pts or pts[0][0] > t_hold:
            return None

        def segments(lo: int, hi: int) -> list[tuple[float, int]]:      # (value, duration) of the step function in [lo, hi]
            out = []
            for i, (t, v) in enumerate(pts):
                end = pts[i + 1][0] if i + 1 < len(pts) else hi
                a, b = max(t, lo), min(end, hi)
                if b > a:
                    out.append((v, b - a))
            return out
        base = segments(max(pts[0][0], now - base_w), t_hold)
        if not base:
            last = [v for t, v in pts if t <= t_hold]
            base = [(last[-1], 1)]
        total, acc, med = sum(w for _, w in base), 0, None
        for v, w in sorted(base):
            acc += w
            if acc >= total / 2:
                med = v
                break
        if not med or med <= 0:
            return None
        recent = segments(t_hold, now) + [(pts[-1][1], 1)]               # the current value always counts
        drops = [1.0 - v / med for v, _ in recent]
        worst = min(drops)
        return worst if _ge(worst, share) else None

    def _eval_stables(self, now: int, obs: Observations, cur) -> None:
        k = self.k
        devs = {key: abs(p - 1.0) for key, p in obs.portfolio.stable_prices.items()}
        if not devs:
            return
        worst_key = max(devs, key=devs.get)
        if _gt(devs[worst_key], k["stable_depeg_alert"]):
            cur[("*", "stable_depeg_alert")] = KillEvent(now, None, "stable_depeg_alert", KillLevel.NONE, devs[worst_key],
                                                         k["stable_depeg_alert"], f"ALERT: {worst_key} off peg {devs[worst_key]:.2%}")
        for name, so in obs.slots.items():
            d = devs.get(so.stable) if so.stable in devs else devs[worst_key]
            if _gt(d, k["stable_depeg_exit"]):
                cur[(f"slot:{name}", "stable_depeg_exit")] = KillEvent(
                    now, name, "stable_depeg_exit", KillLevel.EXIT_SLOT, d, k["stable_depeg_exit"],
                    f"stable off peg {d:.2%}")

    def _eval_portfolio(self, now: int, pf: PortfolioObs, cur) -> None:
        k = self.k
        eq = _upto(pf.equity, now)
        if eq:
            self._last_equity = eq[-1][1]
            # Bug fix, independent of since: an owner reset excludes the entire pre-confirmation history.
            # Before the first reset this is exactly the old full-history peak, including multi-point inputs.
            fresh = eq if self._peak_reset_at is None else [p for p in eq if p[0] > self._peak_reset_at]
            if fresh:
                hi = max(p[1] for p in fresh)
                self._peak = hi if self._peak is None else max(self._peak, hi)
            if self._halt_event is None and self._peak and self._peak > 0:
                dd = 1.0 - eq[-1][1] / self._peak
                if _ge(dd, k["portfolio_drawdown_halt"]):
                    if self.layers_active(now):
                        if self._drawdown_alert is None:
                            self._drawdown_alert = {"ts": now, "drawdown": dd, "peak_usd": self._peak,
                                                    "equity_usd": eq[-1][1], "threshold": k["portfolio_drawdown_halt"]}
                    else:
                        self._halt_event = KillEvent(now, None, "portfolio_drawdown_halt", KillLevel.HALT_ALL, dd,
                                                     k["portfolio_drawdown_halt"], f"drawdown {dd:.2%} from peak {self._peak:.2f}")
            # weekly loss -> stop satellites until next Monday
            if now >= self._sat_until:
                self._sat_event = None
                ws = week_start_utc(now)
                before = [p for p in eq if p[0] <= ws]
                ref = before[-1] if before else next((p for p in eq if p[0] >= ws), None)
                if ref and ref[1] > 0:
                    loss = 1.0 - eq[-1][1] / ref[1]
                    if _ge(loss, k["portfolio_week_loss_satellite_stop"]):
                        self._sat_until = next_monday_utc(now)
                        self._sat_event = KillEvent(now, None, "portfolio_week_loss_satellite_stop", KillLevel.NO_REMINT,
                                                    loss, k["portfolio_week_loss_satellite_stop"],
                                                    f"week loss {loss:.2%}; satellite stop until ts {self._sat_until}")
        if self._halt_event is not None:
            cur[("*", "portfolio_drawdown_halt")] = self._halt_event
        if self._drawdown_alert is not None:
            alert = self._drawdown_alert
            cur[("*", "portfolio_drawdown_alert")] = KillEvent(
                alert["ts"], None, "portfolio_drawdown_alert", KillLevel.NONE, alert["drawdown"], alert["threshold"],
                f"ALERT: portfolio equity USD {alert['equity_usd']:.8g}, peak USD {alert['peak_usd']:.8g}, "
                f"drawdown {alert['drawdown']:.2%}; advisory: do not approve capital increases or new live slots; "
                "existing live slot follows normally; owner reset-halt acknowledgement required")
        if self._sat_event is not None and now < self._sat_until:
            cur[("sat", "portfolio_week_loss_satellite_stop")] = self._sat_event
        elif now >= self._sat_until:
            self._sat_event = None

    def _eval_ops(self, now: int, pf: PortfolioObs, cur) -> None:
        k = self.k

        def put(chain, trig, value, thr, detail):
            cur[(f"chain:{chain}", trig)] = KillEvent(now, None, trig, KillLevel.FREEZE, value, thr,
                                                      f"{chain}: {detail}")
        for chain, ts in pf.feed_last_update.items():
            if _gt(now - ts, k["feed_stale_s"]):
                put(chain, "feed_stale_s", float(now - ts), float(k["feed_stale_s"]), f"feed stale {now - ts}s")
        for chain, d in pf.rpc_price_disagreement.items():
            if _gt(d, k["rpc_price_disagreement"]):
                put(chain, "rpc_price_disagreement", d, k["rpc_price_disagreement"], f"RPC price disagreement {d:.2%}")
        for chain in pf.gas_price:
            r = pf.gas_ratio(chain)
            if r is not None and _gt(r, k["gas_spike_x"]):
                put(chain, "gas_spike_x", r, float(k["gas_spike_x"]), f"gas {r:.1f}x baseline")
