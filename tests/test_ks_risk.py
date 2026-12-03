"""KS R1–R3 boundaries: soft stock pool drops, scheduled exits, and price clear bands."""
from __future__ import annotations

import copy
from datetime import datetime, timezone

from lpbot import config
from lpbot.risk import KillSwitch, Observations, SlotObs
from lpbot.risk.killswitch import DAY, next_us_equity_reentry, us_equity_holidays
from lpbot.types import KillLevel


RISK = config.load("risk")
NOW = int(datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc).timestamp())
POOL = "robinhood:0x" + "11" * 20


def cfg(**entries):
    value = copy.deepcopy(RISK)
    value["kill"].update(entries)
    return value


def observation(*, klass="stock", chain="robinhood", prices=None, tvl=None, active_liq=None):
    return Observations({POOL: SlotObs(POOL, klass, chain, prices=prices or [], tvl=tvl or [],
                                       active_liq=active_liq or [])})


def event_keys(events):
    return [(event.trigger, event.level, event.detail) for event in events]


def test_r1_soft_drop_preserves_pre_since_legacy_exit_then_changes_episode_to_alert_once():
    t = NOW
    value = cfg(pool_drop_soft={"classes": ["stock"], "triggers": ["tvl_drop_24h", "liquidity_drop"],
                                "since": datetime.fromtimestamp(t + 1, timezone.utc).isoformat()})
    ks = KillSwitch(value)
    bad = observation(tvl=[(t - DAY, 100.0), (t, 60.0)])
    assert event_keys(ks.evaluate(t, bad)) == [("tvl_drop_24h", KillLevel.EXIT_SLOT, "TVL -40.0% in 24h")]
    old_cooldown = ks.cooldown_until(POOL)
    events = ks.evaluate(t + 1, observation(tvl=[(t + 1 - DAY, 100.0), (t + 1, 60.0)]))
    assert event_keys(events) == [("tvl_drop_24h", KillLevel.NONE, "ALERT: pool_drop_soft tvl_drop_24h; TVL -40.0% in 24h")]
    assert ks.cooldown_until(POOL) == old_cooldown  # R1 never starts or extends it
    # A historical EXIT cooldown is deliberately not retroactively erased; a fresh post-since episode has none.
    assert not ks.can_remint(POOL, t + 1)
    assert not ks.can_enter(POOL, t + 1) and ks.is_soft_pool_alert(POOL, t + 1)
    fresh = KillSwitch(value)
    fresh_events = fresh.evaluate(t + 1, observation(tvl=[(t + 1 - DAY, 100.0), (t + 1, 60.0)]))
    assert fresh_events[0].level == KillLevel.NONE and fresh.cooldown_until(POOL) == 0 and fresh.can_remint(POOL)
    assert ks.evaluate(t + 2, observation(tvl=[(t + 2 - DAY, 100.0), (t + 2, 60.0)])) == []
    cleared = ks.evaluate(t + 3, observation(tvl=[(t + 3 - DAY, 100.0), (t + 3, 100.0)]))
    assert event_keys(cleared) == [("tvl_drop_24h", KillLevel.NONE, "CLEARED: ALERT: pool_drop_soft tvl_drop_24h")]


def test_r1_soft_liquidity_blocks_only_stock_candidate_entry_and_meme_is_legacy():
    value = cfg(pool_drop_soft={"classes": ["stock"], "triggers": ["liquidity_drop", "tvl_drop_24h"], "since": NOW - 1})
    points = [(NOW - 8 * 3600, 100.0), (NOW - 1800, 30.0)]
    ks = KillSwitch(value)
    events = ks.evaluate(NOW, observation(active_liq=points))
    assert event_keys(events)[0][:2] == ("liquidity_drop", KillLevel.NONE)
    assert ks.can_remint(POOL) and not ks.can_enter(POOL)
    meme = KillSwitch(value)
    events = meme.evaluate(NOW, observation(klass="meme", active_liq=points))
    assert event_keys(events)[0][:2] == ("liquidity_drop", KillLevel.EXIT_SLOT)


def test_entry_restricted_exposes_soft_alert_even_when_a_concurrent_hard_kill_already_blocks_opening():
    value = cfg(pool_drop_soft={"classes": ["stock"], "triggers": ["liquidity_drop", "tvl_drop_24h"], "since": NOW - 1})
    points = [(NOW - 8 * 3600, 100.0), (NOW - 1800, 30.0)]
    ks = KillSwitch(value)
    ks.evaluate(NOW, observation(active_liq=points, prices=[(NOW - DAY, 100.0), (NOW, 90.0)]))
    assert not ks.can_open(POOL) and ks.is_soft_pool_alert(POOL) and ks.entry_restricted(POOL)


def test_r1_converts_a_legacy_tvl_clear_band_episode_without_extending_cooldown():
    start = NOW
    enabled = datetime.fromtimestamp(start + 60, timezone.utc).isoformat()
    value = cfg(clear_hysteresis={"frac": .10, "triggers": ["tvl_drop_24h"], "since": datetime.fromtimestamp(start - 1, timezone.utc).isoformat()},
                pool_drop_soft={"classes": ["stock"], "triggers": ["tvl_drop_24h"], "since": enabled})
    ks = KillSwitch(value)
    assert ks.evaluate(start, observation(tvl=[(start - DAY, 100.0), (start, 60.0)]))[0].level == KillLevel.EXIT_SLOT
    cooldown = ks.cooldown_until(POOL)
    # 38% is inside C79's 36% clear band but below the ordinary 40% trigger.
    events = ks.evaluate(start + 60, observation(tvl=[(start + 60 - DAY, 100.0), (start + 60, 62.0)]))
    assert event_keys(events) == [("tvl_drop_24h", KillLevel.NONE, "ALERT: pool_drop_soft tvl_drop_24h; TVL -38.0% in 24h")]
    assert ks.cooldown_until(POOL) == cooldown and ks.is_soft_pool_alert(POOL, start + 60)


def test_r2_calendar_exit_has_no_cooldown_and_uses_dst_and_regular_holiday_calendar():
    # E33: 20:00Z earnings (Oct 28 EDT) -> Oct 29 regular 09:30 EDT + 1h = 14:30Z.
    event = int(datetime(2026, 10, 28, 20, 0, tzinfo=timezone.utc).timestamp())
    reentry = int(datetime(2026, 10, 29, 14, 30, tzinfo=timezone.utc).timestamp())
    assert next_us_equity_reentry(event) == reentry
    # Thanksgiving is a full close: the next regular session is Friday, after the Nov 1 DST change.
    thanksgiving = int(datetime(2026, 11, 26, 21, 0, tzinfo=timezone.utc).timestamp())
    assert next_us_equity_reentry(thanksgiving) == int(datetime(2026, 11, 27, 15, 30, tzinfo=timezone.utc).timestamp())
    assert datetime(2026, 4, 3).date() in us_equity_holidays(2026)  # Good Friday; Easter is Apr 5.
    assert datetime(2021, 12, 31).date() not in us_equity_holidays(2021)  # Saturday NYD does not close Friday.
    value = cfg(event_calendar={"since": event - 3600, "pre_exit_s": 1800,
                                "events": [{"pool": POOL, "ts_utc": "2026-10-28T20:00:00Z", "kind": "earnings", "source": "fixture"}]})
    ks = KillSwitch(value)
    assert ks.evaluate(event - 1801, observation()) == []
    events = ks.evaluate(event - 1800, observation())
    assert event_keys(events) == [("event_calendar_exit", KillLevel.EXIT_SLOT,
                                   f"event calendar earnings: planned exit; re-entry after {reentry}")]
    assert ks.cooldown_until(POOL) == 0
    assert not ks.can_open(POOL, event) and not ks.can_enter(POOL, event)
    assert ks.entry_restricted(POOL, event)  # central owner/manual gate does not depend on can_open.
    assert ks.evaluate(reentry - 1, observation()) == []
    assert event_keys(ks.evaluate(reentry, observation())) == [("event_calendar_exit", KillLevel.NONE,
                                                                  "CLEARED: event_calendar_exit")]
    assert ks.can_open(POOL, reentry) and ks.can_enter(POOL, reentry)
    assert ks.next_calendar_transition(event - 1801) == event - 1800
    assert ks.next_calendar_transition(event - 1800) == reentry
    assert ks.next_calendar_transition(reentry) is None


def test_r2_calendar_only_targets_robinhood_stock_and_pre_since_is_legacy():
    event = int(datetime(2026, 10, 28, 20, 0, tzinfo=timezone.utc).timestamp())
    value = cfg(event_calendar={"since": event + 1, "pre_exit_s": 1800,
                                "events": [{"pool": POOL, "ts_utc": event, "kind": "earnings", "source": "fixture"}]})
    assert KillSwitch(value).evaluate(event, observation()) == []
    active = cfg(event_calendar={"since": event - 1, "pre_exit_s": 1800,
                                 "events": [{"pool": POOL, "ts_utc": event, "kind": "earnings", "source": "fixture"}]})
    assert KillSwitch(active).evaluate(event, observation(klass="meme")) == []
    assert KillSwitch(active).evaluate(event, observation(chain="bsc")) == []


def test_r3_price_clear_hysteresis_is_independent_and_applies_to_stock_and_meme():
    value = cfg(price_clear_hysteresis={"frac": .10, "triggers": ["drop_24h", "drop_from_7d_high"], "since": NOW - 1})
    for klass, threshold in (("stock", .08), ("meme", .25)):
        ks = KillSwitch(value)
        start = [(NOW - DAY, 100.0), (NOW, 100.0 * (1 - threshold))]
        assert event_keys(ks.evaluate(NOW, observation(klass=klass, prices=start)))[0][:2] == ("drop_24h", KillLevel.EXIT_SLOT)
        band = [(NOW + 60 - DAY, 100.0), (NOW + 60, 100.0 * (1 - threshold * .95))]
        assert ks.evaluate(NOW + 60, observation(klass=klass, prices=band)) == []
        assert ks.level(POOL, NOW + 60) == KillLevel.EXIT_SLOT
        clear = [(NOW + 120 - DAY, 100.0), (NOW + 120, 100.0 * (1 - threshold * .90))]
        events = ks.evaluate(NOW + 120, observation(klass=klass, prices=clear))
        assert event_keys(events) == [("drop_24h", KillLevel.NONE, "CLEARED: drop_24h")]


def test_r3_pre_since_keeps_legacy_clear_behavior():
    value = cfg(price_clear_hysteresis={"frac": .10, "triggers": ["drop_24h", "drop_from_7d_high"], "since": NOW + 999})
    ks = KillSwitch(value)
    ks.evaluate(NOW, observation(prices=[(NOW - DAY, 100.0), (NOW, 92.0)]))
    events = ks.evaluate(NOW + 60, observation(prices=[(NOW + 60 - DAY, 100.0), (NOW + 60, 92.4)]))
    assert event_keys(events) == [("drop_24h", KillLevel.NONE, "CLEARED: drop_24h")]
