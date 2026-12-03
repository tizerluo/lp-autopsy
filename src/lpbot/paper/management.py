"""Pure phase-1 management configuration and estimates; callers own timing and action policy.

For a symmetric range with h = half of its log-price width, its centre value is
V = 2 L sqrt(P) (1 - exp(-h/2)), and its dollar gamma is -L/(2 P**1.5).
The small-move expected divergence loss is -0.5 gamma P**2 sigma_day**2 per day:
    loss/hour = V * sigma_day**2 / [192 * (1 - exp(-h/2))].
This is a local, near-centre approximation, not a price forecast. As the range
approaches full range, the daily relative loss approaches sigma_day**2 / 8.
Swap fees/costs are handled separately; quote-token USD volatility is not modelled
by the relative pool-price sigma used here.
"""
from __future__ import annotations

from collections import deque
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from itertools import chain
import math

from lpbot.strategy import decide
from lpbot.strategy.sigma import lagged_sigma
from lpbot.types import Action, KillLevel
from lpbot.paper.ledger import BookKey

HOUR = 3600
LOG_TICK = math.log(1.0001)
PAYBACK_MIN_IN_RANGE_S = 3600
PAYBACK_LOOKBACK_MAX_H = 168
MANAGEMENT_DEFAULTS = {
    "since": None,
    "remint_fallback_since": None,
    "enabled": True,
    "check_every_s": 300,
    "remint": {"oor_wait_s": 1800, "in_range_lazy_frac": None,
               "payback_max_h": 24, "payback_window_h": 24},
    "usd_stop": {"enabled": False, "x": 0.10, "z": 0.20, "a": 0.10, "confirm_checks": 2},
    "slot_ledger_line": {"enabled": False, "y": 0.20},
    "exit_asset": {"main": "quote"},
}


def _merge(base: dict, extra: dict) -> dict:
    result = deepcopy(base)
    for key, value in extra.items():
        result[key] = _merge(result[key], value) if isinstance(result.get(key), dict) and isinstance(value, dict) else deepcopy(value)
    return result


def config_for_slot(raw: dict | None, slot: str) -> dict:
    """Deep-merge a slot override; null slot since inherits the global activation boundary."""
    raw = raw or {}
    common = {key: value for key, value in raw.items() if key != "slots"}
    override = (raw.get("slots") or {}).get(slot) or {}
    result = _merge(_merge(MANAGEMENT_DEFAULTS, common), override)
    global_since, slot_since = common.get("since"), override.get("since")
    global_ts, slot_ts = activation_ts(global_since), activation_ts(slot_since)
    if global_ts is not None and slot_ts is not None and slot_ts < global_ts:
        raise ValueError(f"management.slots.{slot}.since cannot precede global management.since")
    result["since"] = slot_since if global_since is not None and slot_since is not None else global_since
    if not isinstance(result["enabled"], bool):
        raise ValueError(f"management.slots.{slot}.enabled must be a bool")
    return result


def activation_ts(value):
    if value is None:
        return None
    try:
        stamp = value if isinstance(value,datetime) else datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return int((stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp())
    except (TypeError,ValueError,OverflowError):
        raise ValueError("management since must be a UTC timestamp or null") from None


def configs_for_slots(raw: dict, slots) -> dict[str, dict]:
    """Validate overrides even when since is null; a misspelt slot must never silently stay managed."""
    overrides = raw.get("slots") or {}
    if not isinstance(overrides, dict):
        raise ValueError("management.slots must be a mapping")
    unknown = set(overrides) - set(slots)
    if unknown:
        raise ValueError(f"management.slots contains unknown slot names: {sorted(unknown, key=str)}")
    for slot, override in overrides.items():
        if not isinstance(override, dict):
            raise ValueError(f"management.slots.{slot} must be a mapping")
    return {slot: config_for_slot(raw, slot) for slot in slots}


def _nonnegative(value: float, name: str) -> float:
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative")
    return value


def usd_stop_line(baseline: float, peak: float, x: float, z: float, a: float) -> tuple[float, bool]:
    """Design C: the higher of principal protection and an activated peak drawdown line."""
    baseline, peak = _nonnegative(baseline, "baseline"), _nonnegative(peak, "peak")
    x, z, a = (_nonnegative(value, name) for value, name in ((x, "x"), (z, "z"), (a, "a")))
    if baseline <= 0 or x >= 1 or z >= 1:
        raise ValueError("baseline must be positive and x/z must be below 1")
    activation = baseline * (1 + a)
    activated = peak >= activation or math.isclose(peak, activation, rel_tol=1e-12, abs_tol=1e-9)
    principal = baseline * (1 - x)
    return (max(principal, peak * (1 - z)) if activated else principal), activated


def divergence_loss_per_hour(notional: float, sigma_daily: float | None, tick_lower: int, tick_upper: int) -> float | None:
    """Expected local divergence loss for THIS prospective range, in USD/hour; missing sigma stays unknown."""
    notional = _nonnegative(notional, "notional")
    if tick_lower >= tick_upper:
        raise ValueError("invalid range")
    if sigma_daily is None:
        return None
    sigma_daily = _nonnegative(sigma_daily, "sigma_daily")
    fraction = -math.expm1(-(tick_upper - tick_lower) * LOG_TICK / 4)
    return notional * sigma_daily ** 2 / (192 * fraction)


@dataclass(frozen=True)
class PaybackEstimate:
    fee_per_hour: float | None
    divergence_per_hour: float | None
    net_per_hour: float | None
    cost_usd: float | None
    hours: float | None


def estimate_payback(*, fees_usd: float, in_range_seconds: float, notional: float,
                     sigma_daily: float | None, tick_lower: int, tick_upper: int,
                     cost_usd: float | None) -> PaybackEstimate:
    """Use accrual-time USD fees over observed in-range hours; unavailable/nonpositive net has no payback time."""
    fees_usd = _nonnegative(fees_usd, "fees_usd")
    in_range_seconds = _nonnegative(in_range_seconds, "in_range_seconds")
    if cost_usd is not None:
        cost_usd = _nonnegative(cost_usd, "cost_usd")
    fee_rate = fees_usd * HOUR / in_range_seconds if in_range_seconds > 0 else None
    divergence = divergence_loss_per_hour(notional, sigma_daily, tick_lower, tick_upper)
    net = None if fee_rate is None or divergence is None else fee_rate - divergence
    hours = cost_usd / net if cost_usd is not None and net is not None and net > 0 else None
    return PaybackEstimate(fee_rate, divergence, net, cost_usd, hours)


@dataclass
class BookTrail:
    mode: str = "pending"
    changed: int | None = None
    oor_since: int | None = None
    segments: deque = field(default_factory=deque)
    fees: deque = field(default_factory=deque)

    def observe(self, ts: int, mode: str, window_s: float) -> None:
        if self.changed is None:
            self.changed = ts
        if mode != self.mode:
            if ts > self.changed:
                self.segments.append((self.changed, ts, self.mode))
            self.changed, self.mode = ts, mode
        if mode == "out":
            if self.oor_since is None:
                self.oor_since = ts
        else:
            self.oor_since = None
        while self.segments and self.segments[0][1] <= ts - window_s:
            self.segments.popleft()

    def sample(self, ts: int, fees: float, window_s: float) -> None:
        if self.fees and self.fees[-1][0] == ts:
            self.fees[-1] = (ts, fees)
        elif not self.fees or self.fees[-1][1] != fees:
            self.fees.append((ts, fees))
        while len(self.fees) > 1 and self.fees[1][0] <= ts - window_s:
            self.fees.popleft()

    def statistics(self, ts: int, window_s: float, current_fees: float) -> tuple[float, float]:
        # Fee steps are recorded at actual accrual events. Retain the last step at/before the window boundary;
        # do not prorate fee deltas by occupancy or by a partial five-minute sampling cell.
        if not self.fees:
            return 0.0, 0.0
        cutoff = ts - window_s
        first = next((point for point in reversed(self.fees) if point[0] <= cutoff), self.fees[0])
        start, fee_base = max(cutoff, first[0]), first[1]
        seconds = sum(max(0, min(end, ts) - max(begin, start)) for begin, end, mode in self.segments if mode == "in")
        if self.mode == "in" and self.changed is not None:
            seconds += max(0, ts - max(start, self.changed))
        return max(0.0, current_fees - fee_base), float(seconds)

    def in_range_statistics(self, ts: int, window_s: float, lookback_s: float) -> tuple[float, float]:
        """Newest ``window_s`` occupied seconds, using whole accrual steps in the resulting time window.

        Occupancy selects a chronological left boundary, possibly inside a segment. Fee deltas are never
        prorated: as for the wall window, a step exactly at the left boundary is excluded. Gaps contribute
        no seconds but retain actual crossing-swap fees. No observation beyond ``ts`` is used.
        """
        first = next((point for point in self.fees if point[0] <= ts), None)
        if first is None:
            return 0.0, 0.0
        cutoff = max(ts - lookback_s, first[0])
        intervals = reversed(self.segments)
        if self.mode == "in" and self.changed is not None and self.changed < ts:
            # The still-open segment is newer than every closed one.
            intervals = chain(((self.changed, ts, "in"),), intervals)
        seconds, start = 0.0, cutoff
        for begin, end, mode in intervals:
            if end <= cutoff:
                break
            if mode != "in":
                continue
            begin, end = max(begin, cutoff), min(end, ts)
            occupied = max(0, end - begin)
            take = min(occupied, window_s - seconds)
            seconds += take
            if seconds >= window_s:
                start = end - take
                break
        if seconds <= 0:
            return 0.0, 0.0
        fee_base = next((fees for stamp, fees in reversed(self.fees) if stamp <= start), first[1])
        current_fees = next(fees for stamp, fees in reversed(self.fees) if stamp <= ts)
        return max(0.0, current_fees - fee_base), float(seconds)


@dataclass
class Episode:
    baseline: float
    fees_at_entry: float
    gas_at_entry: float
    peak: float
    start: int
    confirmations: int = 0
    last_check: int | None = None
    wallet0: int = 0
    wallet1: int = 0


@dataclass
class SlotLine:
    principal: float | None = None
    armed: bool = True
    held: bool = False


class PositionManagement:
    """Opt-in paper controller. Passive history before since never changes ledger entries or decisions."""

    def __init__(self, engine, raw: dict, diagnostics, configs: dict[str, dict]):
        self.engine, self.diagnostics = engine, diagnostics
        value = raw["since"]
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        self.since = int((stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp())
        self.config = configs
        for slot, cfg in self.config.items():
            self.exit_mode(slot)
            if isinstance(cfg["check_every_s"], bool) or int(cfg["check_every_s"]) != cfg["check_every_s"] or cfg["check_every_s"] <= 0:
                raise ValueError("management.check_every_s must be a positive integer")
            remint, stop, line = cfg["remint"], cfg["usd_stop"], cfg["slot_ledger_line"]
            _nonnegative(remint["oor_wait_s"], "oor_wait_s")
            if remint["payback_window_h"] <= 0 or not math.isfinite(remint["payback_window_h"]):
                raise ValueError("payback_window_h must be positive")
            _nonnegative(remint.get("payback_min_in_range_s", PAYBACK_MIN_IN_RANGE_S), "payback_min_in_range_s")
            lookback = _nonnegative(remint.get("payback_lookback_max_h", PAYBACK_LOOKBACK_MAX_H), "payback_lookback_max_h")
            if lookback <= 0:
                raise ValueError("payback_lookback_max_h must be positive")
            if remint["payback_max_h"] is not None:
                _nonnegative(remint["payback_max_h"], "payback_max_h")
            if remint["in_range_lazy_frac"] is not None and not 0 <= remint["in_range_lazy_frac"] <= 1:
                raise ValueError("in_range_lazy_frac must be between 0 and 1")
            usd_stop_line(1, 1, stop["x"], stop["z"], stop["a"])
            if int(stop["confirm_checks"]) != stop["confirm_checks"] or stop["confirm_checks"] < 1:
                raise ValueError("confirm_checks must be a positive integer")
            if not 0 <= line["y"] < 1:
                raise ValueError("slot ledger loss fraction must be between 0 and 1")
        self.slot_since = {slot: activation_ts(cfg["since"]) for slot,cfg in self.config.items()}
        self.fallback_since = {slot: activation_ts(cfg["remint_fallback_since"]) for slot, cfg in self.config.items()}
        self.deferred = {slot for slot,override in (raw.get("slots") or {}).items() if override.get("since") is not None}
        self.adopted = set()
        self.takeover_offsets = {}
        self.next_check = {slot: max(engine.start_ts,self.slot_since[slot]) if slot in self.deferred else engine.start_ts
                           for slot in self.config if self.enabled(slot)}
        self.last_check: dict[str, int] = {}
        self.trails: dict[BookKey, BookTrail] = {}
        # Preserve the legacy trails, including their pre-activation fingerprints. The separate history is
        # warmed before fallback activation, bounded by lookback plus one fee step at/before its cutoff.
        self.fallback_trails: dict[BookKey, BookTrail] = {}
        self.episodes: dict[BookKey, Episode] = {}
        self.lines = {slot: SlotLine() for slot in self.next_check}
        self.by_pool: dict[str, list] = {}
        self._decision_state: dict[BookKey, tuple] = {}  # one current non-action state per book, never per-check history
        for pool in engine.slot_pools:
            self.register_pool(pool)

    def enabled(self, slot: str) -> bool:
        return self.config.get(slot, {}).get("enabled", False)

    def active(self, ts: int, slot: str | None = None) -> bool:
        if slot is None:
            return any(self.active(ts,name) for name in self.next_check)
        return self.enabled(slot) and ts >= self.slot_since[slot]

    def tracking(self, ts: int, slot: str) -> bool:
        # Keep historical passive collection for existing global slots, but a delayed slot is wholly legacy.
        return self.enabled(slot) and (slot not in self.deferred or ts >= self.slot_since[slot])

    def register_pool(self, pool: str) -> None:
        books = [book for key, book in self.engine.ledger.books.items() if key.pool == pool and self.enabled(key.slot)]
        if books:
            self.by_pool[pool] = books

    def retire_pool(self, pool: str) -> None:
        # Only the new payback archive ends here; legacy trails/episodes still serve historical state.
        for key in tuple(self.fallback_trails):
            if key.pool == pool:
                del self.fallback_trails[key]

    def blocked(self, slot: str, ts: int) -> bool:
        return self.active(ts, slot) and self.engine.ks.is_held(slot)

    def fingerprint(self):
        result = {"since": self.since, "next_check": {s:t for s,t in self.next_check.items() if self.tracking(self.engine.now,s)},
                "last_check": dict(self.last_check),
                "lines": {slot: asdict(line) for slot, line in self.lines.items() if self.tracking(self.engine.now,slot)},
                "episodes": {tuple(key): asdict(episode) for key, episode in self.episodes.items()},
                "trails": {tuple(key): {"mode": trail.mode, "changed": trail.changed, "oor_since": trail.oor_since,
                                       "segments": list(trail.segments), "fees": list(trail.fees)}
                           for key, trail in self.trails.items()}}
        if self.takeover_offsets:
            result["takeover_offsets"] = {tuple(key):value for key,value in self.takeover_offsets.items()}
        fallback = {tuple(key): {"mode": trail.mode, "changed": trail.changed, "oor_since": trail.oor_since,
                                 "segments": list(trail.segments), "fees": list(trail.fees)}
                    for key, trail in self.fallback_trails.items() if self.fallback_active(self.engine.now, key.slot)}
        if fallback:
            result["fallback_trails"] = fallback
        return result

    def fallback_active(self, ts: int, slot: str) -> bool:
        since = self.fallback_since[slot]
        return since is not None and ts >= since

    def record(self, kind: str, ts: int, *, slot=None, pool=None, key=None, **detail):
        self.diagnostics.record({"kind": kind, "ts": ts, "slot": slot, "pool": pool,
                                 "key": None if key is None else tuple(key), **detail})

    def observe(self, book, ctx, ts: int, prices=None, *, sample=False):
        if not self.tracking(ts,book.key.slot) or book.state == "pending":
            return
        mode = "idle" if book.position is None else ("in" if book.position.tick_lower <= ctx.rp.tick < book.position.tick_upper else "out")
        trail = self.trails.setdefault(book.key, BookTrail())
        window = self.config[book.key.slot]["remint"]["payback_window_h"] * HOUR
        trail.observe(ts, mode, window)
        if sample:
            trail.sample(ts, book.fees_usd, window)
        if (self.fallback_since[book.key.slot] is not None and book.key.arm not in self.engine._wide_arms
                and book.key.pool not in self.engine.retired):
            rules = self.config[book.key.slot]["remint"]
            history = self.fallback_trails.setdefault(book.key, BookTrail())
            lookback = rules.get("payback_lookback_max_h", PAYBACK_LOOKBACK_MAX_H) * HOUR
            history.observe(ts, mode, lookback)
            if sample:
                history.sample(ts, book.fees_usd, lookback)
        ep = self.episodes.get(book.key)
        if ep is not None and book.position is not None and prices is not None:
            ep.peak = max(ep.peak, self.episode_value(book, ctx, prices, ep))

    def on_pool_event(self, pool: str, ts: int, prices=None):
        for book in self.by_pool.get(pool, ()):
            self.observe(book, self.engine.ctx[pool], ts, prices, sample=True)
        # A native-quoted book's USD peak can move on the reference pool while its own tick is unchanged.
        chain = self.engine.ctx[pool].meta.chain
        ref = self.engine.chains_cfg[chain].get("usd_ref_pool")
        if ref and pool == f"{chain}:{ref.lower()}":
            for target, books in self.by_pool.items():
                if target != pool and self.engine.ctx[target].meta.chain == chain:
                    current = self.engine.u_pair(target, ts)
                    for book in books:
                        self.observe(book, self.engine.ctx[target], ts, current)

    def snapshot(self, book, ctx, prices):
        return book.state, self.engine.ledger.holdings(book, ctx, *prices), book.fees_usd, book.gas, self.engine.ledger.amounts(book, ctx)

    @staticmethod
    def wallet_for_cap(before, prices, cap):
        h0, h1 = before[4]
        value = h0 * prices[0] + h1 * prices[1]
        if cap is not None and value > cap > 0:
            fraction = cap / value
            return h0 - int(h0 * fraction), h1 - int(h1 * fraction)
        return 0, 0

    def invested_book(self, book):
        episode = self.episodes.get(book.key)
        if episode is None or not (episode.wallet0 or episode.wallet1):
            return book
        invested = copy(book)
        invested.loose0 -= episode.wallet0
        invested.loose1 -= episode.wallet1
        return invested

    def note_deploy(self, book, ctx, ts: int, prices, before, entry, *, wallet=(0, 0)):
        if not self.tracking(ts,book.key.slot) or entry is None or entry.kind not in ("open", "reenter", "remint"):
            return
        if entry.kind in ("open", "reenter") or book.key not in self.episodes:
            self.takeover_offsets.pop(book.key,None)
            wallet0, wallet1 = entry.data.get("wallet0", wallet[0]), entry.data.get("wallet1", wallet[1])
            reserved = wallet0 * prices[0] + wallet1 * prices[1]
            baseline = entry.data["capital_usd"] if entry.kind == "open" else before[1] - reserved
            value = self.engine.ledger.holdings(book, ctx, *prices) - reserved + book.fees_usd - before[2] - (book.gas - before[3])
            self.episodes[book.key] = Episode(baseline, before[2], before[3], value, ts, wallet0=wallet0, wallet1=wallet1)
        ep = self.episodes[book.key]
        if (book.key.arm, book.key.scale) == ("primary", self.engine.risk_scale) and self.engine._active[book.key.slot] == book.key.pool:
            line = self.lines[book.key.slot]
            if line.principal is None:
                line.principal = ep.baseline
        self.observe(book, ctx, ts, prices, sample=True)
        if self.active(ts,book.key.slot):
            entry.data.setdefault("trigger", "management_" + entry.kind)
            entry.data["episode_baseline_usd"] = ep.baseline
            entry.data["episode_wallet0"], entry.data["episode_wallet1"] = ep.wallet0, ep.wallet1

    def episode_value(self, book, ctx, prices, episode):
        # Swap/slippage is already embedded in holdings; subtract gas only, and only THIS episode's cumulative deltas.
        reserved = episode.wallet0 * prices[0] + episode.wallet1 * prices[1]
        return (self.engine.ledger.holdings(book, ctx, *prices) - reserved + book.fees_usd - episode.fees_at_entry
                - (book.gas - episode.gas_at_entry) + self.takeover_offsets.get(book.key,0.))

    def _takeover(self, slot, ts, prices):
        if slot not in self.deferred or slot in self.adopted:
            return
        e = self.engine
        for pool in e.members[slot]:
            for book in self.by_pool.get(pool,()):
                self.trails.pop(book.key,None)
                self.fallback_trails.pop(book.key,None)
                if book.position is not None:
                    ctx, u = e.ctx[pool],prices[pool]
                    equity = e.ledger.valuation(book,ctx,ts,*u).equity
                    self.episodes[book.key] = Episode(equity,book.fees_usd,book.gas,equity,ts)
                    self.takeover_offsets[book.key] = equity-e.ledger.holdings(book,ctx,*u)
                self.observe(book,e.ctx[pool],ts,prices[pool],sample=True)
        self.lines[slot].principal = e._slot_equity(slot,e.risk_scale,"primary",ts)
        self.adopted.add(slot)
        self.record("takeover",ts,slot=slot,pool=e._active[slot],principal=self.lines[slot].principal)

    def tick(self, ts: int):
        for slot, due in list(self.next_check.items()):
            if due <= ts:
                self.check_slot(slot, ts)
                self.next_check[slot] = ts + int(self.config[slot]["check_every_s"])
        self.engine._timers["management"] = min(self.next_check.values())

    def before_switch(self, ts: int):
        """Resolve due management/daily checks after physical kill evaluation, before any timed switch."""
        if self.active(ts):
            daily = self.engine._timers["check"] == ts
            for slot, due in self.next_check.items():
                if daily or due <= ts:
                    self.check_slot(slot, ts)

    def _decision(self, book, ts, action, trigger, outcome=None, **detail):
        row = {"ts": ts, "key": tuple(book.key), "kill_level": self.engine.ks.level(book.key.pool, ts).value,
               "action": action, "trigger": trigger, **detail}
        if outcome is not None:
            row["outcome"] = outcome
        if action == "hold":
            # Tick deviation and sigma can change at every check without changing the hold policy or position.
            signature = ("hold", book.state, str(detail.get("reason", "")).split(":")[0],
                         detail.get("tick_lower"), detail.get("tick_upper"))
            kind = "holds"
        elif action == "blocked" or (outcome is not None and outcome.startswith("refused:")):
            signature = ("refused", trigger, detail.get("refusal_cause"), detail.get("execution_kind"),
                         row["kill_level"] if action == "blocked" else None)
            kind = "refused_" + trigger
        else:
            self._decision_state.pop(book.key, None)
            self.engine.decisions.append(row)
            return row
        changed = self._decision_state.get(book.key) != signature
        self._decision_state[book.key] = signature
        self.record(kind, ts, slot=book.key.slot, pool=book.key.pool, key=book.key,
                    decision_logged=changed, **detail)
        if not changed:
            return None
        self.engine.decisions.append(row)
        return row

    def _state_event(self, slot, ts, kind, **detail):
        e = self.engine
        key = BookKey(slot, e._active[slot], "primary", e.risk_scale)
        e.ledger.log(ts, key, "management_state", trigger=kind, **detail)
        self._decision(e.ledger.books[key], ts, kind, "slot_line", **detail)
        self.record(kind, ts, slot=slot, pool=key.pool, **detail)

    def resume_slot(self, slot: str, ts: int):
        state = self.lines.get(slot)
        if state is not None and state.held:
            state.held, state.armed = False, False
            self._state_event(slot, ts, "slot_line_disarmed", reason="owner_resume")

    def check_slot(self, slot: str, ts: int):
        if not self.tracking(ts,slot) or self.last_check.get(slot) == ts:
            return
        self.last_check[slot] = ts
        e = self.engine
        pools = list(e.members[slot])
        prices = {pool: e.u_pair(pool, ts) for pool in pools}
        self._takeover(slot,ts,prices)
        for pool in pools:
            for book in self.by_pool.get(pool, ()):
                self.observe(book, e.ctx[pool], ts, prices[pool], sample=True)
        if not self.active(ts,slot):
            return
        line = self.lines[slot]
        if line.principal is None:
            active = e._book(slot, e._active[slot], "primary", e.risk_scale)
            episode = self.episodes.get(active.key) if active is not None else None
            if episode is not None:
                line.principal = episode.baseline
        if line.held and not e.ks.is_held(slot):
            self.resume_slot(slot, ts)
        cfg = self.config[slot]
        equity = e._slot_equity(slot, e.risk_scale, "primary", ts)
        if cfg["slot_ledger_line"]["enabled"] and line.principal is not None and equity is not None:
            threshold = line.principal * (1 - cfg["slot_ledger_line"]["y"])
            if not line.armed and equity > threshold:
                line.armed = True
                self._state_event(slot, ts, "slot_line_rearmed", equity=equity, line=threshold)
            if line.armed and not e.ks.is_held(slot) and equity <= threshold:
                e.ks.trigger_exit(slot, ts, "slot_line", equity, threshold, hold=True, cooldown=False)
                line.held = True
                self._state_event(slot, ts, "slot_line", equity=equity, line=threshold)
                for pool in pools:
                    e._exit_pool(pool, ts, "slot_line")
        stopped = False
        if cfg["usd_stop"]["enabled"] and not self.blocked(slot, ts):
            stop = cfg["usd_stop"]
            for pool in pools:
                book = e._book(slot, pool, "primary", e.risk_scale)
                ep = self.episodes.get(book.key) if book is not None else None
                if book is None or book.position is None or ep is None or ep.last_check == ts:
                    continue
                ep.last_check = ts
                value = self.episode_value(book, e.ctx[pool], prices[pool], ep)
                level, activated = usd_stop_line(ep.baseline, ep.peak, stop["x"], stop["z"], stop["a"])
                ep.confirmations = ep.confirmations + 1 if value < level - max(1, ep.baseline) * 1e-12 else 0
                if ep.confirmations >= stop["confirm_checks"]:
                    e.ks.trigger_exit(pool, ts, "usd_stop", value, level)
                    self.record("usd_stop", ts, slot=slot, pool=pool, baseline=ep.baseline, peak=ep.peak,
                                line=level, equity=value, trailing_active=activated)
                    was_active = e._active[slot] == pool
                    e._exit_pool(pool, ts, "usd_stop")
                    stopped = stopped or was_active
            if stopped and not e.ks.halted:
                e._switch_after_kill(e.slot_by_name[slot], ts)
        for pool in pools:
            e._check_pool(slot, pool, ts)

    def _cash_context(self, ctx):
        e = self.engine
        stable = {address.lower() for address in e.chains_cfg[ctx.meta.chain].get("stables", ())}
        ref = e.chains_cfg[ctx.meta.chain].get("usd_ref_pool")
        connector = e.ctx.get(f"{ctx.meta.chain}:{ref.lower()}") if ref else None
        candidates = [ctx.meta.token0, ctx.meta.token1]
        if connector is not None:
            candidates += [connector.meta.token0, connector.meta.token1]
        usdt = next((token for token in candidates if token.address.lower() in stable and token.symbol.upper() == "USDT"), None)
        return usdt, connector

    def exit_mode(self, slot):
        value = self.config[slot]["exit_asset"]
        mode = value.get(slot, "quote") if isinstance(value, dict) else value
        if mode not in ("quote", "usdt"):
            raise ValueError("exit_asset must be quote or usdt")
        return mode

    def after_exit(self, book, ctx, ts, prices, entry):
        if not self.tracking(ts,book.key.slot):
            return
        if not self.active(ts,book.key.slot):
            self.observe(book, ctx, ts, prices, sample=True)
            return
        self._decision(book, ts, "exit", entry.data.get("trigger", "management_exit"), entry.kind)
        if self.exit_mode(book.key.slot) == "usdt":
            usdt, connector = self._cash_context(ctx)
            settled = self.engine.ledger.settle_to_usdt(book, ctx, ts, usdt, connector, *prices, entry.data.get("trigger", "exit"))
            if settled is not None:
                self._decision(book, ts, settled.kind, settled.data["trigger"], settled.kind, **{"cash": settled.data})
                self.record("cash_settle" if settled.kind == "settle_usdt" else "cash_settle_failed", ts,
                            slot=book.key.slot, pool=book.key.pool)
        self.observe(book, ctx, ts, prices, sample=True)

    def _refuse(self, book, ts, reason, decision, **detail):
        self._decision(book, ts, decision.action.value, reason, "refused: " + reason,
                       reason=decision.reason, tick_lower=decision.tick_lower, tick_upper=decision.tick_upper, **detail)

    def _hold(self, book, ts, decision):
        self._decision(book, ts, "hold", "management_check", reason=decision.reason,
                       sigma=decision.sigma_daily, half_width=decision.half_width,
                       tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)

    def _entry_rejected(self, book, ts, entry, decision):
        if not entry.kind.endswith("_rejected"):
            return False
        # Ledger entry methods retain their normal counters, but a failed management attempt is not a money action.
        # Remove only this just-produced refusal; successful entry/exit/settlement receipts are never filtered.
        assert self.engine.ledger.entries[-1] is entry
        unsold = deepcopy(entry.data.get("unsold"))
        reason = entry.data.get("reason") or (unsold or {}).get("reason") or "entry rejected"
        self.engine.ledger.entries.pop()
        cause = "slippage" if reason.startswith("slippage ") else reason
        self._refuse(book, ts, "execution", decision, refusal_cause=cause, execution_kind=entry.kind,
                     execution_reason=reason, **({} if unsold is None else {"unsold": unsold}))
        return True

    def execute(self, book, ctx, ts, prices, level, cfg, inrange_usd):
        e = self.engine
        self.record("checks", ts, slot=book.key.slot, pool=book.key.pool, key=book.key)
        if self.blocked(book.key.slot, ts):
            self._decision(book, ts, "blocked", "slot_line", reason="logical slot held for owner")
            return
        if e.ks.halted or level != KillLevel.NONE:
            self._decision(book, ts, "blocked", "kill", reason=f"kill level {level.value}")
            return
        self.observe(book, ctx, ts, prices, sample=True)
        before = self.snapshot(book, ctx, prices)
        if book.position is None:
            if book.state == "pending":
                decision = decide(ts, ctx.meta, ctx.rp.tick, None, e.hourly[ctx.key], cfg)
                if decision.action == Action.HOLD:
                    self._hold(book, ts, decision)
                    return
                plan = e._wallet_open_plan(book, ctx, prices, inrange_usd, t=ts,
                                           tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
                if plan is None:
                    self._refuse(book, ts, "cap", decision)
                    return
                entry = e.ledger.open_wallet(book, ctx, ts, decision.tick_lower, decision.tick_upper,
                                             *prices, capital=plan.request.capital, plan=plan)
                if self._entry_rejected(book, ts, entry, decision):
                    return
                entry.data["trigger"] = "management_open"
                self.note_deploy(book, ctx, ts, prices, before, entry)
                self._decision(book, ts, "open", "management_open", entry.kind,
                               tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
                return
            if book.cash is not None:
                decision = decide(ts, ctx.meta, ctx.rp.tick, None, e.hourly[ctx.key], cfg)
                if decision.action == Action.HOLD:
                    self._hold(book, ts, decision)
                    return
                _, connector = self._cash_context(ctx)
                dry_book = deepcopy(book)
                dry_ledger = e.ledger.empty_copy()
                restored = dry_ledger.restore_quote(dry_book, ctx, ts, connector, *prices)
                cap = 0 if restored is not None and restored.kind.endswith("rejected") else e._dyn_cap(
                    dry_book, ctx, prices, inrange_usd, t=ts, tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
                if cap <= 0 or dry_ledger.remint_cost_usd(dry_book, ctx, decision.tick_lower, decision.tick_upper,
                                                        *prices, max_usd=cap, ts=ts) is None:
                    self._refuse(book, ts, "cash_restore", decision, reason_detail="reverse conversion or entry preflight failed")
                    return
                restored = e.ledger.restore_quote(book, ctx, ts, connector, *prices)
                if restored is not None:
                    if self._entry_rejected(book, ts, restored, decision):
                        return
                    self._decision(book, ts, restored.kind, "cash_restore", restored.kind)
            decision = decide(ts, ctx.meta, ctx.rp.tick, None, e.hourly[ctx.key], cfg)
            if decision.action == Action.HOLD:
                self._hold(book, ts, decision)
                return
            cap = e._dyn_cap(book, ctx, prices, inrange_usd, t=ts,
                             tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
            if cap <= 0:
                self._refuse(book, ts, "cap", decision)
                return
            entry = e.ledger.deploy(book, ctx, ts, decision.tick_lower, decision.tick_upper, *prices,
                                    max_usd=cap, wallet_keep=(0, 0))
            if self._entry_rejected(book, ts, entry, decision):
                return
            self.note_deploy(book, ctx, ts, prices, before, entry)
            self._decision(book, ts, decision.action.value, "management_reenter", entry.kind, reason=decision.reason,
                           sigma=decision.sigma_daily, half_width=decision.half_width,
                           tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
            return
        rules = self.config[book.key.slot]["remint"]
        wide = book.key.arm in e._wide_arms
        if wide:
            rules = {**rules, **cfg["remint"]}
        cfg = {**cfg, "lazy_frac": 1.0 if rules["in_range_lazy_frac"] is None else rules["in_range_lazy_frac"]}
        decision = e._range_decision(book, ctx, ts, cfg) if wide else decide(ts, ctx.meta, ctx.rp.tick, book.position, e.hourly[ctx.key], cfg)
        if decision.action == Action.HOLD:
            self._hold(book, ts, decision)
            return
        trail = e._wide_trails[book.key] if wide else self.trails[book.key]
        if trail.mode == "out" and ts - trail.oor_since < rules["oor_wait_s"]:
            self._refuse(book, ts, "wait", decision, elapsed_s=ts - trail.oor_since, wait_s=rules["oor_wait_s"])
            return
        invested = self.invested_book(book)
        cap = e._dyn_cap(invested, ctx, prices, inrange_usd, t=ts, tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
        if cap <= 0:
            self._refuse(book, ts, "cap", decision)
            return
        estimate = None
        payback = None
        if rules["payback_max_h"] is not None:
            fees, seconds = trail.statistics(ts, rules["payback_window_h"] * HOUR, book.fees_usd)
            fallback_active = self.fallback_active(ts, book.key.slot)
            window = "wall"
            if fallback_active and seconds < rules.get("payback_min_in_range_s", PAYBACK_MIN_IN_RANGE_S):
                window = "in_range_fallback"
                history = self.fallback_trails[book.key]
                fees, seconds = history.in_range_statistics(ts, rules["payback_window_h"] * HOUR,
                    rules.get("payback_lookback_max_h", PAYBACK_LOOKBACK_MAX_H) * HOUR)
            cost = e.ledger.remint_cost_usd(invested, ctx, decision.tick_lower, decision.tick_upper, *prices, max_usd=cap, ts=ts)
            sigma = lagged_sigma(e.hourly[ctx.key], ts, rules["payback_window_h"], cfg["min_hourly_samples"],
                                 cfg["fallback_sigma"], cfg["sigma_cap"])
            value = min(e.ledger.holdings(invested, ctx, *prices), cap)
            notional = value if cost is None else max(0.0, value - (cost - e.ledger.gas_for(ctx, ts)))
            estimate = estimate_payback(fees_usd=fees, in_range_seconds=seconds, notional=notional,
                                        sigma_daily=sigma, tick_lower=decision.tick_lower, tick_upper=decision.tick_upper, cost_usd=cost)
            payback = asdict(estimate)
            if fallback_active:
                payback.update(window=window, in_range_seconds=seconds)
            if estimate.hours is None or estimate.hours > rules["payback_max_h"]:
                self._refuse(book, ts, "payback", decision, payback=payback)
                return
        episode = self.episodes[book.key]
        entry = e.ledger.deploy(book, ctx, ts, decision.tick_lower, decision.tick_upper, *prices, max_usd=cap,
                               wallet_keep=(episode.wallet0, episode.wallet1))
        if self._entry_rejected(book, ts, entry, decision):
            return
        entry.data["trigger"] = "management_remint"
        self.note_deploy(book, ctx, ts, prices, before, entry)
        self._decision(book, ts, "remint", "management_remint", entry.kind, reason=decision.reason,
                       tick_lower=decision.tick_lower, tick_upper=decision.tick_upper,
                       payback=payback)
        self.record("acted_remints", ts,
                    slot=book.key.slot, pool=book.key.pool, key=book.key)
