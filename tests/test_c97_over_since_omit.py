"""C97: a slot left out of an evaluation ends its exit-quote episode. Its triggers were CLEARED, but over_since stayed,
so a later excess was timed from the old start and could exit (with the 72 h cooldown) at the first reading back.
The paper engine leaves a pool out only once it is retired (never re-added in the run): no paper history changes."""
from __future__ import annotations

import time

import pytest

from lpbot.risk import KillSwitch, Observations, PortfolioObs, SlotObs
from lpbot.types import KillLevel
from test_wp5_risk import NOW, K, cfg_with, obs, triggers

THR = K["exit_quote_bps_no_remint"]
HOLD = K["exit_quote_bps_exit_after_s"]
PAST = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 3600))

CFGS = {
    "default": cfg_with(),
    "c89_fresh": cfg_with(exit_quote_fresh_reading_since=PAST),
    "c79_on": cfg_with(clear_hysteresis={"frac": 0.10, "triggers": ["exit_quote_bps_no_remint", "tvl_drop_24h"],
                                         "since": PAST}),
}


def _q(ks, t, bps, fresh):
    return ks.evaluate(t, obs(exit_cost_bps=bps, exit_cost_ts=t if fresh else None))


@pytest.mark.parametrize("name", list(CFGS))
def test_c97_an_omitted_slot_restarts_its_exit_quote_timer(name):
    ks, fresh = KillSwitch(CFGS[name]), name == "c89_fresh"
    assert triggers(_q(ks, NOW, THR + 5, fresh)) == ["exit_quote_bps_no_remint"]
    ev = ks.evaluate(NOW + 1800, obs(slot="other"))                  # main left out: CLEARED
    assert [e.detail for e in ev if e.slot == "main"] == ["CLEARED: exit_quote_bps_no_remint"]
    ev = _q(ks, NOW + HOLD, THR + 41, fresh)                         # back at 191bp: a new episode, no exit
    assert triggers(ev) == ["exit_quote_bps_no_remint"] and ks.level("main") == KillLevel.NO_REMINT
    assert ks.cooldown_until("main") == 0
    ev = _q(ks, NOW + 2 * HOLD, THR + 41, fresh)                     # a full hour over on the new start: exit
    assert triggers(ev) == ["exit_quote_bps_exit_after_s"] and ks.level("main") == KillLevel.EXIT_SLOT


def test_c97_a_slot_present_every_evaluation_keeps_its_timer():
    ks = KillSwitch(cfg_with())
    _q(ks, NOW, THR + 5, False)
    _q(ks, NOW + 1800, THR + 5, False)
    assert triggers(_q(ks, NOW + HOLD, THR + 5, False)) == ["exit_quote_bps_exit_after_s"]


def _obs(t, *slots):
    return Observations({s: SlotObs(s, "stock", "bsc", exit_cost_bps=THR + 5) for s in slots}, PortfolioObs())


def test_c97_leaving_out_one_slot_does_not_touch_another():
    ks = KillSwitch(cfg_with())
    ks.evaluate(NOW, _obs(NOW, "main", "stock"))
    ks.evaluate(NOW + 1800, _obs(NOW + 1800, "main"))               # stock left out
    ev = ks.evaluate(NOW + HOLD, _obs(NOW + HOLD, "main", "stock"))
    assert [e.slot for e in ev if e.trigger == "exit_quote_bps_exit_after_s"] == ["main"]
