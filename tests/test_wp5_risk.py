"""WP5 tests: kill switch (synthetic + M2 §1.4 calibration), caps, gates (fake chain offline, live read-only online)."""
from __future__ import annotations

import copy
import json
from collections import Counter
from datetime import datetime, timezone

import pytest
from eth_abi import decode, encode

from lpbot import config
from lpbot.chain import abi, storage_slots
from lpbot.risk import (GateError, KillSwitch, Observations, PortfolioObs, SlotObs, TokenStatus, allowed_usd,
                        exit_quote_cost_bps, next_monday_utc, sell_tax_estimate, token_status)
from lpbot.risk import gates
from lpbot.types import KillLevel, PoolMeta, TokenMeta

RISK = config.load("risk")
TARGETS = config.load("targets")
CHAINS = config.load("chains")
DAY = 86400
# Wednesday 2026-10-14 12:00 UTC
NOW = int(datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc).timestamp())
K = RISK["kill"]


def cfg_with(**kill_over) -> dict:
    c = copy.deepcopy(RISK)
    for key, v in kill_over.items():
        c["kill"][key] = v
    return c


def obs(slot="main", klass="stock", chain="bsc", portfolio=None, **kw) -> Observations:
    return Observations({slot: SlotObs(slot, klass, chain, **kw)}, portfolio or PortfolioObs())


def triggers(events, level=None):
    return [e.trigger for e in events if level is None or e.level == level]


# ============================================================================= price drops
@pytest.mark.parametrize("klass", ["stock", "meme"])
def test_drop_24h_threshold(klass):
    thr = K[klass]["drop_24h"]
    ks = KillSwitch(RISK)
    below = [(NOW - DAY, 100.0), (NOW, 100.0 * (1 - thr) + 0.01)]
    assert "drop_24h" not in triggers(ks.evaluate(NOW, obs(klass=klass, prices=below)))
    assert ks.level("main") == KillLevel.NONE
    ks = KillSwitch(RISK)
    at = [(NOW - DAY, 100.0), (NOW, 100.0 * (1 - thr))]
    ev = ks.evaluate(NOW, obs(klass=klass, prices=at))
    assert triggers(ev, KillLevel.EXIT_SLOT) == ["drop_24h"]
    assert ev[0].threshold == thr and ev[0].slot == "main"
    assert ks.level("main") == KillLevel.EXIT_SLOT


@pytest.mark.parametrize("klass", ["stock", "meme"])
def test_drop_from_7d_high_threshold(klass):
    thr = K[klass]["drop_from_7d_high"]

    def series(cur):   # slow bleed: 24h drop stays tiny, 7d drop = 1 - cur/100
        return [(NOW - 6 * DAY, 100.0), (NOW - DAY, cur * 1.01), (NOW, cur)]
    ks = KillSwitch(RISK)
    assert triggers(ks.evaluate(NOW, obs(klass=klass, prices=series(100 * (1 - thr) + 0.05)))) == []
    ks = KillSwitch(RISK)
    ev = ks.evaluate(NOW, obs(klass=klass, prices=series(100 * (1 - thr))))
    assert triggers(ev, KillLevel.EXIT_SLOT) == ["drop_from_7d_high"]


def test_high_older_than_7d_ignored():
    ks = KillSwitch(RISK)
    pts = [(NOW - 9 * DAY, 200.0), (NOW - 6 * DAY, 100.0), (NOW, 99.0)]
    assert ks.evaluate(NOW, obs(prices=pts)) == []


def test_thresholds_come_from_config_not_code():
    pts = [(NOW - DAY, 100.0), (NOW, 97.0)]                 # -3% day
    assert KillSwitch(RISK).evaluate(NOW, obs(prices=pts)) == []
    c = copy.deepcopy(RISK)
    c["kill"]["stock"]["drop_24h"] = 0.02
    assert triggers(KillSwitch(c).evaluate(NOW, obs(prices=pts))) == ["drop_24h"]
    # meme column driven by its own key (OQ-3 may lower it to 15%)
    c2 = copy.deepcopy(RISK)
    c2["kill"]["meme"]["drop_24h"] = 0.15
    pts2 = [(NOW - DAY, 100.0), (NOW, 84.0)]
    assert KillSwitch(RISK).evaluate(NOW, obs(klass="meme", prices=pts2)) == []
    assert triggers(KillSwitch(c2).evaluate(NOW, obs(klass="meme", prices=pts2))) == ["drop_24h"]
    # other families
    for key, mutate, o in [
        ("sell_tax_max", 0.10, dict(klass="meme", token=TokenStatus(sell_tax=0.05))),
        ("tvl_drop_24h", 0.10, dict(tvl=[(NOW - DAY, 100.0), (NOW, 85.0)])),
        ("liquidity_drop", {"share": 0.9, "baseline_window_s": 21600, "hold_s": 900},
         dict(active_liq=[(NOW - 3 * 3600, 100.0), (NOW - 1800, 40.0)])),
        ("exit_quote_bps_no_remint", 300, dict(exit_cost_bps=200.0)),
    ]:
        before = triggers(KillSwitch(RISK).evaluate(NOW, obs(**o)))
        after = triggers(KillSwitch(cfg_with(**{key: mutate})).evaluate(NOW, obs(**o)))
        assert before != after, key
    # cooldown length is config too
    c3 = copy.deepcopy(RISK)
    c3["cooldown_after_exit_s"] = 1000
    ks = KillSwitch(c3)
    ks.evaluate(NOW, obs(prices=[(NOW - DAY, 100.0), (NOW, 80.0)]))
    assert ks.cooldown_until("main") == NOW + 1000


# ============================================================================= dedupe / clear / cooldown
def test_dedupe_clear_and_refire_and_cooldown():
    ks = KillSwitch(RISK)
    crash = [(NOW - DAY, 100.0), (NOW, 80.0)]
    assert set(triggers(ks.evaluate(NOW, obs(prices=crash)))) == {"drop_24h", "drop_from_7d_high"}
    assert ks.evaluate(NOW + 10, obs(prices=crash)) == []          # still active: no re-emit
    assert ks.evaluate(NOW + 20, obs(prices=crash)) == []
    # recovers: clear event (level NONE) but the exit cooldown keeps the slot closed
    calm = [(NOW + 30 - DAY, 80.0), (NOW + 30, 80.0)]
    ev = ks.evaluate(NOW + 30, obs(prices=calm))
    assert {(e.trigger, e.level) for e in ev} == {("drop_24h", KillLevel.NONE), ("drop_from_7d_high", KillLevel.NONE)}
    assert all(e.detail.startswith("CLEARED") for e in ev)
    cd = 259200
    assert ks.cooldown_until("main") == NOW + cd
    assert ks.level("main") == KillLevel.EXIT_SLOT
    assert not ks.can_open("main", NOW + 60) and not ks.can_remint("main", NOW + 60)
    assert not ks.can_open("main", NOW + cd - 1)
    assert ks.can_open("main", NOW + cd) and ks.can_remint("main", NOW + cd)
    # re-fires later -> emitted again
    t2 = NOW + cd + DAY
    crash2 = [(t2 - DAY, 100.0), (t2, 70.0)]
    assert "drop_24h" in triggers(ks.evaluate(t2, obs(prices=crash2)), KillLevel.EXIT_SLOT)
    assert ks.cooldown_until("main") == t2 + cd
    assert len(ks.log) >= 4
    assert "drop_24h" in [e.trigger for e in ks.last_events("main")[-2:]]


# ============================================================================= exit quote cost
def test_exit_cost_no_remint_then_exit_after_hour():
    ks = KillSwitch(RISK)
    thr, hold = K["exit_quote_bps_no_remint"], K["exit_quote_bps_exit_after_s"]
    assert ks.evaluate(NOW, obs(exit_cost_bps=float(thr))) == []           # == threshold: no trigger
    ev = ks.evaluate(NOW + 5, obs(exit_cost_bps=thr + 1.0))
    assert [(e.trigger, e.level) for e in ev] == [("exit_quote_bps_no_remint", KillLevel.NO_REMINT)]
    assert ks.level("main") == KillLevel.NO_REMINT and not ks.can_remint("main") and not ks.can_open("main")
    assert ks.evaluate(NOW + 5 + hold - 1, obs(exit_cost_bps=thr + 1.0)) == []
    ev = ks.evaluate(NOW + 5 + hold, obs(exit_cost_bps=thr + 1.0))
    assert [(e.trigger, e.level) for e in ev] == [("exit_quote_bps_exit_after_s", KillLevel.EXIT_SLOT)]
    assert ks.level("main") == KillLevel.EXIT_SLOT


def test_exit_cost_excursion_resets_timer_and_obs_since_is_honoured():
    ks = KillSwitch(RISK)
    hold = K["exit_quote_bps_exit_after_s"]
    ks.evaluate(NOW, obs(exit_cost_bps=200.0))
    ks.evaluate(NOW + 1800, obs(exit_cost_bps=100.0))                      # back under -> cleared, timer reset
    assert ks.level("main") == KillLevel.NONE
    assert "exit_quote_bps_exit_after_s" not in triggers(ks.evaluate(NOW + 1800 + hold - 1, obs(exit_cost_bps=200.0)))
    ks2 = KillSwitch(RISK)
    ev = ks2.evaluate(NOW, obs(exit_cost_bps=200.0, exit_cost_over_since=NOW - hold))
    assert set(triggers(ev)) == {"exit_quote_bps_no_remint", "exit_quote_bps_exit_after_s"}
    assert ks2.level("main") == KillLevel.EXIT_SLOT


# ============================================================================= token status
@pytest.mark.parametrize("flag", ["paused", "frozen", "blacklisted", "implementation_changed"])
@pytest.mark.parametrize("klass", ["stock", "meme"])
def test_token_flags_exit_and_hold_until_owner(flag, klass):
    ks = KillSwitch(RISK)
    ev = ks.evaluate(NOW, obs(klass=klass, token=TokenStatus(**{flag: True})))
    assert [e.level for e in ev] == [KillLevel.EXIT_SLOT] and ev[0].trigger == f"token_{flag}"
    ks.evaluate(NOW + 10, obs(klass=klass))                                 # flag clears
    assert ks.level("main", NOW + 10 + 10 * DAY) == KillLevel.EXIT_SLOT    # still held after cooldown
    with pytest.raises(PermissionError):
        ks.resume_slot("main", by="bot")
    ks.resume_slot("main", by="owner")
    assert ks.level("main", NOW + 10 * DAY) == KillLevel.NONE


def test_sell_tax_and_top10_meme_only():
    thr = K["sell_tax_max"]
    ks = KillSwitch(RISK)
    assert ks.evaluate(NOW, obs(klass="meme", token=TokenStatus(sell_tax=thr))) == []
    assert triggers(ks.evaluate(NOW, obs(klass="meme", token=TokenStatus(sell_tax=thr + 0.001)))) == ["sell_tax_max"]
    assert KillSwitch(RISK).evaluate(NOW, obs(klass="stock", token=TokenStatus(sell_tax=0.5))) == []

    j = K["top10_holder_jump_pp_1h"]
    base = 40.0
    ks = KillSwitch(RISK)
    assert ks.evaluate(NOW, obs(klass="meme", top10_pct=[(NOW - 3000, base), (NOW, base + j)])) == []
    assert triggers(ks.evaluate(NOW, obs(klass="meme", top10_pct=[(NOW - 3000, base), (NOW, base + j + 0.5)]))) == \
        ["top10_holder_jump_pp_1h"]
    # outside the 1h window -> ignored; stock ignores the rule
    assert KillSwitch(RISK).evaluate(NOW, obs(klass="meme", top10_pct=[(NOW - 4000, base), (NOW, base + 30)])) == []
    assert KillSwitch(RISK).evaluate(NOW, obs(klass="stock", top10_pct=[(NOW - 1000, base), (NOW, base + 30)])) == []


# ============================================================================= pool anomalies
@pytest.mark.parametrize("klass", ["stock", "meme"])
def test_tvl_drop(klass):
    thr = K["tvl_drop_24h"]
    assert KillSwitch(RISK).evaluate(NOW, obs(klass=klass, tvl=[(NOW - DAY, 1e6), (NOW, 1e6 * (1 - thr) + 1)])) == []
    ev = KillSwitch(RISK).evaluate(NOW, obs(klass=klass, tvl=[(NOW - DAY, 1e6), (NOW, 1e6 * (1 - thr))]))
    assert [(e.trigger, e.level) for e in ev] == [("tvl_drop_24h", KillLevel.EXIT_SLOT)]


LD = K["liquidity_drop"]


def liq_series(*steps):
    """Step samples [(ts, L)] from (seconds-before-NOW, L) pairs."""
    return [(NOW - dt, float(v)) for dt, v in steps]


def test_liquidity_drop_config_shape():
    assert set(LD) == {"share", "baseline_window_s", "hold_s", "band_pct", "sample_s"} and "single_burn_share_of_inrange_L" not in K


def test_liquidity_churn_never_fires():
    """Market-maker churn: 1-minute range orders and same-tx JIT (net zero at one timestamp) leave no sustained drop."""
    ks = KillSwitch(RISK)
    base, series = 100.0, [(NOW - 7 * 3600, 100.0)]
    t = NOW - 6 * 3600
    while t < NOW:
        series += [(t, 40.0), (t + 50, base)]                  # 60 % pulled for 50 s, put back (range order)
        series += [(t + 300, 100.0 + 9000.0), (t + 300, base)]   # same-tx JIT: mint 90x then burn at the same ts
        t += 600
    for now in range(NOW - 3600, NOW + 1, 60):
        assert ks.evaluate(now, obs(active_liq=[p for p in series if p[0] <= now])) == []
    assert ks.level("main") == KillLevel.NONE


def test_liquidity_drop_fires_only_after_hold_and_not_before():
    ks = KillSwitch(RISK)
    t0 = NOW - 600
    s = lambda now: [(NOW - 8 * 3600, 100.0), (t0, 30.0)]       # 70 % pulled at t0 and it stays
    for now in (t0, t0 + 60, t0 + LD["hold_s"] - 1):
        assert ks.evaluate(now, obs(active_liq=s(now))) == [], now
    ev = ks.evaluate(t0 + LD["hold_s"], obs(active_liq=s(0)))
    assert [(e.trigger, e.level) for e in ev] == [("liquidity_drop", KillLevel.EXIT_SLOT)]
    assert ev[0].value == pytest.approx(0.7) and ev[0].threshold == LD["share"]
    assert ks.evaluate(t0 + LD["hold_s"] + 60, obs(active_liq=s(0))) == []          # active: no re-emit
    assert ks.level("main") == KillLevel.EXIT_SLOT


def test_liquidity_recovery_within_hold_does_not_fire():
    ks = KillSwitch(RISK)
    t0 = NOW - 2000
    ser = [(NOW - 8 * 3600, 100.0), (t0, 30.0), (t0 + LD["hold_s"] - 10, 95.0)]       # back just before hold_s
    for now in range(t0, NOW + 1, 30):
        assert ks.evaluate(now, obs(active_liq=[p for p in ser if p[0] <= now])) == [], now


def test_liquidity_drop_needs_history_and_partial_drop_is_ignored():
    assert KillSwitch(RISK).evaluate(NOW, obs(active_liq=[(NOW - 100, 30.0)])) == []        # no baseline before hold
    assert KillSwitch(RISK).evaluate(NOW, obs(active_liq=liq_series((8 * 3600, 100), (2000, 51)))) == []   # only -49 %
    ev = KillSwitch(RISK).evaluate(NOW, obs(active_liq=liq_series((8 * 3600, 100), (2000, 50))))          # exactly -50 %
    assert triggers(ev, KillLevel.EXIT_SLOT) == ["liquidity_drop"]
    # baseline is the time-weighted MEDIAN: a short spike in the window does not raise it
    ev = KillSwitch(RISK).evaluate(NOW, obs(active_liq=liq_series((8 * 3600, 100), (5 * 3600, 1000), (5 * 3600 - 60, 100),
                                                                   (2000, 51))))
    assert ev == []
    # a drop that already lasted longer than the baseline window has become the new normal -> clears
    ks = KillSwitch(RISK)
    ks.evaluate(NOW, obs(active_liq=liq_series((8 * 3600, 100), (2000, 30))))
    later = NOW + 8 * 3600
    ev = ks.evaluate(later, obs(active_liq=liq_series((16 * 3600, 100), (10 * 3600, 30))))
    assert [(e.trigger, e.level) for e in ev] == [("liquidity_drop", KillLevel.NONE)]


def test_anchor_deviation_stock_only_no_exit():
    thr, dur = K["anchor_deviation"], K["anchor_deviation_s"]

    def series(dev, start):
        return [(t, dev) for t in range(start, NOW + 1, 60)]
    ks = KillSwitch(RISK)
    assert ks.evaluate(NOW, obs(anchor_dev=series(thr, NOW - 2 * dur))) == []                # == thr: no
    assert ks.evaluate(NOW, obs(anchor_dev=series(thr + 0.005, NOW - dur + 60))) == []        # < duration
    ev = ks.evaluate(NOW, obs(anchor_dev=series(thr + 0.005, NOW - dur)))
    assert [(e.trigger, e.level) for e in ev] == [("anchor_deviation", KillLevel.NO_REMINT)]
    assert ks.level("main") == KillLevel.NO_REMINT and not ks.can_remint("main")
    # a dip back inside the band restarts the clock
    pts = series(thr + 0.005, NOW - 2 * dur)
    pts = [(t, 0.0) if t == NOW - 300 else (t, d) for t, d in pts]
    assert KillSwitch(RISK).evaluate(NOW, obs(anchor_dev=pts)) == []
    # negative deviations count; meme slots are exempt
    assert triggers(KillSwitch(RISK).evaluate(NOW, obs(anchor_dev=series(-0.05, NOW - dur)))) == ["anchor_deviation"]
    assert KillSwitch(RISK).evaluate(NOW, obs(klass="meme", anchor_dev=series(0.05, NOW - dur))) == []


# ============================================================================= stables
def test_stable_depeg_alert_then_exit():
    a, x = K["stable_depeg_alert"], K["stable_depeg_exit"]
    pf = lambda p: PortfolioObs(stable_prices={"usdt": p})  # noqa: E731
    ks = KillSwitch(RISK)
    assert ks.evaluate(NOW, obs(stable="usdt", portfolio=pf(1 - a))) == []
    ev = ks.evaluate(NOW + 1, obs(stable="usdt", portfolio=pf(1 - a - 0.002)))
    assert [(e.trigger, e.level, e.slot) for e in ev] == [("stable_depeg_alert", KillLevel.NONE, None)]
    assert ev[0].detail.startswith("ALERT") and ks.level("main") == KillLevel.NONE
    ev = ks.evaluate(NOW + 2, obs(stable="usdt", portfolio=pf(1 + x + 0.001)))
    assert [(e.trigger, e.level) for e in ev] == [("stable_depeg_exit", KillLevel.EXIT_SLOT)]
    assert ks.level("main") == KillLevel.EXIT_SLOT
    # a depegged stable the slot does not use does not exit it
    ks = KillSwitch(RISK)
    ev = ks.evaluate(NOW, obs(stable="usdg", portfolio=PortfolioObs(stable_prices={"usdt": 0.9, "usdg": 1.0})))
    assert triggers(ev) == ["stable_depeg_alert"]


# ============================================================================= portfolio
def test_drawdown_halt_sticky_and_owner_reset():
    dd = K["portfolio_drawdown_halt"]
    ks = KillSwitch(RISK)
    eq = [(NOW - 3 * DAY, 100.0), (NOW - 2 * DAY, 110.0), (NOW - DAY, 105.0), (NOW, 110.0 * (1 - dd) + 0.01)]
    assert ks.evaluate(NOW, obs(portfolio=PortfolioObs(equity=eq))) == []
    eq[-1] = (NOW, 110.0 * (1 - dd))
    ev = ks.evaluate(NOW + 1, obs(portfolio=PortfolioObs(equity=eq)))
    assert [(e.trigger, e.level, e.slot) for e in ev] == [("portfolio_drawdown_halt", KillLevel.HALT_ALL, None)]
    assert ks.halted and ks.level("main") == KillLevel.HALT_ALL and ks.level("anything") == KillLevel.HALT_ALL
    # recovery does not release it
    eq2 = eq + [(NOW + DAY, 120.0)]
    assert ks.evaluate(NOW + DAY, obs(portfolio=PortfolioObs(equity=eq2))) == []
    assert ks.level("main", NOW + 30 * DAY) == KillLevel.HALT_ALL and not ks.can_open("main", NOW + 30 * DAY)
    with pytest.raises(PermissionError):
        ks.reset_halt(by="bot")
    assert ks.halted
    ks.reset_halt(by="owner")
    ev = ks.evaluate(NOW + 2 * DAY, obs(portfolio=PortfolioObs(equity=eq2 + [(NOW + 2 * DAY, 119.0)])))
    assert [(e.trigger, e.level) for e in ev] == [("portfolio_drawdown_halt", KillLevel.NONE)]
    assert ks.level("main", NOW + 10 * DAY) == KillLevel.NONE and not ks.halted


def test_weekly_loss_stops_satellite_until_next_monday():
    wk = K["portfolio_week_loss_satellite_stop"]
    mon = next_monday_utc(NOW) - 7 * DAY                                   # Monday 2026-10-12 00:00
    assert datetime.fromtimestamp(mon, timezone.utc).weekday() == 0
    both = Observations({"main": SlotObs("main", "stock", "bsc"), "satellite": SlotObs("satellite", "meme", "robinhood")},
                        PortfolioObs(equity=[(mon - 3600, 100.0), (NOW, 100.0 * (1 - wk) + 0.05)]))
    ks = KillSwitch(RISK)
    assert ks.evaluate(NOW, both) == []
    both.portfolio.equity[-1] = (NOW, 100.0 * (1 - wk))
    ev = ks.evaluate(NOW + 1, both)
    assert [(e.trigger, e.level) for e in ev] == [("portfolio_week_loss_satellite_stop", KillLevel.NO_REMINT)]
    assert ks.level("satellite") == KillLevel.NO_REMINT and not ks.can_open("satellite")
    assert ks.level("main") == KillLevel.NONE and ks.can_open("main")      # core slots untouched
    nxt = next_monday_utc(NOW)
    assert nxt == mon + 7 * DAY
    assert ks.evaluate(nxt - 1, both) == []
    assert ks.level("satellite", nxt - 1) == KillLevel.NO_REMINT
    # next Monday: equity recovered vs. the new week's reference -> stop clears
    both.portfolio.equity += [(nxt - 10, 91.0), (nxt + 60, 91.0)]
    ev = ks.evaluate(nxt + 60, both)
    assert [(e.trigger, e.level) for e in ev] == [("portfolio_week_loss_satellite_stop", KillLevel.NONE)]
    assert ks.can_open("satellite", nxt + 60)
    assert next_monday_utc(mon) == mon + 7 * DAY                           # exactly Monday -> the following one


def test_weekly_loss_stop_covers_meme_class_slot_with_any_name():
    wk = K["portfolio_week_loss_satellite_stop"]
    o = Observations({"gamma": SlotObs("gamma", "meme", "robinhood")},
                     PortfolioObs(equity=[(NOW - 2 * DAY, 100.0), (NOW, 100 * (1 - wk))]))
    ks = KillSwitch(RISK)
    ks.evaluate(NOW, o)
    assert ks.level("gamma") == KillLevel.NO_REMINT


# ============================================================================= ops
def test_ops_freeze_scoped_by_chain():
    two = lambda pf: Observations({"main": SlotObs("main", "stock", "bsc"),     # noqa: E731
                                   "stock": SlotObs("stock", "stock", "robinhood")}, pf)
    stale = K["feed_stale_s"]
    ks = KillSwitch(RISK)
    assert ks.evaluate(NOW, two(PortfolioObs(feed_last_update={"bsc": NOW - stale, "robinhood": NOW}))) == []
    ev = ks.evaluate(NOW + 1, two(PortfolioObs(feed_last_update={"bsc": NOW - stale, "robinhood": NOW + 1})))
    assert [(e.trigger, e.level) for e in ev] == [("feed_stale_s", KillLevel.FREEZE)]
    assert ks.level("main") == KillLevel.FREEZE and ks.level("stock") == KillLevel.NONE
    assert not ks.can_remint("main") and ks.can_remint("stock")
    ev = ks.evaluate(NOW + 2, two(PortfolioObs(feed_last_update={"bsc": NOW + 2})))
    assert [(e.trigger, e.level) for e in ev] == [("feed_stale_s", KillLevel.NONE)]

    r = K["rpc_price_disagreement"]
    ks = KillSwitch(RISK)
    assert ks.evaluate(NOW, two(PortfolioObs(rpc_price_disagreement={"bsc": r}))) == []
    assert triggers(ks.evaluate(NOW, two(PortfolioObs(rpc_price_disagreement={"bsc": r + 0.001})))) == ["rpc_price_disagreement"]
    assert ks.level("main") == KillLevel.FREEZE

    g = K["gas_spike_x"]
    ks = KillSwitch(RISK)
    gp = lambda x: PortfolioObs(gas_price={"bsc": x * 3.0}, gas_baseline={"bsc": 3.0})  # noqa: E731
    assert ks.evaluate(NOW, two(gp(g))) == []
    assert triggers(ks.evaluate(NOW, two(gp(g + 0.5)))) == ["gas_spike_x"]
    assert ks.level("main") == KillLevel.FREEZE


def test_higher_level_wins():
    ks = KillSwitch(RISK)
    o = obs(prices=[(NOW - DAY, 100.0), (NOW, 80.0)], exit_cost_bps=400.0,
            portfolio=PortfolioObs(gas_price={"bsc": 100.0}, gas_baseline={"bsc": 1.0}))
    ks.evaluate(NOW, o)
    assert ks.level("main") == KillLevel.EXIT_SLOT
    ks2 = KillSwitch(RISK)
    ks2.evaluate(NOW, obs(exit_cost_bps=400.0, portfolio=PortfolioObs(gas_price={"bsc": 100.0}, gas_baseline={"bsc": 1.0})))
    assert ks2.level("main") == KillLevel.NO_REMINT


# ============================================================================= caps
def test_caps():
    P = 150.0
    usd, why = allowed_usd("main", P, RISK, TARGETS, "bsc", 1e9, 50.0)
    assert usd == pytest.approx(0.60 * P) and any(w.startswith("slot_share[main]") for w in why)
    usd, _ = allowed_usd("satellite", P, RISK, TARGETS, "robinhood", 1e9, 50.0)
    assert usd == pytest.approx(0.333 * P)
    # chain share: robinhood total <= 50% and what the chain already holds counts
    usd, why = allowed_usd("stock", P, RISK, TARGETS, "robinhood", 1e9, 10.0, chain_used_usd=60.0)
    assert usd == pytest.approx(0.5 * P - 60.0) and any(w.startswith("chain_share") for w in why)
    assert allowed_usd("stock", P, RISK, TARGETS, "robinhood", 1e9, 10.0, chain_used_usd=80.0)[0] == 0.0
    # BSC has no chain cap
    assert allowed_usd("main", P, RISK, TARGETS, "bsc", 1e9, 10.0, chain_used_usd=1e6)[0] == pytest.approx(0.6 * P)
    # in-range liquidity cap: 0.5% of $10k = $50
    usd, why = allowed_usd("main", P, RISK, TARGETS, "bsc", 10_000.0, 10.0)
    assert usd == pytest.approx(50.0) and any(w.startswith("max_share_of_inrange_liquidity") for w in why)
    # exit cost at mint: == limit allowed, above -> 0 with a reason
    assert allowed_usd("main", P, RISK, TARGETS, "bsc", 1e9, 100.0)[0] > 0
    usd, why = allowed_usd("main", P, RISK, TARGETS, "bsc", 1e9, 100.5)
    assert usd == 0.0 and "exit_cost" in why[0]
    assert allowed_usd("main", 0.0, RISK, TARGETS, "bsc", 1e9, 1.0)[0] == 0.0
    # unknown exit cost / liquidity do not block; all numbers come from config
    assert allowed_usd("main", P, RISK, TARGETS, "bsc", None, None)[0] == pytest.approx(0.6 * P)
    c = copy.deepcopy(RISK)
    c["caps"]["slot_share"]["main"] = 0.1
    c["caps"]["max_exit_cost_bps_at_mint"] = 5
    assert allowed_usd("main", P, c, TARGETS, "bsc", 1e9, 1.0)[0] == pytest.approx(15.0)
    assert allowed_usd("main", P, c, TARGETS, "bsc", 1e9, 10.0)[0] == 0.0
    t = copy.deepcopy(TARGETS)
    t["slots"]["main"]["cap_share"] = 0.05                                   # tighter of the two wins
    assert allowed_usd("main", P, RISK, t, "bsc", 1e9, 1.0)[0] == pytest.approx(7.5)


# ============================================================================= calibration (M2 §1.4)
OHLCV = config.FIXTURES_DIR / "m1" / "ohlcv"
CAL_POOLS = {"bsc_0x8768c8969e": "stock", "bsc_0x02eda8dbc9": "stock",
             "robinhood_0xc3c9f01714": "stock", "robinhood_0x34d0dc122c": "stock",
             "robinhood_0xa70fc67c9f": "meme", "robinhood_0x9501a20bed": "meme"}


def _closes(stem: str) -> list[tuple[int, float]]:
    rows = json.load(open(OHLCV / f"{stem}.json"))["data"]["attributes"]["ohlcv_list"]
    return sorted((int(r[0]) + DAY, float(r[4])) for r in rows)             # close time; closes only (lows can be 0)


def _replay(stem: str, klass: str) -> Counter:
    ks, prices, cnt = KillSwitch(RISK), [], Counter()
    for ts, c in _closes(stem):
        prices.append((ts, c))
        for e in ks.evaluate(ts, obs(klass=klass, prices=list(prices))):
            if e.level != KillLevel.NONE:
                cnt[e.trigger] += 1
    return cnt


@pytest.mark.parametrize("stem", [s for s, k in CAL_POOLS.items() if k == "stock"])
def test_calibration_stock_pools_never_trigger(stem):
    cnt = _replay(stem, "stock")
    print(f"\n[calibration] {stem} (stock): {dict(cnt)}")
    assert not cnt


def test_calibration_meme_pools_trigger_counts():
    res = {stem: _replay(stem, "meme") for stem, k in CAL_POOLS.items() if k == "meme"}
    for stem, cnt in res.items():
        print(f"\n[calibration] {stem} (meme): {dict(cnt)}")
    assert res["robinhood_0x9501a20bed"]["drop_24h"] >= 3                    # WALLET: M2 §1.4 says 4 days with <= -25%
    assert res["robinhood_0xa70fc67c9f"]["drop_24h"] == 0                    # CASHCAT: never in 45 days


# ============================================================================= fake chain for gate tests
POOL = "0x" + "11" * 20
TOK0 = "0x" + "a0" * 20
TOK1 = "0x" + "b1" * 20
QUOTER = CHAINS["bsc"]["quoter_v2"]
SELLER_BAL_SLOT = 7


class FakeChain:
    """Minimal read-only EVM stand-in: slot0, quoter, ERC20 (solidity mapping at slot 7, optional transfer tax)."""

    def __init__(self, sqrt_p=1 << 96, out_ratio=0.99, tax=0.0, paused=None, layout_slot=SELLER_BAL_SLOT,
                 transfer_ok=True, storage=None, code=None):
        self.sqrt_p, self.out_ratio, self.tax, self.paused = sqrt_p, out_ratio, tax, paused
        self.layout_slot, self.transfer_ok = layout_slot, transfer_ok
        self.storage, self.code = storage or {}, code or {}
        self.methods: list[str] = []

    def call(self, method, params):
        self.methods.append(method)
        if method == "eth_getStorageAt":
            return self.storage.get((params[0].lower(), params[1]), "0x" + "00" * 32)
        if method == "eth_getCode":
            return self.code.get(params[0].lower(), "0x")
        raise AssertionError(method)

    def _slot(self, holder):
        return int(abi.keccak_hex(encode(["address", "uint256"], [holder, self.layout_slot])), 16)

    def eth_call(self, to, data, block="latest", *, from_=None, value=0, overrides=None):
        self.methods.append("eth_call")
        to = to.lower()
        ov = {int(k, 16): int(v, 16) for k, v in ((overrides or {}).get(to, {}).get("stateDiff", {})).items()}
        if to == abi.MULTICALL3:
            (calls,) = decode(["(address,bool,bytes)[]"], bytes.fromhex(data[10:]))
            st = {}
            out = []
            for tgt, allow, cd in calls:
                if tgt.lower() in (POOL, QUOTER.lower()):              # pool / quoter reads inside one multicall
                    try:
                        ok, ret = True, self._single(tgt.lower(), "0x" + cd.hex())
                    except Exception:  # noqa: BLE001 - a revert inside the multicall
                        ok, ret = False, "0x"
                    if not ok and not allow:
                        raise RuntimeError("revert")
                    out.append((ok, bytes.fromhex(ret[2:])))
                    continue
                ok, ret = self._token(tgt.lower(), abi.MULTICALL3, "0x" + cd.hex(),
                                      {int(k, 16): int(v, 16) for k, v in (overrides or {}).get(tgt.lower(), {}).get("stateDiff", {}).items()}, st)
                if not ok and not allow:
                    raise RuntimeError("revert")
                out.append((ok, bytes.fromhex(ret[2:])))
            return "0x" + encode(["(bool,bytes)[]"], [out]).hex()
        if to in (POOL, QUOTER.lower()):
            return self._single(to, data)
        return self._token(to, from_ or ZERO, data, ov, {})[1]

    def _single(self, to, data):
        if to == POOL:
            assert data == abi.SEL["slot0"]
            return "0x" + encode(["uint160", "int24", "uint16", "uint16", "uint16", "uint32", "bool"],
                                 [self.sqrt_p, 0, 0, 0, 0, 0, True]).hex()
        if to == QUOTER.lower():
            ((t_in, t_out, amt, fee, lim),) = decode(["(address,address,uint256,uint24,uint160)"], bytes.fromhex(data[10:]))
            # mid-price out of the swap fed through out_ratio (fee + impact)
            zfo = t_in.lower() == TOK0
            mid = amt * self.sqrt_p ** 2 / 2 ** 192 if zfo else amt * 2 ** 192 / self.sqrt_p ** 2
            if self.out_ratio is None:
                raise RuntimeError("execution reverted")
            return "0x" + encode(["uint256", "uint160", "uint32", "uint256"], [int(mid * self.out_ratio), 0, 0, 0]).hex()
        raise AssertionError(to)

    def _token(self, token, caller, data, ov, st):
        sel, args = data[:10], bytes.fromhex(data[10:])
        if sel == gates.SEL_PAUSED:
            if self.paused is None:
                return False, "0x"
            return True, "0x" + encode(["bool"], [self.paused]).hex()
        if sel == abi.SEL["balanceOf"]:
            (who,) = decode(["address"], args)
            who = who.lower()
            bal = st.get(who)
            if bal is None:
                bal = ov.get(self._slot(who), 0)
            return True, "0x" + encode(["uint256"], [bal]).hex()
        if sel == gates.SEL_TRANSFER:
            if not self.transfer_ok:
                return False, "0x"
            to, amt = decode(["address", "uint256"], args)
            src = st.get(caller, ov.get(self._slot(caller), 0))
            st[caller] = src - amt
            st[to.lower()] = st.get(to.lower(), 0) + int(amt * (1 - self.tax))
            return True, "0x" + encode(["bool"], [True]).hex()
        raise AssertionError(sel)


ZERO = "0x" + "00" * 20
META = PoolMeta("bsc", POOL, "pcs_v3", TokenMeta(TOK0, "T0", 18), TokenMeta(TOK1, "T1", 18), 2500, 50, 0)


@pytest.mark.parametrize("zfo", [True, False])
def test_exit_quote_cost_bps_fake(zfo):
    for sqrt_p in (1 << 96, 3 << 94):                                       # price 1.0 and 0.5625
        ch = FakeChain(sqrt_p=sqrt_p, out_ratio=0.9925)
        bps = exit_quote_cost_bps(ch, CHAINS, META, 10 ** 18, zfo)
        assert bps == pytest.approx(75.0, abs=1e-3)
    with pytest.raises(GateError):
        exit_quote_cost_bps(FakeChain(out_ratio=None), CHAINS, META, 10 ** 18, True)
    with pytest.raises(GateError):
        exit_quote_cost_bps(FakeChain(), CHAINS, META, 0, True)


class DriftingChain(FakeChain):
    """Price moves +2 % after every top-level eth_call (the review P1-1 repro: spot and quote read at different blocks)."""

    def eth_call(self, to, data, block="latest", **kw):
        try:
            return super().eth_call(to, data, block, **kw)
        finally:
            self.sqrt_p = int(self.sqrt_p * 1.02 ** 0.5)


@pytest.mark.parametrize("zfo", [True, False])
def test_exit_quote_reads_spot_and_quote_at_the_same_block(zfo):
    """C28 review P1-1: spot (slot0) and the QuoterV2 quote come from one Multicall3 call, so a 2 % move between two
    separate 'latest' reads can no longer enter the cost (it was ~ +/-100bp on a true 75bp)."""
    ch = DriftingChain(out_ratio=0.9925)
    assert exit_quote_cost_bps(ch, CHAINS, META, 10 ** 18, zfo) == pytest.approx(75.0, abs=1e-3)
    assert ch.methods.count("eth_call") == 1


@pytest.mark.parametrize("tax", [0.0, 0.05, 0.3])
def test_sell_tax_estimate_fake(tax):
    ch = FakeChain(tax=tax)
    got, why = sell_tax_estimate(ch, TOK1, POOL, 10 ** 20)
    assert why == "ok" and got == pytest.approx(tax, abs=1e-12)
    assert set(ch.methods) == {"eth_call"}                                  # nothing but eth_call
    for slot in (0, 3, 51):                                                 # layout discovery over several slots
        got, _ = sell_tax_estimate(FakeChain(tax=tax, layout_slot=slot), TOK1, POOL, 10 ** 20)
        assert got == pytest.approx(tax, abs=1e-12)


def test_sell_tax_estimate_none_with_reason():
    got, why = sell_tax_estimate(FakeChain(transfer_ok=False), TOK1, POOL, 10 ** 20)
    assert got is None and "reverted" in why
    got, why = sell_tax_estimate(FakeChain(layout_slot=9999), TOK1, POOL, 10 ** 20)
    assert got is None and "layout" in why
    assert sell_tax_estimate(FakeChain(), TOK1, POOL, 0)[0] is None


def _word(addr: str | None) -> str:
    return "0x" + (addr[2:].rjust(64, "0") if addr else "00" * 32)


def test_token_status_fake_proxy_and_baseline():
    impl, adm = "0x" + "cc" * 20, "0x" + "dd" * 20
    tok = TOK1
    ch = FakeChain(paused=False, storage={(tok, gates.SLOT_IMPL): _word(impl), (tok, gates.SLOT_ADMIN): _word(adm)},
                   code={tok: "0x6080", impl: "0x6001"})
    st = token_status(ch, tok)
    assert st["paused"] is False and st["impl"] == impl and st["admin"] == adm and st["is_proxy"]
    assert st["implementation_changed"] is None and set(ch.methods) <= {"eth_call", "eth_getStorageAt", "eth_getCode"}
    base = st["baseline"]
    assert token_status(ch, tok, base)["implementation_changed"] is False
    ch.storage[(tok, gates.SLOT_IMPL)] = _word("0x" + "ee" * 20)
    st2 = token_status(ch, tok, base)
    assert st2["implementation_changed"] is True and "impl" in st2["changes"]
    ch2 = FakeChain(paused=True)                                            # plain token, paused
    st3 = token_status(ch2, tok)
    assert st3["paused"] is True and not st3["is_proxy"] and gates.token_status_gate(st3).status.value == "FAIL"
    assert token_status(FakeChain(paused=None), tok)["paused"] is None     # no paused()


def test_token_status_fake_beacon_proxy():
    beacon, impl = "0x" + "bb" * 20, "0x" + "cc" * 20
    ch = FakeChain(storage={(TOK1, gates.SLOT_BEACON): _word(beacon)}, code={TOK1: "0x6080", impl: "0x6001"})
    ch.beacon_impl = impl
    orig = ch.eth_call

    def eth_call(to, data, *a, **k):
        if to.lower() == beacon and data == gates.SEL_IMPLEMENTATION:
            return _word(ch.beacon_impl)
        return orig(to, data, *a, **k)
    ch.eth_call = eth_call
    st = token_status(ch, TOK1)
    assert st["is_proxy"] and st["beacon"] == beacon and st["beacon_impl"] == impl and st["impl_code_hash"]
    assert token_status(ch, TOK1, st["baseline"])["implementation_changed"] is False
    ch.beacon_impl = "0x" + "dd" * 20                                       # beacon upgraded -> detected
    assert token_status(ch, TOK1, st["baseline"])["changes"] == ["beacon_impl", "impl_code_hash"]


def test_gate_result_adapters():
    assert gates.exit_cost_gate(100.0, RISK).status.value == "PASS"
    assert gates.exit_cost_gate(100.1, RISK).status.value == "FAIL"
    assert gates.sell_tax_gate(None, "layout not found", RISK).status.value == "REVIEW"
    assert gates.sell_tax_gate(0.05, "ok", RISK).status.value == "FAIL"
    assert gates.sell_tax_gate(0.0, "ok", RISK).status.value == "PASS"


# ============================================================================= online (read-only)
T1_POOL = "0x8768c8969e177575e37435b8295afa2dfb231c86"
FXION = "0x9b8e987e6fec8cf1380c4dca7071e2c7853aeea1"
CASHCAT = "0x020bfc650a365f8bb26819deaabf3e21291018b4"
CASHCAT_POOL = "0xa70fc67c9f69da90b63a0e4c05d229954574e313"


def _meta(rpc, chain, pool):
    from lpbot.chain import snapshot
    return snapshot.pool_meta(rpc, config.load("chains")[chain]["dex"], pool)


@pytest.mark.online
def test_online_exit_quote_cost_t1():
    from lpbot.chain.rpc import Rpc
    rpc = Rpc("bsc", use_hyperrpc=False)
    meta = _meta(rpc, "bsc", T1_POOL)
    stables = {s.lower() for s in CHAINS["bsc"]["stables"]}
    sqrt_p = abi.dec_slot0(rpc.eth_call(T1_POOL, abi.SEL["slot0"]))[0]
    p = (sqrt_p / 2 ** 96) ** 2                                             # token1_raw / token0_raw
    if meta.token0.address in stables:                                      # sell token1 (FXIon) for ~$100
        zfo, amount = False, int(100 * 10 ** meta.token0.decimals * p)
    else:
        zfo, amount = True, int(100 * 10 ** meta.token1.decimals / p)
    bps = exit_quote_cost_bps(rpc, CHAINS, meta, amount, zfo)
    print(f"\n[online] T1 {meta.token0.symbol}/{meta.token1.symbol} $100 exit cost: {bps:.2f} bp")
    assert 0 < bps < 100


@pytest.mark.online
@pytest.mark.parametrize("chain,token", [("bsc", FXION), ("robinhood", CASHCAT)])
def test_online_token_status(chain, token):
    from lpbot.chain.rpc import Rpc
    st = token_status(Rpc(chain, use_hyperrpc=False), token)
    print(f"\n[online] token_status {chain} {token}: " + json.dumps({k: v for k, v in st.items() if k != 'baseline'}))
    assert isinstance(st, dict) and st["code_size"] > 0
    assert token_status(Rpc(chain, use_hyperrpc=False), token, st["baseline"])["implementation_changed"] is False


@pytest.mark.online
@pytest.mark.parametrize("chain,token,pool,units", [("robinhood", CASHCAT, CASHCAT_POOL, 1000), ("bsc", FXION, T1_POOL, 1)])
def test_online_sell_tax(chain, token, pool, units):
    from lpbot.chain.rpc import Rpc
    rpc = Rpc(chain, use_hyperrpc=False)
    dec = abi.dec_uint(rpc.eth_call(token, abi.SEL["decimals"]))
    tax, why = sell_tax_estimate(rpc, token, pool, units * 10 ** dec)
    print(f"\n[online] sell tax {chain} {token}: {tax} ({why})")
    assert (tax is None and why != "ok") or (tax is not None and 0 <= tax < 1)


def test_live_allocation_respects_the_satellite_cap():
    """Owner decision 2026-10-17: live dust is main-only $90; the satellite's future live size must keep
    satellite <= cap_share x (main + satellite)."""
    from lpbot import config
    t = config.load("targets")
    live, cap = t["live_allocation_usd"], t["slots"]["satellite"]["cap_share"]
    assert live["satellite"] == 0 and live["main"] == 90
    m = t["live_satellite_max_usd"]
    assert m <= cap * (live["main"] + m) and m > 0.99 * cap / (1 - cap) * live["main"]
