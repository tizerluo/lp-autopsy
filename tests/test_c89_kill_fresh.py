"""C89: the exit-quote exit timer runs on quote READING times from exit_quote_fresh_reading_since on.

E17 (C83): the paper quote is refreshed hourly (each refresh ~1 min later than the last) and the kill switch evaluates
every 15 min. The timer started at the evaluation that first saw a reading over 150 bp and exited at the evaluation an
hour later, which could still be reading the SAME quote: one reading reached EXIT_SLOT on its own.
"""
from __future__ import annotations

import time

from lpbot.risk import KillSwitch
from lpbot.types import KillLevel
from test_wp5_risk import NOW, K, cfg_with, obs, triggers

HOLD = K["exit_quote_bps_exit_after_s"]
ISO = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3600))


def test_c89_one_stale_reading_never_reaches_exit_and_a_fresh_one_an_hour_on_does():
    ks = KillSwitch(cfg_with(exit_quote_fresh_reading_since=ISO))
    r0 = NOW - 60                                                  # quoted a minute before the first evaluation
    ev = ks.evaluate(NOW, obs(exit_cost_bps=191.0, exit_cost_ts=r0))
    assert triggers(ev) == ["exit_quote_bps_no_remint"]
    for dt in (900, 1800, 2700, 3600, 4500):                       # E17: the same reading, evaluated on the 15-min grid
        ev = ks.evaluate(NOW + dt, obs(exit_cost_bps=191.0, exit_cost_ts=r0))
        assert "exit_quote_bps_exit_after_s" not in triggers(ev)
    assert ks.level("main") == KillLevel.NO_REMINT
    ev = ks.evaluate(NOW + 5400, obs(exit_cost_bps=170.0, exit_cost_ts=r0 + HOLD + 60))   # next hourly reading, still over
    ex = [e for e in ev if e.trigger == "exit_quote_bps_exit_after_s"]
    assert len(ex) == 1 and ex[0].level == KillLevel.EXIT_SLOT and ex[0].value == float(HOLD + 60)
    assert ks.level("main") == KillLevel.EXIT_SLOT


def test_c89_without_a_fresh_reading_the_excess_still_exits_at_twice_the_hold():
    ks = KillSwitch(cfg_with(exit_quote_fresh_reading_since=ISO))
    ks.evaluate(NOW, obs(exit_cost_bps=191.0, exit_cost_ts=NOW - 60))
    assert "exit_quote_bps_exit_after_s" not in triggers(ks.evaluate(NOW + 2 * HOLD - 61,
                                                                     obs(exit_cost_bps=191.0, exit_cost_ts=NOW - 60)))
    ev = ks.evaluate(NOW + 2 * HOLD - 60, obs(exit_cost_bps=191.0, exit_cost_ts=NOW - 60))
    ex = [e for e in ev if e.trigger == "exit_quote_bps_exit_after_s"]
    assert len(ex) == 1 and ex[0].value == float(2 * HOLD) and "fail-safe" in ex[0].detail


def test_c89_a_fresh_reading_under_the_threshold_clears_and_restarts_the_timer():
    ks = KillSwitch(cfg_with(exit_quote_fresh_reading_since=ISO))
    ks.evaluate(NOW, obs(exit_cost_bps=191.0, exit_cost_ts=NOW))
    ev = ks.evaluate(NOW + 3660, obs(exit_cost_bps=147.0, exit_cost_ts=NOW + 3660))
    assert ks.level("main") == KillLevel.NONE and any("CLEARED" in e.detail for e in ev)
    ks.evaluate(NOW + 7320, obs(exit_cost_bps=160.0, exit_cost_ts=NOW + 7320))
    ev = ks.evaluate(NOW + 7320 + 3600, obs(exit_cost_bps=160.0, exit_cost_ts=NOW + 7320))   # stale: no exit
    assert "exit_quote_bps_exit_after_s" not in triggers(ev)
    ev = ks.evaluate(NOW + 7320 + 3700, obs(exit_cost_bps=160.0, exit_cost_ts=NOW + 7320 + 3660))
    assert "exit_quote_bps_exit_after_s" in triggers(ev)


def test_c89_before_since_and_for_computed_costs_the_timer_is_unchanged():
    # before the since key (replay of history) the stale reading still exits an hour of evaluations later
    late = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 10 * 3600))
    for cfg in (cfg_with(exit_quote_fresh_reading_since=late), cfg_with(exit_quote_fresh_reading_since=None),
                cfg_with()):
        ks = KillSwitch(cfg)
        ks.evaluate(NOW, obs(exit_cost_bps=191.0, exit_cost_ts=NOW - 60))
        ev = ks.evaluate(NOW + HOLD, obs(exit_cost_bps=191.0, exit_cost_ts=NOW - 60))
        assert "exit_quote_bps_exit_after_s" in triggers(ev)
    # a cost computed at the evaluation itself (no reading time) keeps evaluation-time semantics after since too
    ks = KillSwitch(cfg_with(exit_quote_fresh_reading_since=ISO))
    ks.evaluate(NOW, obs(exit_cost_bps=191.0))
    assert "exit_quote_bps_exit_after_s" not in triggers(ks.evaluate(NOW + HOLD - 1, obs(exit_cost_bps=191.0)))
    assert "exit_quote_bps_exit_after_s" in triggers(ks.evaluate(NOW + HOLD, obs(exit_cost_bps=191.0)))


def test_c89_engine_stamps_an_injected_quote_with_its_reading_time(tmp_path, monkeypatch):
    from test_rotation import PA, T0, _eng, _src
    eng = _eng(tmp_path, _src())
    eng.run_until(T0 + 3600)
    eng.set_external_observations(PA, T0 + 3000, exit_cost_bps=191.0)
    assert eng._ext[PA]["exit_cost_ts"] == T0 + 3000
    seen, orig = [], eng.ks.evaluate

    def spy(now, obs):
        seen.append(obs.slots[PA])
        return orig(now, obs)
    monkeypatch.setattr(eng.ks, "evaluate", spy)
    eng._on_kill(T0 + 3600)
    assert seen and seen[0].exit_cost_bps == 191.0 and seen[0].exit_cost_ts == T0 + 3000
