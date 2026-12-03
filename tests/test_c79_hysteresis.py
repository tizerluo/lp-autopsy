"""C79: clear hysteresis. A listed trigger, once active, clears only at <= (1 - frac) x threshold (from the since key).

E17: an exit quote of 155 -> 147 -> 155bp cleared the no-remint each time it dipped and reset the exit timer, so a
reading hovering at the line never escalated. E21: tvl_drop_24h 40.03 % -> 39.91 % -> 40.07 % fired, cleared and fired
again (each new EXIT_SLOT re-starts the 72 h cooldown)."""
from __future__ import annotations

import time

from lpbot.risk import KillSwitch
from lpbot.types import KillLevel
from test_wp5_risk import NOW, K, cfg_with, obs, triggers

THR = K["exit_quote_bps_no_remint"]
HOLD = K["exit_quote_bps_exit_after_s"]
TRIG = ["exit_quote_bps_no_remint", "tvl_drop_24h"]
DAY = 86400


def _hy(since_dt=-3600, frac=0.10, trig=TRIG):
    since = None if since_dt is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + since_dt))
    return cfg_with(clear_hysteresis={"frac": frac, "triggers": list(trig), "since": since})


def _eq(ks, t, bps):
    return ks.evaluate(t, obs(exit_cost_bps=bps))


def test_c79_exit_quote_in_the_band_keeps_the_no_remint_and_its_timer():
    ks = KillSwitch(_hy())
    assert triggers(_eq(ks, NOW, THR + 5)) == ["exit_quote_bps_no_remint"]
    assert _eq(ks, NOW + 900, THR - 3) == []                         # 147bp: no CLEARED, stays NO_REMINT
    assert ks.level("main") == KillLevel.NO_REMINT
    assert _eq(ks, NOW + 1800, THR * 0.9 + 1) == []                  # still above 135bp
    ev = _eq(ks, NOW + HOLD, THR + 5)                                # over again: timer ran from NOW -> exit
    assert triggers(ev) == ["exit_quote_bps_exit_after_s"] and ev[0].level == KillLevel.EXIT_SLOT


def test_c79_exit_quote_needs_a_reading_over_the_line_to_escalate_and_clears_at_90_percent():
    ks = KillSwitch(_hy())
    _eq(ks, NOW, THR + 5)
    assert _eq(ks, NOW + HOLD, THR - 3) == []                        # an hour on, in the band: no exit
    assert ks.level("main") == KillLevel.NO_REMINT
    ev = _eq(ks, NOW + HOLD + 900, THR * 0.9)                        # 135bp: cleared
    assert [e.detail for e in ev] == ["CLEARED: exit_quote_bps_no_remint"] and ks.level("main") == KillLevel.NONE
    _eq(ks, NOW + HOLD + 1800, THR + 5)                              # a new excess starts a new timer
    assert "exit_quote_bps_exit_after_s" not in triggers(_eq(ks, NOW + HOLD + 1800 + HOLD - 1, THR + 5))


def test_c79_an_active_exit_stays_in_the_band_and_a_missing_quote_clears():
    ks = KillSwitch(_hy())
    _eq(ks, NOW, THR + 5)
    _eq(ks, NOW + HOLD, THR + 5)                                     # exit fired
    assert _eq(ks, NOW + HOLD + 900, THR - 3) == []                  # both kept, no CLEARED
    ev = ks.evaluate(NOW + HOLD + 1800, obs())                       # no quote (book closed, C93): clears
    assert sorted(e.detail for e in ev) == ["CLEARED: exit_quote_bps_exit_after_s", "CLEARED: exit_quote_bps_no_remint"]


def test_c79_before_since_or_off_the_old_behaviour_is_unchanged():
    for cfg in (_hy(since_dt=3 * HOLD), _hy(since_dt=None), cfg_with()):
        ks = KillSwitch(cfg)
        _eq(ks, NOW, THR + 5)
        assert [e.detail for e in _eq(ks, NOW + 900, THR - 3)] == ["CLEARED: exit_quote_bps_no_remint"]
        _eq(ks, NOW + 1800, THR + 5)
        assert "exit_quote_bps_exit_after_s" not in triggers(_eq(ks, NOW + HOLD, THR + 5))   # timer restarted


def _tvl(ks, t, drop):
    return ks.evaluate(t, obs(tvl=[(t - DAY - 60, 1000.0), (t, 1000.0 * (1 - drop))]))


def test_c79_tvl_drop_does_not_flap_at_the_line_or_restart_the_cooldown():
    thr = K["tvl_drop_24h"]
    ks = KillSwitch(_hy())
    ev = _tvl(ks, NOW, thr + 0.0003)                                 # E21: 40.03 %
    assert triggers(ev) == ["tvl_drop_24h"] and ev[0].level == KillLevel.EXIT_SLOT
    cd = ks.cooldown_until("main")
    assert _tvl(ks, NOW + 900, thr - 0.0009) == []                   # 39.91 %: kept
    assert _tvl(ks, NOW + 3600, thr + 0.0007) == []                  # 40.07 %: same event, no new one
    assert ks.cooldown_until("main") == cd
    assert _tvl(ks, NOW + 4500, thr * 0.9 + 0.001) == []
    assert [e.detail for e in _tvl(ks, NOW + 5400, thr * 0.9)] == ["CLEARED: tvl_drop_24h"]
    # off: the E21 sequence fires twice and re-starts the cooldown
    ks = KillSwitch(cfg_with())
    _tvl(ks, NOW, thr + 0.0003)
    assert [e.detail for e in _tvl(ks, NOW + 900, thr - 0.0009)] == ["CLEARED: tvl_drop_24h"]
    assert triggers(_tvl(ks, NOW + 3600, thr + 0.0007)) == ["tvl_drop_24h"]
    assert ks.cooldown_until("main") == NOW + 3600 + ks.cooldown_s


def test_c79_unlisted_triggers_and_never_active_values_are_untouched():
    ks = KillSwitch(_hy(trig=["tvl_drop_24h"]))                      # exit quote not listed
    _eq(ks, NOW, THR + 5)
    assert [e.detail for e in _eq(ks, NOW + 900, THR - 3)] == ["CLEARED: exit_quote_bps_no_remint"]
    ks = KillSwitch(_hy())
    assert _eq(ks, NOW, THR - 3) == [] and ks.level("main") == KillLevel.NONE   # in the band, never active


# ----------------------------------------------------------------------------- review round 1 (Codex FIX-FIRST)
def test_c79_a_later_supplied_over_since_does_not_reset_a_kept_episode():
    # P2: 155 @ 0 -> 147 @ 900 (kept) -> 191 @ 3600 with the observation supplying over_since = 3600
    ks = KillSwitch(_hy())
    _eq(ks, NOW, THR + 5)
    _eq(ks, NOW + 900, THR - 3)
    ev = ks.evaluate(NOW + HOLD, obs(exit_cost_bps=191.0, exit_cost_over_since=NOW + HOLD))
    assert triggers(ev) == ["exit_quote_bps_exit_after_s"]
    # an EXIT already active is not cleared by a later supplied over_since at 191bp
    ks = KillSwitch(_hy())
    _eq(ks, NOW, THR + 5)
    _eq(ks, NOW + HOLD, THR + 5)
    _eq(ks, NOW + HOLD + 900, THR - 3)
    assert ks.evaluate(NOW + HOLD + 1800, obs(exit_cost_bps=191.0, exit_cost_over_since=NOW + HOLD + 1800)) == []
    # off: the supplied value still wins (unchanged)
    ks = KillSwitch(cfg_with())
    _eq(ks, NOW, THR + 5)
    ev = ks.evaluate(NOW + HOLD, obs(exit_cost_bps=191.0, exit_cost_over_since=NOW + HOLD))
    assert "exit_quote_bps_exit_after_s" not in triggers(ev)


def test_c79_an_episode_cleared_by_omission_is_not_revived_by_the_merge():
    # round 2 P2: 155 @ 0 -> 147 @ 900 (kept) -> slot omitted @ 1800 (CLEARED) -> 191 @ 3600 with over_since = 3600
    for cfg in (_hy(), _gates()):
        ks = KillSwitch(cfg)
        _eq(ks, NOW, THR + 5)
        _eq(ks, NOW + 900, THR - 3)
        ev = ks.evaluate(NOW + 1800, obs(slot="other"))
        assert "CLEARED: exit_quote_bps_no_remint" in [e.detail for e in ev]
        ev = ks.evaluate(NOW + HOLD, obs(exit_cost_bps=191.0, exit_cost_over_since=NOW + HOLD))
        assert triggers(ev) == ["exit_quote_bps_no_remint"] and ks.cooldown_until("main") == 0


def _gates(**over):
    c = _hy()
    c["kill"]["exit_quote_fresh_reading_since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 7200))
    c["kill"].update(over)
    return c


def _rd(ks, t, bps, ts):
    return ks.evaluate(t, obs(exit_cost_bps=bps, exit_cost_ts=ts))


def test_c79_with_c89_reading_times_band_readings_keep_the_timer_and_never_escalate():
    ks = KillSwitch(_gates())
    r0 = NOW - 60
    assert triggers(_rd(ks, NOW, THR + 5, r0)) == ["exit_quote_bps_no_remint"]
    for dt in range(900, 4 * HOLD, 900):                             # a stale in-band reading for hours: no exit
        assert _rd(ks, NOW + dt, THR - 3, r0 + HOLD) == []
    assert ks.level("main") == KillLevel.NO_REMINT
    ev = _rd(ks, NOW + 4 * HOLD, 191.0, NOW + 4 * HOLD - 60)          # fresh reading over the line: timer from r0
    ex = [e for e in ev if e.trigger == "exit_quote_bps_exit_after_s"]
    assert len(ex) == 1 and ex[0].value == float(4 * HOLD) and "fail-safe" not in ex[0].detail


def test_c79_with_c89_the_2x_fail_safe_still_fires_on_a_stale_reading_over_the_line():
    ks = KillSwitch(_gates())
    r0 = NOW - 60
    _rd(ks, NOW, 191.0, r0)
    assert "exit_quote_bps_exit_after_s" not in triggers(_rd(ks, NOW + 2 * HOLD - 61, 191.0, r0))
    ev = _rd(ks, NOW + 2 * HOLD - 60, 191.0, r0)
    ex = [e for e in ev if e.trigger == "exit_quote_bps_exit_after_s"]
    assert len(ex) == 1 and "fail-safe" in ex[0].detail


def test_c79_with_c89_and_c93_an_engine_book_closing_clears_kept_triggers_and_keeps_the_cooldown(tmp_path):
    from lpbot.paper import BookKey
    from test_rotation import PA, T0, _eng, _src
    eng = _eng(tmp_path, _src())
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))   # noqa: E731
    eng.risk_cfg["kill"]["exit_quote_open_book_since"] = iso(T0)         # C93 (engine side)
    eng.ks.k["exit_quote_fresh_reading_since"] = iso(T0)                 # C89
    eng.ks.k["clear_hysteresis"] = {"frac": 0.10, "triggers": TRIG, "since": iso(T0)}   # C79
    eng.run_until(T0 + 3600)
    b = eng.ledger.books[BookKey("satellite", PA, "primary", "k1000")]
    eng.set_external_observations(PA, T0 + 3000, exit_cost_bps=191.0)
    eng._on_kill(T0 + 3600)
    assert eng.ks.level(PA) == KillLevel.NO_REMINT
    eng.set_external_observations(PA, T0 + 6600, exit_cost_bps=147.0)  # in the band: kept, no event
    n = len(eng.ks.log)
    eng._on_kill(T0 + 7200)
    assert len(eng.ks.log) == n and eng.ks.level(PA) == KillLevel.NO_REMINT
    b.state = "idle"                                                    # book closed: quote ignored -> cleared
    eng._on_kill(T0 + 8100)
    assert [e.detail for e in eng.ks.log[n:]] == ["CLEARED: exit_quote_bps_no_remint"]
    assert eng.ks.level(PA) == KillLevel.NONE and eng.ks.cooldown_until(PA) == 0



def test_c79_with_c89_and_c93_an_engine_exit_closes_the_book_then_c93_clears_and_the_cooldown_stays(tmp_path):
    # real flow: the engine exits the pool on EXIT_SLOT (book idle); at the next evaluation C93 drops the quote, so
    # hysteresis cannot keep the triggers; the 72 h cooldown from the exit stands
    from lpbot.paper import BookKey
    from test_rotation import PA, T0, _eng, _src
    eng = _eng(tmp_path, _src())
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))   # noqa: E731
    eng.risk_cfg["kill"]["exit_quote_open_book_since"] = iso(T0)
    eng.ks.k["exit_quote_fresh_reading_since"] = iso(T0)
    eng.ks.k["clear_hysteresis"] = {"frac": 0.10, "triggers": TRIG, "since": iso(T0)}
    eng.run_until(T0 + 3600)
    b = eng.ledger.books[BookKey("satellite", PA, "primary", "k1000")]
    eng.set_external_observations(PA, T0 + 3000, exit_cost_bps=191.0)
    eng._on_kill(T0 + 3600)
    eng.set_external_observations(PA, T0 + 3000 + HOLD + 100, exit_cost_bps=191.0)   # fresh reading an hour on
    n = len(eng.ks.log)
    eng._on_kill(T0 + 3600 + HOLD)
    assert triggers(eng.ks.log[n:]) == ["exit_quote_bps_exit_after_s"] and b.state == "idle"
    cd = eng.ks.cooldown_until(PA)
    assert cd == T0 + 3600 + HOLD + eng.ks.cooldown_s
    eng.set_external_observations(PA, T0 + 3000 + 2 * HOLD + 100, exit_cost_bps=147.0)   # in the band, book closed
    n = len(eng.ks.log)
    eng._on_kill(T0 + 3600 + 2 * HOLD)
    assert sorted(e.detail for e in eng.ks.log[n:]) == ["CLEARED: exit_quote_bps_exit_after_s",
                                                        "CLEARED: exit_quote_bps_no_remint"]
    assert eng.ks.level(PA) == KillLevel.EXIT_SLOT and eng.ks.cooldown_until(PA) == cd   # cooldown untouched
