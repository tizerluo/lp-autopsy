"""Paper engine (architecture spec §3.2, §4, §5, §6, §7).

One `PoolReplayer` per pool serves ALL arms and scales of that pool (virtual positions never alter the path). The engine
merges the events of all pools in time order and interleaves timed actions. At equal timestamps the order is:
    pool events  ->  hourly price sample  ->  valuation mark  ->  kill-switch evaluation  ->  weekly switching  ->  strategy check
so marks are PRE-action (a re-mint at 00:00 belongs to the interval that starts at 00:00) and the strategy only ever
sees hourly points with ts < now (strictly causal).  `run_until(T)` followed by `run_until(T2)` is identical to a single
`run_until(T2)` (determinism / no look-ahead; see `fingerprint()`).

Slots / switching (§3.2): every pool of a slot (active + backups) runs on paper; only the ACTIVE pool counts toward the
slot/portfolio. Weekly (Monday 00:00 UTC, primary arm, k1000 scale, hysteresis of two full weeks) or immediately after a kill
exit of the active pool (first backup whose kill level is NONE) the active pool changes; `slot_active_history` records it.
The kill switch is evaluated per POOL (the pool key plays the role of `slot` in WP5's Observations), the portfolio drawdown
rules use the primary-arm k1000 active-pool equity.
Offline limitations: token status / sell-tax / top-10 / TVL / stable-peg / feed / rpc / gas observations are not available and
stay empty.
"""
from __future__ import annotations

from collections import Counter, deque
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from lpbot import config
import math

from lpbot.accounting import PoolReplayer
from lpbot.accounting.tickmap import band_depth
from lpbot.feeds.pricing import log_price
from lpbot.risk import KillSwitch, Observations, SlotObs, TokenStatus, allowed_usd, next_monday_utc
from datetime import datetime, timezone
from lpbot.strategy import arm_config, decide, is_check_time
from lpbot.types import Action, KillLevel, RangeDecision
from lpbot.v3math import Q96

from lpbot.paper.ledger import Book, BookKey, Ledger, Mark, PoolCtx, _plan_rebalance, _quote_leg, pcts, window_stats
from lpbot.paper.management import BookTrail, PositionManagement, configs_for_slots

HOUR, DAY, WEEK = 3600, 86400, 7 * 86400
WIDE_ARMS = ("k6", "k10")
DEFAULT_ARMS = ("primary", "k0.5", "k2", "strict", *WIDE_ARMS)
# §3.2 weekly rule: active < 0.5 %/wk; a backup >= max(1 %/wk, 2x active) in each of the last 2 full weeks
SWITCH_RULE = {"active_max": 0.5, "backup_min": 1.0, "backup_mult": 2.0, "weeks": 2}
QUOTE_CONVERT_FALLBACK_BPS = 10.0                       # no tracked pool connects the two quote tokens
QUOTE_DIAGNOSTIC_SAMPLE_LIMIT = 1000                   # recent samples per stream; cumulative counts retain all calls
_PRIO = ("sample", "depth", "mark", "kill", "calendar", "management", "week", "rotate", "check")
# rotation engine (design spec): per-slot block `rotation.<slot>` in strategy.yaml
ROTATION_DEFAULTS = {"enabled": False, "every_s": 3600, "window_h": 12, "hold_h": 24, "cost_mult": 2.0,
                     "min_dwell_h": 6, "decay_frac": 1 / 3, "decay_cost_mult": 1.0, "cost_scale": "dust",
                     "same_chain": True,     # the slot's money cannot hop chains: bridging is neither modelled nor executed
                     # trailing net against the ORIGINAL deposit basket (inception) or the tokens held at the window start
                     # (window); score_basis_since keeps earlier decisions on replay (M4a C19)
                     "score_basis": "inception", "score_basis_since": None,
                     # a target the slot LEFT by rotation within the last noback_h hours must clear noback_mult x the
                     # usual need (C62; the C50 replay variant noback48, 0 = off). Owner approved 10-21 (package B);
                     # noback_since keeps earlier decisions on replay like score_basis_since (C81); switches before it
                     # still count as "left" for decisions after it
                     "noback_h": 0, "noback_mult": 2.0, "noback_since": None,
                     # "net" (trailing net on score_basis) or "fee_minus_div_loss": trailing fee % less the realised
                     # divergence LOSS (fee - net over 2x the window, halved; floored at 0, a gain is never credited) -
                     # the C10 replay variant `fee` and C27's H1 option (C63). Off ("net") until the owner's 10-21 ruling;
                     # score_since keeps earlier decisions (scored on "net") on replay, like score_basis_since (C88)
                     "score": "net", "score_since": None}
# online-only inputs injectable through PaperEngine.set_external_observations (WP8 live mode)
_EXT_TOKEN = ("paused", "frozen", "blacklisted", "implementation_changed", "sell_tax")
_EXT_SERIES = ("top10_pct", "tvl")                       # value or list of (ts, value) points; accumulated
_EXT_SCALAR = ("exit_cost_bps", "stable")                # slot level, replaced
_EXT_PORTFOLIO = ("stable_prices", "feed_last_update", "rpc_price_disagreement", "gas_ratio")


def m1_sigma_fallback(fixtures_dir: Path | None = None) -> dict[str, float]:
    """M1 archived daily sigma per pool key ('chain:address'), used while < 24 hourly samples exist (§4.1)."""
    d = (fixtures_dir or config.FIXTURES_DIR) / "m1" / "pools"
    out: dict[str, float] = {}
    if d.exists():
        for f in sorted(d.glob("*.json")):
            j = json.load(open(f))
            if j.get("sigma_daily") and j.get("pool") and j.get("chain"):
                out[f"{j['chain']}:{j['pool'].lower()}"] = float(j["sigma_daily"])
    return out


def rotation_decision(active: str, scores: dict[str, dict], cost_pct: dict[str, float], rot: dict,
                      dwell_ok: bool, decaying: bool, recently_left: frozenset = frozenset()
                      ) -> tuple[str | None, str, dict]:
    """Pure fast-rotation rule (addendum v2). `scores[p]` = {"net": trailing-window net %, "fee": fee %} of the primary
    arm (risk scale) for every ELIGIBLE pool incl. the active one (missing/None = not enough history); `cost_pct[p]` =
    round-trip switching cost active -> p in % of slot capital at the cost scale. Switch to the candidate with the largest
    projected gain over `hold_h` when gain >= cost_mult x cost (decay_cost_mult x cost while the active pool decays) and the
    minimum dwell has elapsed (a decaying active pool may leave before). A candidate in `recently_left` (the slot rotated
    out of it within rot["noback_h"]) needs rot["noback_mult"] x that. Returns (target|None, reason, detail)."""
    a = scores.get(active) or {}
    a_net = a.get("net") if a.get("net") is not None else 0.0
    mult = rot["decay_cost_mult"] if decaying else rot["cost_mult"]
    best, detail = None, {"active_net": a.get("net"), "decaying": decaying, "mult": mult, "cands": {}}
    if not dwell_ok and not decaying:
        return None, "dwell", detail
    for p, sc in scores.items():
        if p == active or sc is None or sc.get("net") is None or p not in cost_pct:
            continue
        gain = (sc["net"] - a_net) * rot["hold_h"] / rot["window_h"]
        need = mult * cost_pct[p] * (rot.get("noback_mult", 2.0) if p in recently_left else 1.0)
        detail["cands"][p] = {"net": sc["net"], "gain": gain, "need": need}
        if p in recently_left:
            detail["cands"][p]["noback"] = True
        if gain >= need and (best is None or gain > detail["cands"][best]["gain"]):
            best = p
    return best, ("decay" if decaying else "rotate") if best else "hold", detail


def switch_decision(active_nets: list, backup_nets: dict[str, list], gates_ok: dict[str, bool],
                    rule: dict | None = None) -> str | None:
    """Pure weekly switching rule (§3.2). `*_nets` are weekly net %/wk of the primary arm at k1000, oldest first, aligned on
    the same calendar weeks, None = week not fully observed. Returns the first backup (dict order = config order) with
    (a) active's last week < active_max, (b) backup >= max(backup_min, backup_mult x active) in EACH of the last `weeks`
    weeks, (c) gates_ok. Else None."""
    r = {**SWITCH_RULE, **(rule or {})}
    n = r["weeks"]
    if not active_nets or active_nets[-1] is None or active_nets[-1] >= r["active_max"]:
        return None
    for pool, bn in backup_nets.items():
        if len(bn) < n or any(v is None for v in bn[-n:]) or not gates_ok.get(pool, False):
            continue
        ok = True
        for k in range(1, n + 1):
            a = active_nets[-k] if len(active_nets) >= k and active_nets[-k] is not None else 0.0
            if bn[-k] < max(r["backup_min"], r["backup_mult"] * a):
                ok = False
        if ok:
            return pool
    return None



def _utc_ts(v) -> int:
    """'2026-10-17T01:30:00Z' (or a YAML datetime; naive = UTC) -> epoch seconds."""
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())

@dataclass
class _QuoteDiagnostics:
    """Bounded recent evidence plus lifetime counts, independent of trading state."""

    group_field: str
    samples: deque[dict] = field(default_factory=lambda: deque(maxlen=QUOTE_DIAGNOSTIC_SAMPLE_LIMIT))
    total: int = 0
    dropped: int = 0
    counts: Counter[str] = field(default_factory=Counter)

    def record(self, event: dict) -> None:
        self.total += 1
        self.counts[event[self.group_field]] += 1
        if len(self.samples) == self.samples.maxlen:
            self.dropped += 1
        self.samples.append(event)


@dataclass
class _QuoteCoverageCheck:
    """A stored callback whose engine reference follows deepcopy/pickle's memo, including the PoolCtx cycle."""

    engine: PaperEngine
    pool: str

    def __call__(self, ts: int | None, consumer: str, words: tuple[int, ...]) -> bool:
        return self.engine._quote_coverage_miss(self.pool, ts, consumer, words)


class PaperEngine:
    def __init__(self, cfg_dir, source, scales: dict | None = None, arms: list[str] | None = None,
                 check_every: int | None = None, *, mark_every: int = HOUR, kill_every: int = 900,
                 sigma_fallback: dict[str, float] | None = None, apply_static_caps: bool = True,
                 start_ts: int | None = None):
        self.cfg_dir = Path(cfg_dir)
        self.source = source
        self.strategy_cfg = config.load("strategy", self.cfg_dir)
        since = (self.strategy_cfg.get("accounting") or {}).get("flash_fees_since")
        self.flash_fees_since = None if since is None else _utc_ts(since)
        self.risk_cfg = config.load("risk", self.cfg_dir)
        self.targets_cfg = config.load("targets", self.cfg_dir)
        self.chains_cfg = config.load("chains", self.cfg_dir)
        self.slots = config.slots(self.cfg_dir)
        self.slot_by_name = {s.name: s for s in self.slots}
        self.check_every = check_every
        self.mark_every, self.kill_every = int(mark_every), int(kill_every)
        self.sigma_fallback = m1_sigma_fallback() if sigma_fallback is None else dict(sigma_fallback)
        self.arms = list(arms or [a for a in DEFAULT_ARMS if a == "primary" or a in self.strategy_cfg.get("shadow", {})])
        self._arm_cfg = {a: arm_config(self.strategy_cfg, a) for a in self.arms}
        # Explicit arms (including observation experiments named k6/k10) retain
        # their own policy unless the shadow config actually declares remint rules.
        self._wide_arms = {a for a in self.arms if a in WIDE_ARMS and
                           "remint" in (self.strategy_cfg.get("shadow", {}).get(a) or {})}
        self._wide_trails: dict[BookKey, BookTrail] = {}
        self._wide_by_pool: dict[str, list[Book]] = {}
        for arm in self._wide_arms:
            rules = self._arm_cfg[arm].get("remint") or {}
            wait = rules.get("oor_wait_s")
            if type(wait) not in (int, float) or not math.isfinite(wait) or wait < 0:
                raise ValueError(f"shadow.{arm}.remint.oor_wait_s must be finite and nonnegative")
            enabled_at = self._arm_cfg[arm].get("enabled_at")
            if enabled_at is not None:
                _utc_ts(enabled_at)  # Validate metadata; never use it to select a calculation path.
        # per-slot overrides of the PRIMARY arm only (M4a C17: satellite lazy_frac); shadow arms stay slot-agnostic.
        # `since` (ISO UTC) = effective from that time on, so a restart's causal replay keeps the decisions taken before
        self._slot_primary: dict[str, tuple[int, dict]] = {}
        for k, v in (self.strategy_cfg.get("slot_primary") or {}).items():
            v = dict(v)
            since = v.pop("since", None)
            ts = 0 if since is None else _utc_ts(since)
            self._slot_primary[k] = (ts, v)
        if scales is None:
            scales = {"k1000": self.targets_cfg["paper_notional_usd"], "dust": self.targets_cfg["dust_allocation_usd"]}
        self.scales = dict(scales)
        self.check_utc = self._arm_cfg[self.arms[0]]["check_utc"]

        # ---- pools: slot pools (+ anchor sisters + USD reference pools when the source has them)
        have = set(source.pools())
        self.slot_pools: list[str] = []
        self.pool_slot: dict[str, str] = {}
        self.members: dict[str, list[str]] = {}          # slot -> pools (config active + backups + dynamically added)
        for s in self.slots:
            self.members[s.name] = []
            for p in (s.active, *s.backups):
                k = str(p)
                if k not in self.pool_slot:
                    self.slot_pools.append(k)
                    self.pool_slot[k] = s.name
                    self.members[s.name].append(k)
        self.rotation = {n: {**ROTATION_DEFAULTS, **(c or {})}
                         for n, c in (self.strategy_cfg.get("rotation") or {}).items() if n in self.slot_by_name}
        self.rotation = {n: c for n, c in self.rotation.items() if c["enabled"]}
        for n, c in self.rotation.items():
            if c["score"] not in ("net", "fee_minus_div_loss"):
                raise ValueError(f"rotation.{n}.score: unknown rotation score {c['score']!r}")
        self.anchors = {k: v for k, v in (self.risk_cfg.get("anchors") or {}).items()}
        tracked = list(self.slot_pools)
        for extra in [*self.anchors.values(), *(f"{ch}:{c['usd_ref_pool']}" for ch, c in self.chains_cfg.items()
                                                if c.get("usd_ref_pool"))]:
            if extra in have and extra not in tracked:
                tracked.append(extra)
        missing = [k for k in self.slot_pools if k not in have]
        if missing:
            raise ValueError(f"source has no data for slot pools: {missing}")
        self.tracked = tracked
        self.ctx: dict[str, PoolCtx] = {}
        # Read-only diagnostics are never part of decisions, alerts or fingerprint. Keep aliases for sample readers.
        self.quote_coverage_miss_stats = _QuoteDiagnostics("consumer")
        self.quote_coverage_misses = self.quote_coverage_miss_stats.samples
        self.quote_conversion_fallback_stats = _QuoteDiagnostics("reason")
        self.quote_conversion_fallbacks = self.quote_conversion_fallback_stats.samples
        self._management = None
        self.management_stats = _QuoteDiagnostics("kind")
        for k in tracked:
            meta = source.meta(k)
            self.ctx[k] = self._pool_ctx(k, meta, source.initial_snapshot(k))
        self._cursor: dict[str, tuple[int, int] | None] = {k: None for k in tracked}
        self.hourly: dict[str, list[tuple[int, float]]] = {k: [] for k in tracked}
        self.swap_log: dict[str, list[tuple]] = {k: [] for k in self.slot_pools}   # (ts, sqrtP, lp_fee_usd, L, u1)
        self.n_events = 0
        self._catching_up = False

        # ---- ledger, books, caps
        st = self.strategy_cfg
        gas_since = st.get("gas_since")
        self.ledger = Ledger(float(st["gas_usd_per_rebalance"]), float(st["swap_slippage_cap_bps"]),
                             float(self.risk_cfg["kill_exec_extra_slippage_bps"]),
                             gas_since=None if gas_since is None else _utc_ts(gas_since),
                             gas_usd_by_chain=st.get("gas_usd_per_rebalance_by_chain"))
        self.capital: dict[tuple[str, str], float] = {}
        self._build_books(apply_static_caps)
        for pool in self.slot_pools:
            self._register_wide_pool(pool)

        # ---- risk
        self.ks = KillSwitch(self.risk_cfg, satellite_slots=())
        self.live_slot = self.risk_cfg["kill"].get("live_slot", "main")
        if self.ks._layers_since is not None and self.live_slot not in self.slot_by_name:
            raise ValueError("kill.live_slot must name a configured logical slot")
        self.kill_log = self.ks.log
        self._price_pts: dict[str, list] = {k: [] for k in self.slot_pools}
        self._anchor_pts: dict[str, list] = {k: [] for k in self.slot_pools}
        # liquidity_drop input: single-tick active L sampled per event (legacy), or with `band_pct` the average L over
        # +-band_pct around the price sampled every `sample_s` (M4a C4: walls migrating with the price are not pulls)
        ld = self.risk_cfg["kill"]["liquidity_drop"]
        self._band_ticks = int(round(math.log1p(float(ld.get("band_pct") or 0)) / math.log(1.0001)))
        self._depth_every = int(ld.get("sample_s") or 120)
        self._liq: dict[str, list[tuple[int, float]]] = {k: [(self.ctx[k].rp.state.ts, self._depth(k))]
                                                         for k in self.slot_pools}   # liquidity step samples
        self._port_eq: list[tuple[int, float]] = []
        # scale used for the kill switch's portfolio rules and for the weekly switching rule (§3.2: k1000)
        self.risk_scale = "k1000" if "k1000" in self.scales else next(iter(self.scales))
        self.decisions: list[dict] = []
        self.kill_exits: list[dict] = []
        # owner-consent gating of switch targets (targets.yaml; older configs simply lack the keys)
        self.owner_consent_required = {str(x).lower() for x in (self.targets_cfg.get("owner_consent_required") or [])}
        self.owner_consented = {str(x).lower() for x in (self.targets_cfg.get("owner_consented") or [])}
        self._ext: dict[str, dict] = {}                   # pool -> injected slot-level observations
        self._ext_pf: dict[str, dict] = {}                # chain -> injected portfolio-level observations

        # ---- time
        t0 = start_ts if start_ts is not None else max(c.rp.state.ts for c in self.ctx.values())
        self.start_ts = int(t0)
        self.now = int(t0)
        self._catch_up(self.start_ts)
        self._last_check: int | None = None
        self._timers = {
            "sample": -(-t0 // HOUR) * HOUR,
            "mark": -(-t0 // self.mark_every) * self.mark_every,
            "kill": t0,
            "week": next_monday_utc(t0),
            "check": t0,
        }
        calendar = self.ks.next_calendar_transition(t0)
        if calendar is not None:
            self._timers["calendar"] = calendar
        if self.rotation:
            self._timers["rotate"] = -(-t0 // HOUR) * HOUR
        if self._band_ticks > 0:
            self._timers["depth"] = t0
        self.rotation_log: list[dict] = []                # rotation evaluations that switched or were decaying
        self.dynamic_pools: list[dict] = []               # add_pool history {ts, pool, slot}
        self.retired: dict[str, int] = {}                 # retire_pool: pool -> ts (no longer tracked or marked)
        self._entry_fee: dict[str, float | None] = {}            # slot -> active pool's trailing fee % when it became active
        self.slot_active_history: list[dict] = []
        self._active: dict[str, str] = {}
        self._slot_off: dict[str, float] = {}
        self.switch_costs: dict[tuple[str, str, str], list[tuple[int, float]]] = {}
        for s in self.slots:
            self._active[s.name] = str(s.active)
            self._slot_off[s.name] = 0.0
            self.slot_active_history.append({"ts": self.start_ts, "slot": s.name, "pool": str(s.active),
                                             "reason": "T0", "prev": None, "costs": {}})
        management = self.strategy_cfg.get("management") or {}
        management_configs = configs_for_slots(management, self.slot_by_name)
        if management.get("since") is not None and any(cfg["enabled"] for cfg in management_configs.values()):
            self._management = PositionManagement(self, management, self.management_stats, management_configs)
            self._timers["management"] = self.start_ts

    # ------------------------------------------------------------------ setup helpers
    def _pool_ctx(self, pool, meta, snapshot) -> PoolCtx:
        if meta.dex in ("uni_v4", "pcs_infinity_cl"):
            from lpbot.v4.replayer import V4PoolReplayer
            rp = V4PoolReplayer(meta, snapshot, pool_id=meta.address, flash_fees_since=self.flash_fees_since)
        else:
            rp = PoolReplayer(meta, snapshot, flash_fees_since=self.flash_fees_since)
        return PoolCtx(pool, meta, rp, self._quote_idx(meta), _QuoteCoverageCheck(self, pool))

    def _quote_coverage_miss(self, pool: str, ts: int | None, consumer: str, words: tuple[int, ...]) -> bool:
        ts = self.now if ts is None else int(ts)
        since = self.risk_cfg["caps"].get("quote_coverage_since")
        enforced = since is not None and ts >= _utc_ts(since)
        self.quote_coverage_miss_stats.record({"ts": ts, "pool": pool, "consumer": consumer,
                                              "words": list(words), "enforced": enforced})
        return enforced

    def _check_offset(self) -> int:
        h, m = self.check_utc.split(":")
        return int(h) * 3600 + int(m) * 60

    def _quote_idx(self, meta) -> int | None:
        c = self.chains_cfg[meta.chain]
        stables = {s.lower() for s in c.get("stables", [])}
        native = c["wrapped_native"].lower()
        toks = (meta.token0.address, meta.token1.address)
        for pool_set in (stables, {native}):
            for i, t in enumerate(toks):
                if t in pool_set:
                    return i
        return None

    def _build_books(self, apply_caps: bool) -> None:
        for scale, spec in self.scales.items():
            nominal = {s.name: float(spec.get(s.name, 0) if isinstance(spec, dict) else spec) for s in self.slots}
            port = sum(nominal.values())
            chain_used: dict[str, float] = {}
            for s in self.slots:
                nom = nominal[s.name]
                if nom <= 0:
                    continue
                cap = nom
                if apply_caps:
                    usd, _ = allowed_usd(s.name, port, self.risk_cfg, self.targets_cfg, s.active.chain, None, None,
                                         chain_used.get(s.active.chain, 0.0))
                    cap = min(nom, usd)
                if cap <= 0:
                    continue
                chain_used[s.active.chain] = chain_used.get(s.active.chain, 0.0) + cap
                self.capital[(s.name, scale)] = cap
                for p in self.members[s.name]:
                    for arm in self.arms:
                        self.ledger.add_book(BookKey(s.name, p, arm, scale), cap)

    def _catch_up(self, t: int) -> None:
        evs = []
        for i, pk in enumerate(self.tracked):
            for ev in self.source.events_until(pk, t, after=self._cursor[pk]):
                evs.append((ev.ts, i, ev.block, ev.log_index, pk, ev))
        evs.sort(key=lambda e: e[:4])
        self._catching_up = True                  # history before the engine start raises no burn pulses
        for _, _, _, _, pk, ev in evs:
            self._apply_event(pk, ev)
        self._catching_up = False

    # ------------------------------------------------------------------ USD
    def u_pair(self, pool: str, ts: int) -> tuple[float, float]:
        """(USD per raw token0, USD per raw token1) of the pool at `ts`: the quote token's USD (stable = 1, wrapped native
        via the USD reference pool) and the pool's own current price for the other side."""
        ctx = self.ctx[pool]
        meta, qi = ctx.meta, ctx.quote_idx
        p = (ctx.sp / Q96) ** 2
        toks = (meta.token0, meta.token1)
        t = toks[0 if qi is None else qi]
        uq = self.source.usd(meta.chain, t.address, ts) / 10 ** t.decimals
        if qi == 1:
            return uq * p, uq
        return uq, uq / p

    # ------------------------------------------------------------------ event application
    def _depth(self, pk: str) -> float:
        rp = self.ctx[pk].rp
        if self._band_ticks <= 0:
            return rp.liquidity
        return band_depth(rp.ticks, rp.tick, rp.liquidity, self._band_ticks)

    def _on_depth(self, t: int) -> None:
        for pk in self.slot_pools:
            self._sample_liq(pk, t, self._depth(pk))
        self._timers["depth"] = t + self._depth_every

    def _sample_liq(self, pk: str, ts: int, liq) -> None:
        """Causal step sample of the pool's active liquidity after an event. Samples sharing a timestamp collapse to the
        last one (a same-tx mint+burn leaves no trace); repeated values are dropped."""
        lst = self._liq[pk]
        if lst and lst[-1][0] == ts:
            lst[-1] = (ts, liq)
            if len(lst) > 1 and lst[-2][1] == liq:
                lst.pop()
        elif not lst or lst[-1][1] != liq:
            lst.append((ts, liq))

    def _apply_event(self, pk: str, ev) -> None:
        ctx = self.ctx[pk]
        rp = ctx.rp
        rec = rp.apply(ev)
        self._observe_wide_pool(pk, ev.ts)
        if pk in self._liq and self._band_ticks <= 0:
            self._sample_liq(pk, ev.ts, rp.liquidity)
        self._cursor[pk] = (ev.block, ev.log_index)
        self.n_events += 1
        if rec.kind != "swap" or pk not in self.swap_log:
            if rec.kind == "flash" and any(f0 or f1 for f0, f1 in rec.virtual_fees.values()):
                u0, u1 = self.u_pair(pk, ev.ts)
                for pid, (f0, f1) in rec.virtual_fees.items():
                    if f0 or f1:
                        self.ledger.accrue(self.ledger.by_pos_id[pid], f0, f1, u0, u1)
            if self._management is not None:
                self._management.on_pool_event(pk, ev.ts)
            return
        u0, u1 = self.u_pair(pk, ev.ts)
        lp_tokens = sum(s.fee_amount - s.protocol_fee for s in rec.steps)
        self.swap_log[pk].append((ev.ts, ev.sqrt_price_x96 / Q96, lp_tokens * (u0 if rec.zero_for_one else u1),
                                  ev.liquidity, u1))
        for pid, (f0, f1) in rec.virtual_fees.items():
            if f0 or f1:
                self.ledger.accrue(self.ledger.by_pos_id[pid], f0, f1, u0, u1)
        if self._management is not None:
            self._management.on_pool_event(pk, ev.ts, (u0, u1))

    # ------------------------------------------------------------------ main loop
    def run_until(self, ts: int) -> None:
        ts = int(ts)
        if ts < self.now:
            return
        evs = []
        for i, pk in enumerate(self.tracked):
            for ev in self.source.events_until(pk, ts, after=self._cursor[pk]):
                evs.append((ev.ts, i, ev.block, ev.log_index, pk, ev))
        evs.sort(key=lambda e: e[:4])
        i = 0
        while True:
            (t_act, _), name = min(((t, _PRIO.index(n)), n) for n, t in self._timers.items())
            if i < len(evs) and evs[i][0] <= t_act:
                _, _, _, _, pk, ev = evs[i]
                i += 1
                self._apply_event(pk, ev)
                continue
            if t_act > ts:
                break
            getattr(self, f"_on_{name}")(t_act)
        self.now = ts

    # ------------------------------------------------------------------ timers
    def _on_sample(self, t: int) -> None:
        for pk in self.tracked:
            self.hourly[pk].append((t, log_price(self.ctx[pk].sp)))
        self._timers["sample"] = t + HOUR

    def _mark_all(self, t: int, replace: bool = False, pools: set[str] | None = None) -> None:
        cache: dict[str, tuple[float, float]] = {}
        for key, book in self.ledger.books.items():
            if book.state == "pending" or (pools is not None and key.pool not in pools) or key.pool in self.retired:
                continue
            if key.pool not in cache:
                cache[key.pool] = self.u_pair(key.pool, t)
            u0, u1 = cache[key.pool]
            self.ledger.mark(book, self.ctx[key.pool], t, u0, u1, replace=replace)

    def _on_mark(self, t: int) -> None:
        self._mark_all(t)
        self._timers["mark"] = t + self.mark_every

    # ------------------------------------------------------------------ kill switch
    def _risky_usd(self, pool: str, u0: float, u1: float) -> float:
        ctx = self.ctx[pool]
        ri = 1 if ctx.quote_idx in (None, 0) else 0
        t = (ctx.meta.token0, ctx.meta.token1)[ri]
        return (u0, u1)[ri] * 10 ** t.decimals

    def _book(self, slot: str, pool: str, arm: str, scale: str) -> Book | None:
        return self.ledger.books.get(BookKey(slot, pool, arm, scale))

    def _slot_equity(self, slot: str, scale: str, arm: str, t: int) -> float | None:
        pool = self._active[slot]
        b = self._book(slot, pool, arm, scale)
        if b is None or b.state == "pending":
            return None
        u0, u1 = self.u_pair(pool, t)
        return self._slot_off[slot] + self.ledger.valuation(b, self.ctx[pool], t, u0, u1).equity

    def _evaluate_kills(self, t: int) -> None:
        obs = Observations()
        for pk in self.slot_pools:
            slot = self.slot_by_name[self.pool_slot[pk]]
            u0, u1 = self.u_pair(pk, t)
            pts = self._price_pts[pk]
            pts.append((t, self._risky_usd(pk, u0, u1)))
            while pts and pts[0][0] < t - 8 * DAY:
                pts.pop(0)
            so = SlotObs(slot=pk, klass=slot.klass, chain=self.ctx[pk].meta.chain, prices=list(pts))
            b = self._book(slot.name, pk, "primary", self.risk_scale) or next(
                (x for k, x in self.ledger.books.items() if k.pool == pk and k.arm not in self._wide_arms), None)
            if b is not None and b.state == "open":
                so.exit_cost_bps = self.ledger.exit_cost_bps(b, self.ctx[pk], u0, u1, ts=t,
                                                           consumer="engine.kill.local_exit")
            sister = self.anchors.get(pk)
            if sister in self.ctx and slot.klass == "stock":
                s0, s1 = self.u_pair(sister, t)
                pb = self._risky_usd(sister, s0, s1)
                if pb > 0:
                    a = self._anchor_pts[pk]
                    a.append((t, pts[-1][1] / pb - 1.0))
                    while a and a[0][0] < t - 7200:
                        a.pop(0)
                    so.anchor_dev = list(a)
            lst = self._liq[pk]                       # keep one sample at/before the baseline window start
            cutoff = t - int(self.risk_cfg["kill"]["liquidity_drop"]["baseline_window_s"]) - 1
            while len(lst) > 1 and lst[1][0] <= cutoff:
                lst.pop(0)
            so.active_liq = [(a, float(b)) for a, b in lst]
            ext = self._ext.get(pk)
            if ext:
                so.token = TokenStatus(**{k: ext[k] for k in _EXT_TOKEN if k in ext})
                so.top10_pct = list(ext["series"]["top10_pct"])
                so.tvl = list(ext["series"]["tvl"])
                # C93: the runner quotes only an open book, so after the book closes the last reading would stand
                # for ever (E17: CaptainBNB held EXIT_SLOT on one 191bp reading); from the since key on it is ignored
                ob = self.risk_cfg["kill"].get("exit_quote_open_book_since")
                held = b is not None and b.state == "open"
                if ext.get("exit_cost_bps") is not None and (held or ob is None or t < _utc_ts(ob)):
                    so.exit_cost_bps = ext["exit_cost_bps"]
                    so.exit_cost_ts = ext.get("exit_cost_ts")       # the reading's time (C89)
                so.stable = ext.get("stable")
            obs.slots[pk] = so
        total, n = 0.0, 0
        for s in self.slots:
            e = self._slot_equity(s.name, self.risk_scale, "primary", t)
            if e is not None:
                total, n = total + e, n + 1
        if n:
            self._port_eq.append((t, total))
        obs.portfolio.equity = list(self._port_eq)
        for chain, pf in self._ext_pf.items():
            obs.portfolio.stable_prices.update(pf.get("stable_prices", {}))
            if "feed_last_update" in pf:
                obs.portfolio.feed_last_update[chain] = pf["feed_last_update"]
            if "rpc_price_disagreement" in pf:
                obs.portfolio.rpc_price_disagreement[chain] = pf["rpc_price_disagreement"]
            if "gas_ratio" in pf:
                obs.portfolio.gas_price[chain], obs.portfolio.gas_baseline[chain] = pf["gas_ratio"], 1.0
        events = self.ks.evaluate(t, obs)
        live_event = self.ks.observe_live_slot(
            self.live_slot, t, self._slot_equity(self.live_slot, self.risk_scale, "primary", t)
            if self.ks.layers_active(t) else None)
        if live_event is not None:
            events.append(live_event)  # trigger_exit already appended it to kill_log exactly once
        exited: set[str] = set()
        for ev in events:
            if ev.level == KillLevel.EXIT_SLOT and ev.slot:
                pool = self._active[ev.slot] if ev.trigger == "live_slot_drawdown_exit" else ev.slot
                if self._exit_pool(pool, t, ev.trigger):
                    exited.add(pool)
            elif ev.level == KillLevel.HALT_ALL:
                for pk in self.slot_pools:
                    if self._exit_pool(pk, t, ev.trigger):
                        exited.add(pk)
        if self._management is not None:
            self._management.before_switch(t)
        if not self.ks.halted:
            for s in self.slots:
                if self._active[s.name] in exited:
                    self._switch_after_kill(s, t)

    def _on_kill(self, t: int) -> None:
        self._evaluate_kills(t)
        # Only already-open wide books may act here, after physical risk exits.
        # Reuse the existing clock; do not activate management or move any legacy timer.
        self._check_wide_due(t)
        self._timers["kill"] = t + self.kill_every

    def _on_calendar(self, t: int) -> None:
        """Evaluate a planned R2 transition exactly at its boundary.

        Calendar transitions are additional to the fixed kill grid: advancing
        them must not move the ordinary kill timer, which preserves pre-R2
        replay scheduling.  The KillSwitch owns validation and the next-boundary
        calculation, including DST and the re-entry gate.
        """
        self._evaluate_kills(t)
        nxt = self.ks.next_calendar_transition(t)
        if nxt is None:
            self._timers.pop("calendar", None)
        elif nxt > t:
            self._timers["calendar"] = nxt
        else:
            raise ValueError("calendar transition did not advance")

    def _exit_pool(self, pool: str, t: int, trigger: str) -> bool:
        u0, u1 = self.u_pair(pool, t)
        did = False
        for key, b in self.ledger.books.items():
            if key.pool == pool and b.state == "open":
                e = self.ledger.exit(b, self.ctx[pool], t, u0, u1, trigger)
                if e is not None:
                    if key.arm not in self._wide_arms:
                        did = True
                        self.kill_exits.append({"ts": t, "key": tuple(key), "trigger": trigger})
                    if self._management is not None:
                        self._management.after_exit(b, self.ctx[pool], t, (u0, u1), e)
        self._observe_wide_pool(pool, t)
        return did

    # ------------------------------------------------------------------ switching
    def _slot_blocked(self, slot: str, t: int) -> bool:
        return ((self.ks.layers_active(t) and self.ks.is_held(slot)) or
                (self._management is not None and self._management.blocked(slot, t)))

    def slot_level(self, slot: str, pool: str, t: int) -> KillLevel:
        level = self.ks.level(pool, t)
        return (KillLevel.EXIT_SLOT if self.ks.layers_active(t) and self.ks.is_held(slot)
                and level != KillLevel.HALT_ALL else level)

    def _switch_after_kill(self, slot, t: int) -> None:
        if self._slot_blocked(slot.name, t):
            return
        act = self._active[slot.name]
        cands = list(self.members[slot.name])
        rot = self.rotation.get(slot.name)
        if rot and rot["same_chain"]:
            ch = self.ctx[act].meta.chain
            cands = [p for p in cands if self.ctx[p].meta.chain == ch]
        if slot.name in self.rotation:                 # rotating slot: best trailing net first, then config order
            sc = self._rotation_scores(slot.name, t)

            def rank(p: str) -> tuple:
                net = (sc.get(p) or {}).get("net")
                return (0, -net) if net is not None else (1, 0.0)
            cands.sort(key=rank)
        for cand in cands:
            if cand == act:
                continue
            b = self._book(slot.name, cand, "primary", self.risk_scale)
            if (self.can_be_active(cand) and self.ks.can_enter(cand, t)
                    and b is not None and b.state == "open"):
                self.switch_slot(slot.name, cand, t, "kill_exit")
                return

    def switch_slot(self, slot: str, new_pool: str, t: int, reason: str) -> None:
        if self._slot_blocked(slot, t):
            if self._management is not None and self._management.active(t, slot):
                self._management._state_event(slot, t, "switch_rejected", reason=reason, target=new_pool)
            return
        old = self._active[slot]
        if new_pool == old:
            return
        # A soft pool-drop alert deliberately leaves its existing position alone, but it
        # is never a valid destination.  Most paths filter candidates before reaching
        # here; keep this final guard for durable owner-directed switches as well.
        # It intentionally applies only to KS's new entry restrictions, so
        # legacy direct switches retain their pre-existing hard-kill semantics.
        # Do not derive this from can_open/can_enter: a concurrent legacy hard
        # trigger makes both false but must not hide an R1/R2 restriction.
        if self.ks.entry_restricted(new_pool, t):
            if self._management is not None and self._management.active(t, slot):
                self._management._state_event(slot, t, "switch_rejected", reason=reason, target=new_pool)
            return
        # the decay baseline belongs to the pool that was active (C42): freeze the NEW pool's trailing fee at the
        # switch for every reason (rotate / decay / kill / weekly / owner). It is read from a mark AT t: a kill / owner
        # switch lands between the hourly marks, and the last hourly mark would be a stale reading (C42 review F,
        # round 3). A mark already at t is kept as is (an hourly rotation: exactly the reading it scored), the re-mark
        # below replaces it after the switch costs. Not scorable now (no full window, idle in the window) -> an
        # explicit None: no decay exit during this tenure, never backfilled by a later, lower reading
        rot = self.rotation.get(slot)
        if rot is not None:
            self._mark_all(t, pools={new_pool})
        baseline = self._trailing(slot, new_pool, t, int(rot["window_h"] * HOUR)) if rot is not None else None
        costs: dict[str, float] = {}
        cache = {old: self.u_pair(old, t), new_pool: self.u_pair(new_pool, t)}
        for scale in self.scales:
            for arm in self.arms:
                bo, bn = self._book(slot, old, arm, scale), self._book(slot, new_pool, arm, scale)
                if bo is None or bn is None:
                    continue
                c = self._switch_cost(bo, bn, cache[old], cache[new_pool], t)
                self.switch_costs.setdefault((slot, arm, scale), []).append((t, c))
                if arm == "primary":
                    costs[scale] = c
        # slot-level equity offset keeps the portfolio equity series continuous (k1000 primary)
        e_old = self._slot_equity(slot, self.risk_scale, "primary", t)
        self._mark_all(t, replace=True, pools={old, new_pool})
        self._active[slot] = new_pool
        if rot is not None:
            self._entry_fee[slot] = baseline["fee"] if baseline is not None else None
        bn = self._book(slot, new_pool, "primary", self.risk_scale)
        if e_old is not None and bn is not None and bn.state != "pending":
            u0, u1 = cache[new_pool]
            e_new = self.ledger.valuation(bn, self.ctx[new_pool], t, u0, u1).equity
            sc = costs.get(self.risk_scale, 0.0)
            self._slot_off[slot] = e_old - e_new - sc
        self.slot_active_history.append({"ts": t, "slot": slot, "pool": new_pool, "reason": reason, "prev": old,
                                         "costs": costs})
        self.ledger.log(t, BookKey(slot, new_pool, "primary", self.risk_scale), "switch", prev=old, reason=reason,
                        costs=costs)

    def _convert_cost(self, chain: str, q_in: str, q_out: str, value_usd: float, t: int, *,
                      pool: str | None = None, target_pool: str | None = None) -> float:
        """USD cost of converting `value_usd` of quote token q_in into q_out on `chain` (cross-denomination switch,
        e.g. WETH -> USDT): exact quote on the chain's USD reference pool when it connects the two tokens, else
        `QUOTE_CONVERT_FALLBACK_BPS` of the value. Gas is charged by the caller. Failed connecting-pool quotes are
        diagnosed separately from coverage misses, even while coverage enforcement is off; the fallback is unchanged.
        `pool` / `target_pool` identify the switch's source / target pools (None for a standalone cost query)."""
        ref = (self.chains_cfg.get(chain) or {}).get("usd_ref_pool")
        rk = f"{chain}:{ref.lower()}" if ref else None
        if rk in self.ctx and value_usd > 0:
            ctx = self.ctx[rk]
            t0, t1 = ctx.meta.token0.address.lower(), ctx.meta.token1.address.lower()
            if {q_in.lower(), q_out.lower()} == {t0, t1}:
                def record_failure(reason):
                    self.quote_conversion_fallback_stats.record({
                        "ts": int(t), "pool": pool, "target_pool": target_pool, "connector_pool": rk,
                        "reason": reason, "quote_in": q_in.lower(), "quote_out": q_out.lower(),
                        "value_usd": value_usd, "fallback_bps": QUOTE_CONVERT_FALLBACK_BPS,
                    })

                z = q_in.lower() == t0
                u0, u1 = self.u_pair(rk, t)
                u_in, u_out = (u0, u1) if z else (u1, u0)
                if u_in > 0:
                    q = _quote_leg(ctx, z, int(value_usd / u_in), ts=t, consumer="engine.switch.convert",
                                   on_failure=record_failure)
                else:
                    q = None
                    record_failure("non_positive_input_price")
                if q is not None:
                    cin, out = q
                    return max(0.0, cin * u_in - out * u_out)
        return value_usd * QUOTE_CONVERT_FALLBACK_BPS / 1e4

    def _switch_cost(self, bo: Book, bn: Book, uo: tuple[float, float], un: tuple[float, float],
                     t: int | None = None) -> float:
        """USD cost of moving the slot's money old -> new pool: exit leg of the old position (if still open) priced with the
        exact quote + gas, and the entry leg (all-quote holdings -> the new position's ratio) + gas. A change of quote
        token on the same chain (e.g. WBNB -> USDT) adds the conversion swap (`_convert_cost`) + gas."""
        led = self.ledger
        co, cn = self.ctx[bo.key.pool], self.ctx[bn.key.pool]
        gas_ts = self.now if t is None else t
        if bo.cash is not None:
            return self._cash_switch_cost(bo, bn, uo, un, self.now if t is None else t)
        cost = 0.0
        value = led.holdings(bo, co, *uo)
        if bo.state == "open":
            bps = led.exit_cost_bps(bo, co, *uo, ts=t, consumer="engine.switch.exit")
            cost += (value * bps / 1e4 if bps else 0.0) + led.gas_for(co, gas_ts)
        if co.quote_idx is not None and cn.quote_idx is not None and value > 0:
            qo = (co.meta.token0, co.meta.token1)[co.quote_idx].address.lower()
            qn = (cn.meta.token0, cn.meta.token1)[cn.quote_idx].address.lower()
            if qo != qn:                       # e.g. WETH-quoted -> USDT-quoted pool: one extra swap + gas
                cost += self._convert_cost(co.meta.chain, qo, qn, value, self.now if t is None else t,
                                           pool=bo.key.pool, target_pool=bn.key.pool) + led.gas_for(co, gas_ts)
        if bn.position is not None and cn.quote_idx is not None and value > 0:
            qi = cn.quote_idx
            uq = un[qi]
            h = [0, 0]
            h[qi] = int(value / uq)
            plan, ok = _plan_rebalance(cn, h[0], h[1], bn.position.tick_lower, bn.position.tick_upper, *un,
                                       ts=t, consumer="engine.switch.entry")
            if not ok:
                cost += value              # fail-safe: an entry leg that cannot be fully quoted blocks the switch
            elif plan is not None:
                cost += plan.cost_usd
            cost += led.gas_for(cn, gas_ts)
        return cost

    def _cash_switch_cost(self, bo: Book, bn: Book, uo, un, t: int) -> float:
        """Paper cash books can also hold unsold pool assets: price each real balance, never relabel it USDT."""
        led = self.ledger
        co, cn = self.ctx[bo.key.pool], self.ctx[bn.key.pool]
        amounts = led.amounts(bo, co)
        cost, available = 0.0, 0.0
        if cn.quote_idx is None:
            return led.holdings(bo, co, *uo)  # no known entry denomination: full-value fail-safe
        target = (cn.meta.token0, cn.meta.token1)[cn.quote_idx].address.lower()

        def convert(source, value):
            nonlocal cost, available
            if value <= 0:
                return
            fee = 0.0
            if source.lower() != target:
                # Keep the existing connection-pool quote / 10bp fallback policy, separately for each balance.
                fee = self._convert_cost(co.meta.chain, source.lower(), target, value, t,
                                         pool=bo.key.pool, target_pool=bn.key.pool)
                cost += fee + led.gas_for(co, t)
            # Preserve the legacy estimate's entry sizing before connection-conversion costs; gas is separate too.
            available += value

        if co.quote_idx is None:
            cost += sum(amount * price for amount, price in zip(amounts, uo))
        else:
            qi, ri = co.quote_idx, 1 - co.quote_idx
            proceeds = amounts[qi] * uo[qi]
            if amounts[ri] > 0:
                quote = _quote_leg(co, ri == 0, amounts[ri], ts=t, consumer="engine.switch.cash_risk_exit")
                if quote is None:
                    # A still-unsellable leg costs its FULL value and contributes no money to conversion/entry.
                    cost += amounts[ri] * uo[ri]
                else:
                    cin, out = quote
                    proceeds += out * uo[qi]
                    cost += max(0.0, cin * uo[ri] - out * uo[qi])
            if bo.state == "open" or amounts[ri] > 0:
                cost += led.gas_for(co, t)
            convert((co.meta.token0, co.meta.token1)[qi].address, proceeds)
        convert(bo.cash.token.address, bo.cash.usd)
        if bn.position is not None and available > 0:
            h = [0, 0]
            h[cn.quote_idx] = int(available / un[cn.quote_idx])
            plan, ok = _plan_rebalance(cn, h[0], h[1], bn.position.tick_lower, bn.position.tick_upper, *un,
                                       ts=t, consumer="engine.switch.entry")
            cost += available if not ok else (0.0 if plan is None else plan.cost_usd)
            cost += led.gas_for(cn, t)
        return cost

    # ------------------------------------------------------------------ rotation engine (addendum v2)
    def _trailing(self, slot: str, pool: str, t: int, window_s: int) -> dict | None:
        """Trailing-window net/fee % of the primary arm's risk-scale book, None without a full window of marks."""
        b = self._book(slot, pool, "primary", self.risk_scale)
        if b is None or not b.marks or b.marks[0].ts > t - window_s:
            return None
        # a book that sat idle in its proceeds during the window (kill exit, cooldown, re-entry) is not scored until a
        # full window of LP time has passed: on the inception basis the idle hours score the deposit basket's price
        # move (a meme that keeps dumping after the kill reads as a large positive net), not LP performance (C42)
        if b.idle_within(t - window_s, t):
            return None
        st = window_stats(b.mark_at(t - window_s), b.mark_at(t))
        rot = self.rotation.get(slot) or {}
        since = rot.get("score_basis_since")
        key = "net_w_pct" if rot.get("score_basis") == "window" and (since is None or t >= _utc_ts(since)) else "net_pct"
        if st[key] is None:
            return None
        # both bases ride along for the status page only (C27): rotation_decision reads "net" / "fee"
        return {"net": st[key], "fee": st["fee_pct"], "net_incep": st["net_pct"], "net_w": st["net_w_pct"]}

    def _rotation_scores(self, slot: str, t: int) -> dict[str, dict | None]:
        rot = self.rotation[slot]
        w = int(rot["window_h"] * HOUR)
        since = rot.get("score_since")
        if rot.get("score", "net") == "net" or (since is not None and t < _utc_ts(since)):
            return {p: self._trailing(slot, p, t, w) for p in self.members[slot]}
        out: dict[str, dict | None] = {}
        for p in self.members[slot]:
            s = self._trailing(slot, p, t, w)
            if s is None:
                out[p] = None
                continue
            lg = self._trailing(slot, p, t, 2 * w)        # loss over 2x the window, pro-rated: a round trip cut by
            loss = (lg["fee"] - lg["net"]) / 2 if lg else (s["fee"] - s["net"])   # the window edge is not income
            out[p] = {"net": s["fee"] - max(0.0, loss), "fee": s["fee"]}
        return out

    def _eligible(self, slot: str, pool: str, t: int) -> bool:
        if self._slot_blocked(slot, t):
            return False
        b = self._book(slot, pool, "primary", self.risk_scale)
        rot = self.rotation.get(slot)
        if rot and rot["same_chain"] and self.ctx[pool].meta.chain != self.ctx[self._active[slot]].meta.chain:
            return False
        return (self.can_be_active(pool) and self.ks.can_enter(pool, t) and b is not None and b.state == "open")

    def _on_rotate(self, t: int) -> None:
        if self._management is not None:
            self._management.before_switch(t)
        for slot in self.slots:
            rot = self.rotation.get(slot.name)
            if rot is None or self.ks.halted or self._slot_blocked(slot.name, t):
                continue
            act = self._active[slot.name]
            scores = self._rotation_scores(slot.name, t)
            elig = {p: v for p, v in scores.items() if p == act or self._eligible(slot.name, p, t)}
            cs = rot["cost_scale"] if rot["cost_scale"] in self.scales else self.risk_scale
            cap = self.capital.get((slot.name, cs))
            cost_pct: dict[str, float] = {}
            if cap:
                bo = self._book(slot.name, act, "primary", cs)
                for p in elig:
                    bn = self._book(slot.name, p, "primary", cs)
                    if p != act and bo is not None and bn is not None:
                        cost_pct[p] = 100.0 * self._switch_cost(bo, bn, self.u_pair(act, t), self.u_pair(p, t), t) / cap
            last = max(h["ts"] for h in self.slot_active_history if h["slot"] == slot.name)
            dwell_ok = t - last >= rot["min_dwell_h"] * HOUR
            a = scores.get(act)
            # the T0 pool was never switched into: its baseline is its first full-window reading (no switch time to
            # freeze at); every later active pool's baseline was frozen by switch_slot, possibly as an explicit None
            if slot.name not in self._entry_fee and a is not None:
                self._entry_fee[slot.name] = a["fee"]
            ef = self._entry_fee.get(slot.name)
            decaying = bool(a is not None and ef is not None and ef > 0 and a["fee"] < rot["decay_frac"] * ef)
            nb = rot.get("noback_h") or 0
            nb_since = rot.get("noback_since")
            if nb_since is not None and t < _utc_ts(nb_since):
                nb = 0
            left = frozenset(h["prev"] for h in self.slot_active_history
                             if nb > 0 and h["slot"] == slot.name and h.get("reason") in ("rotate", "decay")
                             and t - h["ts"] < nb * HOUR)
            target, reason, detail = rotation_decision(act, elig, cost_pct, rot, dwell_ok, decaying, left)
            if target is not None or decaying:
                self.rotation_log.append({"ts": t, "slot": slot.name, "active": act, "target": target, "reason": reason,
                                          "entry_fee": ef, **detail})
            if target is not None:
                self.switch_slot(slot.name, target, t, reason)          # freezes the target's baseline (its fee now)
        self._timers["rotate"] = t + int(min(r["every_s"] for r in self.rotation.values()))

    def add_pool(self, pool: str, slot: str, t: int, sigma_seed: float | None = None) -> bool:
        """Start paper-tracking `pool` as a member of `slot` at engine time t (== self.now): replayer from the source's
        snapshot, catch-up of its stored events <= t, books for every arm/scale at the slot's capital, then an immediate
        strategy check so the shadow books open now (sigma_seed stands in until 24 hourly samples exist). Deterministic
        when replayed at the same t (the runner journals every add). Returns False if the pool is already a member."""
        if pool in self.pool_slot:
            return False
        if t != self.now:
            raise ValueError("add_pool must be called at the engine's current time")
        if pool not in self.ctx:
            meta = self.source.meta(pool)
            self.ctx[pool] = self._pool_ctx(pool, meta, self.source.initial_snapshot(pool))
            self._cursor[pool] = None
            self.tracked.append(pool)
            self.hourly[pool] = []
        ctx = self.ctx[pool]
        self.slot_pools.append(pool)
        self.pool_slot[pool] = slot
        self.members[slot].append(pool)
        self.swap_log[pool] = []
        self._price_pts[pool], self._anchor_pts[pool] = [], []
        self._liq[pool] = [(ctx.rp.state.ts, self._depth(pool))]
        if sigma_seed is not None:                      # an explicit 0.0 is a seed too (C28 review P3)
            self.sigma_fallback[pool] = float(sigma_seed)
        self._catching_up = True
        for ev in self.source.events_until(pool, t, after=self._cursor[pool]):
            self._apply_event(pool, ev)
        self._catching_up = False
        for scale in self.scales:
            cap = self.capital.get((slot, scale))
            if cap:
                for arm in self.arms:
                    self.ledger.add_book(BookKey(slot, pool, arm, scale), cap)
        if self._management is not None:
            self._management.register_pool(pool)
        self._register_wide_pool(pool)
        self._check_pool(slot, pool, t)
        self.dynamic_pools.append({"ts": t, "pool": pool, "slot": slot})
        return True

    def retire_pool(self, pool: str, t: int) -> bool:
        """Stop paper-tracking a dynamically added pool at engine time t (== self.now): its open shadow books are
        exited (trigger "retired", not a kill), it leaves the slot's members (never scored or a target again) and its
        events are no longer replayed or marked. The runner retires the worst stale member when the universe's dynamic
        cap is (nearly) full and journals it (kind=retire_pool) so rebuilds replay it. A retired pool is never re-added
        in the same run. Returns False if `pool` is not a live dynamic member or is its slot's active pool."""
        if t != self.now:
            raise ValueError("retire_pool must be called at the engine's current time")
        slot = self.pool_slot.get(pool)
        if pool in self.retired or not any(d["pool"] == pool for d in self.dynamic_pools) or self._active[slot] == pool:
            return False
        u0, u1 = self.u_pair(pool, t)
        for key, b in self.ledger.books.items():
            if key.pool == pool and b.state == "open":
                entry = self.ledger.exit(b, self.ctx[pool], t, u0, u1, "retired")
                if entry is not None and self._management is not None:
                    self._management.after_exit(b, self.ctx[pool], t, (u0, u1), entry)
        self._observe_wide_pool(pool, t)
        self._mark_all(t, replace=True, pools={pool})
        self.retired[pool] = t
        if self._management is not None:
            self._management.retire_pool(pool)
        self.members[slot].remove(pool)
        self.slot_pools.remove(pool)
        anchors = {*self.anchors.values(), *(f"{ch}:{c['usd_ref_pool']}" for ch, c in self.chains_cfg.items()
                                             if c.get("usd_ref_pool"))}
        if pool not in anchors:
            self.tracked.remove(pool)
        return True

    def _on_week(self, t: int) -> None:
        if self._management is not None:
            self._management.before_switch(t)
        self._mark_all(t)
        sk = self.risk_scale
        w1, w0 = t, t - WEEK
        w00 = t - 2 * WEEK
        for slot in self.slots:
            if self._slot_blocked(slot.name, t):
                continue
            if slot.name in self.rotation or len(self.members[slot.name]) < 2:
                continue
            pools = list(self.members[slot.name])

            def nets(pool: str) -> list:
                b = self._book(slot.name, pool, "primary", sk)
                out = []
                for a, bnd in ((w00, w0), (w0, w1)):
                    if b is None or not b.marks or b.marks[0].ts > a:
                        out.append(None)
                        continue
                    st = window_stats(b.mark_at(a), b.mark_at(bnd))
                    out.append(st["net_pct"])
                return out
            act = self._active[slot.name]
            backups = {p: nets(p) for p in pools if p != act}
            gates = {p: self.can_be_active(p) and self.ks.can_enter(p, t) and getattr(self._book(slot.name, p, "primary", sk), "state", "") == "open"
                     for p in backups}
            target = switch_decision(nets(act), backups, gates)
            if target is not None:
                self.switch_slot(slot.name, target, t, "weekly")
        self._timers["week"] = t + WEEK

    # ------------------------------------------------------------------ strategy checks
    def _on_management(self, t: int) -> None:
        self._management.tick(t)

    def _next_check_after(self, t: int) -> int:
        if self.check_every:
            return t + int(self.check_every)
        off = self._check_offset()
        return ((t - off) // DAY + 1) * DAY + off

    def _on_check(self, t: int) -> None:
        self._timers["check"] = self._next_check_after(t)
        if self.check_every:
            fire = self._last_check is None or t - self._last_check >= self.check_every
        else:
            fire = is_check_time(t, self._last_check, self.check_utc)
        if not fire:
            return
        self._last_check = t
        for slot in self.slots:
            if self._management is not None and self._management.active(t, slot.name):
                self._management.check_slot(slot.name, t)
                continue
            for pk in self.members[slot.name]:
                self._check_pool(slot.name, pk, t)

    def _check_pool(self, slot: str, pk: str, t: int) -> None:
        ctx = self.ctx[pk]
        u = self.u_pair(pk, t)
        lvl = self.slot_level(slot, pk, t)
        inrange_usd = 2.0 * ctx.rp.liquidity * (ctx.sp / Q96) * u[1]
        for arm in self.arms:
            cfg = self.range_cfg(slot, arm, pk, t)
            for scale in self.scales:
                b = self._book(slot, pk, arm, scale)
                if b is not None:
                    self._decide_and_act(b, ctx, t, u, lvl, cfg, inrange_usd)

    def range_cfg(self, slot: str, arm: str, pk: str, t: int) -> dict:
        """Flat range-strategy config of (slot, arm) for pool pk at engine time t: the arm config, plus
        `slot_primary[slot]` for the primary arm once t >= its `since`, plus the pool's sigma fallback."""
        since, extra = self._slot_primary.get(slot, (0, {})) if arm == "primary" else (0, {})
        if t < since:
            extra = {}
        return {**self._arm_cfg[arm], **extra, "fallback_sigma": self.sigma_fallback.get(pk)}

    def _dyn_cap(self, b: Book, ctx: PoolCtx, u, inrange_usd: float, *, t: int,
                 tick_lower: int, tick_upper: int) -> float:
        """§5.1 liquidity caps (share of in-range liquidity, exit cost at mint) for a (re)deployment of this book."""
        caps = {"caps": {k: v for k, v in self.risk_cfg["caps"].items() if k not in ("slot_share", "chain_share")}}
        since = self.risk_cfg["caps"].get("mint_exit_cost_new_position_since")
        if since is not None and t >= _utc_ts(since):
            # Size with the other caps first: the exit gate must quote what deploy would actually mint.
            size, _ = allowed_usd(b.key.slot, b.capital, caps, None, ctx.meta.chain, inrange_usd, None)
            if size <= 0:
                return 0.0
            exit_bps = self.ledger.mint_exit_cost_bps(b, ctx, tick_lower, tick_upper, *u, max_usd=size, ts=t)
        else:
            exit_bps = self.ledger.exit_cost_bps(b, ctx, *u, ts=t,
                                                consumer="engine.mint.legacy_exit") if b.position is not None else None
        usd, _ = allowed_usd(b.key.slot, b.capital, caps, None, ctx.meta.chain, inrange_usd, exit_bps)
        return usd

    def _wallet_open_plan(self, b: Book, ctx: PoolCtx, u, inrange_usd: float, *, t: int,
                          tick_lower: int, tick_upper: int):
        """Management-only pending entry: size once, gate its actual mint, and return that plan for execution."""
        caps = {"caps": {k: v for k, v in self.risk_cfg["caps"].items() if k not in ("slot_share", "chain_share")}}
        size, _ = allowed_usd(b.key.slot, b.capital, caps, None, ctx.meta.chain, inrange_usd, None)
        if size <= 0:
            return None
        plan = self.ledger.plan_open_wallet(ctx, t, tick_lower, tick_upper, *u, capital=min(b.capital, size))
        since = self.risk_cfg["caps"].get("mint_exit_cost_new_position_since")
        if since is not None and t >= _utc_ts(since):
            exit_bps = self.ledger.wallet_open_exit_cost_bps(ctx, plan)
            allowed, _ = allowed_usd(b.key.slot, b.capital, caps, None, ctx.meta.chain, inrange_usd, exit_bps)
            if allowed <= 0:
                return None
        return plan

    def _decide_and_act(self, b: Book, ctx: PoolCtx, t: int, u, lvl: KillLevel, cfg: dict, inrange_usd: float) -> None:
        # A pending initial open and an idle-book re-entry are new capital going
        # into this pool.  R1/R2 may block those entries while leaving an
        # already-open position free to remove and re-mint.  Keep this ahead of
        # both management and legacy paths so their different wallet models
        # cannot bypass the same candidate-entry rule.
        if b.state != "open" and self.ks.entry_restricted(ctx.key, t):
            self.decisions.append({"ts": t, "key": tuple(b.key), "kill_level": lvl.value,
                                   "action": "blocked", "reason": "KS entry restricted"})
            return
        manager = self._management
        if manager is not None and not manager.tracking(t,b.key.slot):
            manager = None  # No passive history, wallet model or management metadata for a disabled slot.
        if manager is not None and manager.active(t,b.key.slot):
            manager.execute(b, ctx, t, u, lvl, cfg, inrange_usd)
            self._observe_wide_book(b, ctx, t)
            return
        before = manager.snapshot(b, ctx, u) if manager is not None else None
        first = len(self.ledger.entries)
        capture = {} if manager is not None else None
        self._legacy_decide_and_act(b, ctx, t, u, lvl, cfg, inrange_usd, capture=capture)
        if manager is not None and len(self.ledger.entries) > first:
            manager.note_deploy(b, ctx, t, u, before, self.ledger.entries[-1],
                                wallet=manager.wallet_for_cap(before, u, capture.get("cap")))
        self._observe_wide_book(b, ctx, t)

    def _legacy_decide_and_act(self, b: Book, ctx: PoolCtx, t: int, u, lvl: KillLevel, cfg: dict, inrange_usd: float,
                               *, capture: dict | None = None) -> None:
        rec = {"ts": t, "key": tuple(b.key), "kill_level": lvl.value}
        if self.ks.halted or lvl != KillLevel.NONE:
            rec.update(action="blocked", reason=f"kill level {lvl.value}")
            self.decisions.append(rec)
            return
        pos = b.position
        d = self._range_decision(b, ctx, t, cfg)
        rec.update(action=d.action.value, reason=d.reason, sigma=d.sigma_daily, half_width=d.half_width,
                   tick_lower=d.tick_lower, tick_upper=d.tick_upper)
        if d.action == Action.HOLD:
            self.decisions.append(rec)
            return
        cap = self._dyn_cap(b, ctx, u, inrange_usd, t=t, tick_lower=d.tick_lower, tick_upper=d.tick_upper)
        if capture is not None:
            capture["cap"] = cap
        if cap <= 0:
            rec.update(outcome="refused: cap", action=d.action.value)
            self.decisions.append(rec)
            return
        if b.state == "pending":
            size = min(b.capital, cap)
            e = self.ledger.open_initial(b, ctx, t, d.tick_lower, d.tick_upper, *u, capital=size)
            rec["outcome"] = e.kind
        else:
            wallet = (0, 0) if self._management is not None and self._management.active(t, b.key.slot) else None
            e = self.ledger.deploy(b, ctx, t, d.tick_lower, d.tick_upper, *u, max_usd=cap, wallet_keep=wallet)
            rec["outcome"] = e.kind
        self.decisions.append(rec)

    def _range_decision(self, book: Book, ctx: PoolCtx, t: int, cfg: dict):
        """Default strategy; independent paper experiments may specialize only the decision, not money plumbing."""
        if book.key.arm in self._wide_arms and book.position is not None:
            self._observe_wide_book(book, ctx, t)
            trail = self._wide_trails[book.key]
            wait = cfg["remint"]["oor_wait_s"]
            if trail.mode == "in" or t - trail.oor_since < wait:
                pos = book.position
                return RangeDecision(Action.HOLD, pos.tick_lower, pos.tick_upper, None, None,
                                     "wide: in range" if trail.mode == "in" else "wide: continuous out-of-range wait")
        return decide(t, ctx.meta, ctx.rp.tick, book.position, self.hourly[ctx.key], cfg)

    def _register_wide_pool(self, pool: str) -> None:
        books = [book for key, book in self.ledger.books.items() if key.pool == pool and key.arm in self._wide_arms]
        if books:
            self._wide_by_pool[pool] = books

    def _observe_wide_book(self, book: Book, ctx: PoolCtx, t: int) -> None:
        if book.key.arm not in self._wide_arms:
            return
        if book.position is None:
            self._wide_trails.pop(book.key, None)
            return
        mode = "in" if book.position.tick_lower <= ctx.rp.tick < book.position.tick_upper else "out"
        self._wide_trails.setdefault(book.key, BookTrail()).observe(t, mode, self._arm_cfg[book.key.arm]["remint"]["oor_wait_s"])

    def _observe_wide_pool(self, pool: str, t: int) -> None:
        for book in self._wide_by_pool.get(pool, ()):
            self._observe_wide_book(book, self.ctx[pool], t)

    def _check_wide_due(self, t: int) -> None:
        for pool, books in self._wide_by_pool.items():
            if pool in self.retired:
                continue
            for book in books:
                self._observe_wide_book(book, self.ctx[pool], t)
                trail = self._wide_trails.get(book.key)
                wait = self._arm_cfg[book.key.arm]["remint"]["oor_wait_s"]
                if trail is None or trail.mode != "out" or t - trail.oor_since < wait:
                    continue
                ctx = self.ctx[pool]
                prices = self.u_pair(pool, t)
                inrange = 2.0 * ctx.rp.liquidity * (ctx.sp / Q96) * prices[1]
                self._decide_and_act(book, ctx, t, prices, self.slot_level(book.key.slot, pool, t),
                                     self.range_cfg(book.key.slot, book.key.arm, pool, t), inrange)

    def wide_shadow_metadata(self) -> dict:
        """Read-only provenance; deployment metadata never gates replay or trading calculations."""
        return {arm: {"enabled_at": self._arm_cfg[arm].get("enabled_at"),
                      "calculation_start_ts": self.start_ts, "before_enabled_at": "replay_backfill",
                      "null_enabled_at": "deployment_not_recorded; history is replay_backfill"}
                for arm in self.arms if arm in self._wide_arms}

    # ------------------------------------------------------------------ owner actions
    def reset_halt(self) -> None:
        if self.ks.halted or self.ks.drawdown_alert is not None:
            self.ks._now = self.now
            equities = [self._slot_equity(s.name, self.risk_scale, "primary", self.now) for s in self.slots]
            if any(e is not None for e in equities):
                self.ks._last_equity = sum(e for e in equities if e is not None)
        self.ks.reset_halt("owner")

    def resume_slot(self, pool: str) -> None:
        """Owner releases a physical pool or a management-held logical slot; physical cooldowns still apply."""
        if self.ks.layers_active(self.now) and pool == self.live_slot and self.ks._live_exit is not None:
            equity = self._slot_equity(pool, self.risk_scale, "primary", self.now)
            if equity is not None:
                self.ks._live_equity = equity
        self.ks.resume_slot(pool, "owner")
        if self._management is not None and self._management.active(self.now):
            self._management.resume_slot(pool, self.now)

    def can_be_active(self, pool: str) -> bool:
        """False for pools that need owner consent (contract review) and are not listed in `owner_consented`."""
        p = pool.lower()
        return p not in self.owner_consent_required or p in self.owner_consented

    # ------------------------------------------------------------------ live-mode observation hook
    def set_external_observations(self, pool_key: str, ts: int, **fields) -> None:
        """Inject online-only risk inputs for `pool_key`; the next kill evaluation uses them, values persist until
        overwritten. Slot level: paused, frozen, blacklisted, implementation_changed, sell_tax (token status);
        top10_pct and tvl (a value stamped `ts`, or a list of (ts, value) points; accumulated); exit_cost_bps
        (overrides the local quote estimate); stable (key into stable_prices). Chain level (chain of `pool_key`):
        stable_prices {key: usd}, feed_last_update (ts), rpc_price_disagreement (fraction), gas_ratio (x baseline)."""
        if pool_key not in self.slot_pools:
            raise KeyError(f"{pool_key} is not a slot pool")
        known = (*_EXT_TOKEN, *_EXT_SERIES, *_EXT_SCALAR, *_EXT_PORTFOLIO)
        bad = [k for k in fields if k not in known]
        if bad:
            raise TypeError(f"unknown external observation(s) {bad}; known: {known}")
        d = self._ext.setdefault(pool_key, {"series": {"top10_pct": [], "tvl": []}})
        chain = self.ctx[pool_key].meta.chain
        pf = self._ext_pf.setdefault(chain, {})
        for k, v in fields.items():
            if k in _EXT_SERIES:
                pts = [(int(a), float(b)) for a, b in v] if isinstance(v, (list, tuple)) else [(int(ts), float(v))]
                lst = d["series"][k]
                lst.extend(pts)
                lst.sort()
                while lst and lst[0][0] < ts - 8 * DAY:
                    lst.pop(0)
            elif k in _EXT_PORTFOLIO:
                if k == "stable_prices":
                    pf.setdefault(k, {}).update({str(a): float(b) for a, b in v.items()})
                else:
                    pf[k] = v
            else:
                d[k] = v
                if k == "exit_cost_bps":
                    d["exit_cost_ts"] = int(ts)                      # a quote is a reading at ts, not a live value

    # ------------------------------------------------------------------ queries
    @property
    def positions(self) -> dict[BookKey, object]:
        return {k: b.position for k, b in self.ledger.books.items() if b.position is not None}

    def active_pool(self, slot: str) -> str:
        return self._active[slot]

    def book_mark(self, key: BookKey, t: int | None = None) -> Mark | None:
        """Mark of a book at `t`: the latest stored mark <= t, or (t is None or t >= now) a fresh provisional mark at now."""
        b = self.ledger.books[key]
        if b.state == "pending":
            return None
        if t is None or t >= self.now:
            u0, u1 = self.u_pair(key.pool, self.now)
            return self.ledger.valuation(b, self.ctx[key.pool], self.now, u0, u1)
        return b.mark_at(t)

    def equity_series(self, key: BookKey) -> list[tuple[int, float]]:
        """Stored hourly(ish) equity marks + a provisional mark at the engine's current time."""
        b = self.ledger.books[key]
        out = [(m.ts, m.equity) for m in b.marks]
        cur = self.book_mark(key)
        if cur is not None and (not out or cur.ts > out[-1][0]):
            out.append((cur.ts, cur.equity))
        return out

    def window(self, key: BookKey, a: int, b_: int) -> dict:
        """§6.1 statistics of one book over [a, b_] (a clipped to the book's first mark)."""
        b = self.ledger.books[key]
        if b.state == "pending" or not b.marks:
            return window_stats(None, None)
        m_a = b.mark_at(a) or b.marks[0]
        return window_stats(m_a, self.book_mark(key, b_))

    def slot_segments(self, slot: str, a: int, b_: int) -> list[tuple[int, int, str]]:
        hist = [h for h in self.slot_active_history if h["slot"] == slot]
        segs = []
        for i, h in enumerate(hist):
            e = hist[i + 1]["ts"] if i + 1 < len(hist) else b_
            s2, e2 = max(h["ts"], a), min(e, b_)
            if e2 > s2:
                segs.append((s2, e2, h["pool"]))
        return segs

    def slot_window(self, slot: str, arm: str, scale: str, a: int, b_: int) -> dict | None:
        """Statistics of the slot (ACTIVE pool segments + switch costs) over [a, b_]; None if the slot has no book here."""
        tot = None
        for s, e, pool in self.slot_segments(slot, a, b_):
            key = BookKey(slot, pool, arm, scale)
            if key not in self.ledger.books:
                continue
            st = self.window(key, s, e)
            if st["net_pct"] is None and st["equity_a"] == 0.0:
                continue
            if tot is None:
                tot = {k: st[k] for k in ("equity_a", "net", "fees", "costs", "hodl", "total")}
                tot["pools"] = [pool]
            else:
                for k in ("net", "fees", "costs", "hodl", "total"):
                    tot[k] += st[k]
                if pool not in tot["pools"]:
                    tot["pools"].append(pool)
        if tot is None:
            return None
        for ts, c in self.switch_costs.get((slot, arm, scale), []):
            if a < ts <= b_:
                tot["net"] -= c
                tot["total"] -= c
                tot["costs"] += c
        tot.update(pcts(tot))
        return tot

    def portfolio_window(self, arm: str, scale: str, a: int, b_: int) -> dict | None:
        tot = None
        for s in self.slots:
            st = self.slot_window(s.name, arm, scale, a, b_)
            if st is None:
                continue
            if tot is None:
                tot = {k: st[k] for k in ("equity_a", "net", "fees", "costs", "hodl", "total")}
            else:
                for k in ("equity_a", "net", "fees", "costs", "hodl", "total"):
                    tot[k] += st[k]
        if tot is None:
            return None
        tot.update(pcts(tot))
        return tot

    def replay_health(self) -> dict[str, dict]:
        return {k: {"matched": c.rp.n_matched, "unmatched": c.rp.n_unmatched, "discrepancies": len(c.rp.discrepancies),
                    "untracked_tick_updates": c.rp.ticks.untracked_updates,
                    "coverage_extensions": len(c.rp.coverage_log)} for k, c in self.ctx.items()}

    def coverage_needs(self, margin_ticks: int, down_ticks: int = 9200, up_ticks: int = 9200) -> dict[str, list[int]]:
        """Tracked, unretired pools whose price is within `margin_ticks` of the edge of their covered bitmap words (and
        have no extension queued): pool -> the uncovered words of a fresh +-window around the current tick."""
        from lpbot.chain.snapshot import bitmap_words
        out = {}
        for k, c in self.ctx.items():
            tm = c.rp.ticks
            if k in self.retired or c.rp.coverage_pending or tm.edge_distance(c.rp.tick) >= margin_ticks:
                continue
            words = [w for w in bitmap_words(c.rp.tick, c.meta.tick_spacing, down_ticks, up_ticks)
                     if w not in tm.covered_words]
            if words:
                out[k] = words
        return out

    def extend_coverage(self, pool: str, block: int, bitmap: dict[int, int], ticks: dict) -> bool:
        """Queue an on-chain read of extra words for `pool` (see PoolReplayer.schedule_coverage). The runner journals
        every call (kind=extend_cov) so rebuilds merge the same words at the same block."""
        return self.ctx[pool].rp.schedule_coverage(int(block), bitmap, ticks)

    def swap_series(self, pool: str, a: int, b_: int) -> list[tuple]:
        """Replayed swaps with a < ts <= b_: (ts, float sqrtP, LP fee USD, active L, USD per raw token1)."""
        return [r for r in self.swap_log[pool] if a < r[0] <= b_]

    def range_schedule(self, key: BookKey, a: int, b_: int) -> list[tuple[int, int, int]]:
        """Range schedule of a book over [a, b_]: the range held at `a` (pre-action) first, then every (re)mint with
        a <= ts <= b_, as (ts, tick_lower, tick_upper)."""
        h = self.ledger.books[key].range_history
        if not h:
            return []
        base = max([i for i, r in enumerate(h) if r[0] < a], default=0)
        out = [(a, h[base][1], h[base][2])]
        out += [r for r in h[base + 1:] if r[0] <= b_]
        return out

    def fingerprint(self) -> dict:
        """Deterministic state summary (for determinism / causality tests)."""
        books = {}
        for k, b in self.ledger.books.items():
            books[tuple(k)] = dict(
                state=b.state, pos=None if b.position is None else (b.position.tick_lower, b.position.tick_upper, b.position.liquidity),
                loose=(b.loose0, b.loose1), fees=(b.fees_raw0, b.fees_raw1, b.fees_usd),
                costs=(b.swap_cost, b.gas, b.kill_cost), deposit=(b.deposit0, b.deposit1),
                marks=[tuple(asdict(m).values()) for m in b.marks], hist=list(b.range_history),
                counts=(b.n_open, b.n_remint, b.n_exit, b.n_rejected))
            if b.cash is not None:
                books[tuple(k)]["cash"] = asdict(b.cash)
        result = {"books": books, "ledger": [(e.ts, tuple(e.key), e.kind, e.data) for e in self.ledger.entries],
                "decisions": self.decisions, "kill": [repr(e) for e in self.kill_log],
                "active": list(self.slot_active_history), "n_events": self.n_events,
                "pools": {k: (c.rp.sqrt_price_x96, c.rp.liquidity, c.rp.fee_growth_global0_x128,
                              c.rp.fee_growth_global1_x128) for k, c in self.ctx.items()}}
        if self._management is not None and self._management.active(self.now):
            result["management"] = self._management.fingerprint()
        if self._wide_arms:
            result["wide_trails"] = {tuple(key): (trail.mode, trail.changed, trail.oor_since)
                                     for key, trail in self._wide_trails.items()}
        if hasattr(self, "_owner_request_ids"):
            result["owner"] = {"request_ids": sorted(self._owner_request_ids), "halted": self.ks.halted,
                               "held": sorted(key for key, state in self.ks._slots.items() if state.held),
                               "cooldowns": {key: state.cooldown_until for key, state in sorted(self.ks._slots.items())},
                               "drawdown_peak": self.ks._peak}
            if self.ks._peak_reset_at is not None:
                result["owner"]["drawdown_peak_reset_at"] = self.ks._peak_reset_at
        if self.ks.layers_active(self.now):
            result["risk_layers"] = {"live_slot": self.live_slot, "live_peak": self.ks._live_peak,
                                     "live_equity": self.ks._live_equity, "live_exit": repr(self.ks._live_exit),
                                     "portfolio_peak": self.ks._peak, "portfolio_alert": self.ks.drawdown_alert,
                                     "held": sorted(k for k, s in self.ks._slots.items() if s.held)}
        return result

    def persist(self, store) -> None:
        """Append decisions / ledger entries / kill log to the WP3 store tables (idempotence is the caller's job)."""
        with store.lock:
            for d in self.decisions:
                k = d["key"]
                store.db.execute("INSERT INTO decisions(ts, slot, pool, arm, json) VALUES(?,?,?,?,?)",
                                 (d["ts"], k[0], k[1], k[2], json.dumps(d, default=str)))
            for e in self.ledger.entries:
                store.db.execute("INSERT INTO ledger(ts, slot, pool, arm, scale, kind, json) VALUES(?,?,?,?,?,?,?)",
                                 (e.ts, e.key.slot, e.key.pool, e.key.arm, e.key.scale, e.kind,
                                  json.dumps(e.data, default=str)))
            for ev in self.kill_log:
                store.db.execute("INSERT INTO kill_log(ts, slot, trigger, level, json) VALUES(?,?,?,?,?)",
                                 (ev.ts, ev.slot, ev.trigger, ev.level.value, json.dumps(asdict(ev), default=str)))
