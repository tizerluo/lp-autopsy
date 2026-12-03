"""Per-pool observation engine. Its risk state and ledger never belong to PaperRunner.engine."""
import math

from lpbot.paper.engine import DAY, HOUR, PaperEngine
from lpbot.observe.config import narrow_widths, utc_ts
from lpbot.risk import KillSwitch, allowed_usd
from lpbot.strategy import is_check_time
from lpbot.strategy.ranges import half_width_of
from lpbot.types import Action, KillLevel, RangeDecision
from lpbot.v3math import MAX_TICK, MIN_TICK, Q96, get_amounts_for_liquidity, get_sqrt_ratio_at_tick


class ObservationKillSwitch(KillSwitch):
    def _eval_portfolio(self, now, portfolio, current):
        # Observation experiments have no portfolio loss/drawdown policy. Per-pool and feed rules remain intact.
        return


class ObservationEngine(PaperEngine):
    def __init__(self, cfg_dir, source, *, pool, start_ts, scales, half_width=.0005, half_widths=None, sigma=None,
                 max_liq_share=None, liq_share_cap_since=None):
        self.observation_pool = pool
        self.narrow_half_widths = narrow_widths({"ultra":half_width} if half_widths is None else half_widths)
        self._narrow_log_tick = math.log(1.0001) if half_widths is None else math.log1p(.0001)
        self._primary_check = None
        self.max_liq_share = None if max_liq_share is None else float(max_liq_share)
        self.liq_share_cap_since = liq_share_cap_since if isinstance(liq_share_cap_since, int) else utc_ts(liq_share_cap_since)
        super().__init__(cfg_dir, source, scales=scales, arms=["primary", *self.narrow_half_widths], check_every=HOUR,
                         apply_static_caps=False, start_ts=start_ts,
                         sigma_fallback={} if sigma is None else {pool: sigma})
        self.ks = ObservationKillSwitch(self.risk_cfg, satellite_slots=())
        self.kill_log = self.ks.log
        self.risk_scale = max(self.scales, key=self.scales.get)

    def _liq_share_cap_usd(self, ctx, u, t, tick_lower, tick_upper):
        """Max USD deployable on [tick_lower, tick_upper) keeping L_book <= max_liq_share * L_pool."""
        if self.max_liq_share is None or self.liq_share_cap_since is None or t < self.liq_share_cap_since:
            return None
        if ctx.rp.liquidity <= 0 or tick_lower >= tick_upper:
            return None
        sa, sb = get_sqrt_ratio_at_tick(tick_lower), get_sqrt_ratio_at_tick(tick_upper)
        a0, a1 = get_amounts_for_liquidity(ctx.sp, sa, sb, ctx.rp.liquidity)
        pool_range_usd = a0 * u[0] + a1 * u[1]
        return None if pool_range_usd <= 0 else self.max_liq_share * pool_range_usd

    def _dyn_cap(self, b, ctx, u, inrange_usd, *, t, tick_lower, tick_upper):
        usd = super()._dyn_cap(b, ctx, u, inrange_usd, t=t, tick_lower=tick_lower, tick_upper=tick_upper)
        lcap = self._liq_share_cap_usd(ctx, u, t, tick_lower, tick_upper)
        return usd if lcap is None else min(usd, lcap)

    def _wallet_open_plan(self, b, ctx, u, inrange_usd, *, t, tick_lower, tick_upper):
        lcap = self._liq_share_cap_usd(ctx, u, t, tick_lower, tick_upper)
        if lcap is None:
            return super()._wallet_open_plan(b, ctx, u, inrange_usd, t=t, tick_lower=tick_lower, tick_upper=tick_upper)
        caps = {"caps": {k: v for k, v in self.risk_cfg["caps"].items() if k not in ("slot_share", "chain_share")}}
        size, _ = allowed_usd(b.key.slot, b.capital, caps, None, ctx.meta.chain, inrange_usd, None)
        size = min(size, lcap)
        if size <= 0:
            return None
        plan = self.ledger.plan_open_wallet(ctx, t, tick_lower, tick_upper, *u, capital=min(b.capital, size))
        since = self.risk_cfg["caps"].get("mint_exit_cost_new_position_since")
        if since is not None and t >= utc_ts(since):
            exit_bps = self.ledger.wallet_open_exit_cost_bps(ctx, plan)
            allowed, _ = allowed_usd(b.key.slot, b.capital, caps, None, ctx.meta.chain, inrange_usd, exit_bps)
            if allowed <= 0:
                return None
        return plan

    def _on_check(self, t):
        self._timers["check"] = (t // HOUR + 1) * HOUR
        primary = is_check_time(t, self._primary_check, self.check_utc)
        if primary:
            self._primary_check = t
        slot, pool = "observe", self.observation_pool
        ctx = self.ctx[pool]
        u = self.u_pair(pool, t)
        level = self.slot_level(slot, pool, t)
        inrange = 2.0 * ctx.rp.liquidity * (ctx.sp / Q96) * u[1]
        for arm in self.arms:
            if arm == "primary" and not primary:
                continue
            cfg = self.range_cfg(slot, arm, pool, t)
            for scale in self.scales:
                book = self._book(slot, pool, arm, scale)
                self._decide_and_act(book, ctx, t, u, level, cfg, inrange)

    def _range_decision(self, book, ctx, t, cfg):
        arm = book.key.arm
        if arm not in self.narrow_half_widths:
            return super()._range_decision(book, ctx, t, cfg)
        pos = book.position
        if pos is not None and pos.tick_lower <= ctx.rp.tick < pos.tick_upper:
            return RangeDecision(Action.HOLD, pos.tick_lower, pos.tick_upper, None,
                                 half_width_of(pos.tick_lower, pos.tick_upper), f"observe {arm}: in range")
        spacing = ctx.meta.tick_spacing
        log_price = 2 * math.log(ctx.sp / Q96)
        width = self.narrow_half_widths[arm]
        lower = math.floor((log_price + math.log1p(-width)) / self._narrow_log_tick / spacing) * spacing
        upper = math.ceil((log_price + math.log1p(width)) / self._narrow_log_tick / spacing) * spacing
        if not MIN_TICK <= lower < upper <= MAX_TICK:
            raise ValueError("observation narrow range outside valid ticks")
        return RangeDecision(Action.OPEN if pos is None else Action.REMINT, lower, upper, None,
                             half_width_of(lower, upper), f"observe {arm}: open" if pos is None else f"observe {arm}: out of range")

    def _legacy_decide_and_act(self, book, ctx, t, u, level, cfg, inrange_usd, *, capture=None):
        if book.state != "pending":
            return super()._legacy_decide_and_act(book, ctx, t, u, level, cfg, inrange_usd, capture=capture)
        # Observation entry starts as quote cash, using the existing wallet plan/gates/cost model.
        record = {"ts": t, "key": tuple(book.key), "kill_level": level.value}
        if self.ks.halted or level != KillLevel.NONE:
            record.update(action="blocked", reason=f"kill level {level.value}")
        else:
            decision = self._range_decision(book, ctx, t, cfg)
            record.update(action=decision.action.value, reason=decision.reason, sigma=decision.sigma_daily,
                          half_width=decision.half_width, tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
            if decision.action != Action.HOLD:
                plan = self._wallet_open_plan(book, ctx, u, inrange_usd, t=t,
                                              tick_lower=decision.tick_lower, tick_upper=decision.tick_upper)
                if plan is None:
                    record["outcome"] = "refused: cap"
                else:
                    entry = self.ledger.open_wallet(book, ctx, t, decision.tick_lower, decision.tick_upper, *u,
                                                    capital=plan.request.capital, plan=plan)
                    record["outcome"] = entry.kind
        self.decisions.append(record)
