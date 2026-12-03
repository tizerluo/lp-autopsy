"""KS engine/runner wiring: a soft R1 episode blocks only entry destinations."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from lpbot.ops.runner import PaperRunner
from lpbot.types import KillEvent, KillLevel
from lpbot.v3math import get_sqrt_ratio_at_tick
from test_rotation import PA, PB, T0, _eng, _src


def soft_block(eng, pool, now):
    eng.ks.k["pool_drop_soft"]["since"] = "2026-10-01T00:00:00Z"
    eng.ks._now = now
    eng.ks._active[(f"slot:{pool}", "liquidity_drop")] = KillEvent(
        now, pool, "liquidity_drop", KillLevel.NONE, .6, .5,
        "ALERT: pool_drop_soft liquidity_drop; synthetic",
    )
    assert eng.ks.can_open(pool, now)
    assert not eng.ks.can_enter(pool, now)
    assert eng.ks.can_remint(pool, now)


def actual_stock_soft(eng, pools):
    stock = replace(eng.slot_by_name["satellite"], klass="stock")
    eng.slot_by_name["satellite"] = stock
    eng.slots = [stock]
    eng.ks.k["pool_drop_soft"]["since"] = "2026-10-01T00:00:00Z"
    for pool in pools:
        eng._check_pool("satellite", pool, eng.now)
        eng.set_external_observations(pool, eng.now, tvl=[(eng.now - 86400, 100.), (eng.now, 50.)])
    eng._on_kill(eng.now)
    assert all(eng.ks.is_soft_pool_alert(pool, eng.now) for pool in pools)


def test_soft_alert_blocks_kill_and_owner_switch_targets_but_not_existing_pool(tmp_path):
    eng = _eng(tmp_path, _src())
    soft_block(eng, PB, eng.now)
    assert not eng._eligible("satellite", PB, eng.now)

    # An owner-directed switch reaches the final guard even though it does not
    # use the ranking paths.  It leaves the incumbent alone.
    eng.switch_slot("satellite", PB, eng.now, "owner")
    assert eng.active_pool("satellite") == PA

    # A separate hard kill still exits the incumbent.  With the only backup
    # soft-blocked, post-kill switching cannot enter it.
    eng._switch_after_kill(eng.slot_by_name["satellite"], eng.now)
    assert eng.active_pool("satellite") == PA


def test_owner_switch_rejects_soft_even_when_a_legacy_hard_trigger_is_concurrent(tmp_path):
    eng = _eng(tmp_path, _src())
    soft_block(eng, PB, eng.now)
    eng.ks._active[(f"slot:{PB}", "token_paused")] = KillEvent(
        eng.now, PB, "token_paused", KillLevel.EXIT_SLOT, 1., 1., "synthetic hard kill",
    )
    assert not eng.ks.can_open(PB, eng.now) and eng.ks.entry_restricted(PB, eng.now)
    eng.switch_slot("satellite", PB, eng.now, "owner")
    assert eng.active_pool("satellite") == PA


def test_owner_switch_rejects_calendar_entry_without_changing_legacy_hard_semantics(tmp_path):
    eng = _eng(tmp_path, _src())
    event = eng.now + 1800
    eng.ks.k["event_calendar"] = {"since": "2026-10-01T00:00:00Z", "pre_exit_s": 1800,
                                   "events": [{"pool": PB, "ts_utc": event, "kind": "earnings", "source": "test"}]}
    state = eng.ks._st(PB)
    state.klass, state.chain = "stock", "robinhood"
    assert eng.ks.entry_restricted(PB, eng.now)
    eng.switch_slot("satellite", PB, eng.now, "owner")
    assert eng.active_pool("satellite") == PA


def test_soft_alert_is_filtered_by_rotation_and_weekly_candidate_paths(tmp_path, monkeypatch):
    import lpbot.paper.engine as engine_module

    eng = _eng(tmp_path, _src())
    soft_block(eng, PB, eng.now)
    # The synthetic market immediately clears its artificial observation; keep
    # the entry gate present while exercising the later rotation timer.
    monkeypatch.setattr(eng.ks, "can_enter", lambda pool, now=None: pool != PB and eng.ks.can_open(pool, now))
    eng.run_until(T0 + 3 * 86400)
    assert not [h for h in eng.slot_active_history if h.get("pool") == PB and h.get("prev")]

    # The weekly path has separate candidate construction.  Observe its gate
    # table rather than depending on a particular synthetic fee ranking.
    eng.rotation = {}
    seen = {}

    def decision(active, backups, gates):
        seen.update(active=active, backups=backups, gates=gates)
        return None

    monkeypatch.setattr(engine_module, "switch_decision", decision)
    eng._on_week(eng.now)
    assert PB in seen["gates"] and seen["gates"][PB] is False


def test_actual_r1_alert_on_every_member_keeps_incumbent_remintable_and_never_cools_down(tmp_path, monkeypatch):
    """The all-candidates case is real KillSwitch evaluation, not a mocked entry gate."""
    import lpbot.paper.engine as engine_module

    eng = _eng(tmp_path, _src())
    actual_stock_soft(eng, (PA, PB))
    assert eng.active_pool("satellite") == PA and not eng.kill_exits
    assert all(eng.ks.is_soft_pool_alert(pool, eng.now) for pool in (PA, PB))
    assert eng.ks.can_remint(PA, eng.now)
    assert all(eng.ks.cooldown_until(pool) == 0 for pool in (PA, PB))

    # The normal strategy check sees level NONE for the incumbent, so R1 has
    # not turned into a re-mint block.
    before = len(eng.decisions)
    eng._on_check(eng.now)
    assert len(eng.decisions) > before
    assert all(row["kill_level"] == "none" for row in eng.decisions[before:])

    # Both rotation mechanisms see the soft gates and leave the active pool.
    eng._on_rotate(eng.now)
    seen = {}
    monkeypatch.setattr(engine_module, "switch_decision", lambda active, backups, gates: seen.update(gates=gates) or None)
    eng.rotation = {}
    eng._on_week(eng.now)
    assert seen["gates"][PB] is False and eng.active_pool("satellite") == PA


@pytest.mark.parametrize("state", ["pending", "idle"])
def test_r1_blocks_pending_open_and_idle_reentry_before_both_strategy_paths(tmp_path, state):
    eng = _eng(tmp_path, _src())
    actual_stock_soft(eng, (PA,))
    book = eng._book("satellite", PA, "primary", "k1000")
    book.state, book.position = state, None
    before = len(eng.ledger.entries)
    eng._check_pool("satellite", PA, eng.now)
    assert len(eng.ledger.entries) == before
    assert eng.decisions[-1]["action"] == "blocked"
    assert eng.decisions[-1]["reason"] == "KS entry restricted"


def test_r1_allows_an_existing_open_position_to_remint(tmp_path):
    eng = _eng(tmp_path, _src())
    actual_stock_soft(eng, (PA,))
    book = eng._book("satellite", PA, "primary", "k1000")
    assert book.state == "open" and book.position is not None
    # Force an ordinary out-of-range strategy remint.  The R1 level is NONE
    # and the shared guard must not classify an already-open book as entry.
    tick = book.position.tick_upper + 1000
    eng.ctx[PA].rp.tick = tick
    eng.ctx[PA].rp.sqrt_price_x96 = get_sqrt_ratio_at_tick(tick)
    before = len(eng.ledger.entries)
    eng._check_pool("satellite", PA, eng.now)
    assert len(eng.ledger.entries) == before + 1
    assert eng.ledger.entries[-1].kind == "remint"
    assert eng.decisions[-1]["kill_level"] == "none"


def test_r1_entry_guard_precedes_management_execution(tmp_path):
    eng = _eng(tmp_path, _src())
    actual_stock_soft(eng, (PA,))
    book = eng._book("satellite", PA, "primary", "k1000")
    book.state, book.position = "idle", None
    called = []
    eng._management = SimpleNamespace(enabled=lambda slot: True, active=lambda ts: True,
                                      execute=lambda *args: called.append(args))
    eng._check_pool("satellite", PA, eng.now)
    assert called == [] and eng.decisions[-1]["reason"] == "KS entry restricted"


def test_runner_soft_alert_sets_one_persisted_next_step_quote_request():
    now = 1_800_000_000
    soft = KillEvent(now, "robinhood:pool", "liquidity_drop", KillLevel.NONE, .6, .5,
                     "ALERT: pool_drop_soft liquidity_drop; synthetic")
    runner = object.__new__(PaperRunner)
    runner.engine = SimpleNamespace(kill_log=[soft], slot_active_history=[], ctx={}, ks=SimpleNamespace(halted=False))
    runner.state = {"kill_alerted": 0, "switch_alerted": 0}
    emitted = []
    runner._alert = lambda kind, **data: emitted.append((kind, data))

    PaperRunner._engine_alerts(runner)
    assert runner.state["soft_alert_quote_pending"] == ["robinhood:pool"]
    assert [row[1]["trigger"] for row in emitted] == ["liquidity_drop"]

    # The cursor is durable state: a restarted runner at the same episode does
    # not re-emit it or manufacture another quote request.
    runner.state.pop("soft_alert_quote_pending")
    PaperRunner._engine_alerts(runner)
    assert "soft_alert_quote_pending" not in runner.state
    assert len(emitted) == 1


def test_runner_soft_quote_queue_attempts_only_that_pool_once_and_persists_errors():
    class Gates:
        def __init__(self):
            self.calls = []

        def exit_quote_cost_bps(self, rpc, chains, meta, amount, zero_for_one):
            self.calls.append((rpc, meta, amount, zero_for_one))
            raise RuntimeError("synthetic quote failure")

    runner = object.__new__(PaperRunner)
    runner.engine = SimpleNamespace(now=123, slot_pools=["bsc:pool"], ctx={"bsc:pool": SimpleNamespace(meta="meta")})
    runner.state = {"soft_alert_quote_pending": ["bsc:pool"]}
    runner.clock = lambda: 124
    runner.chains_cfg = {}
    runner.gates = Gates()
    runner._risky_amount = lambda pool: (10, True, SimpleNamespace(symbol="RISK"))
    runner._risky_share = lambda pool, u0, u1: .5
    runner._rpc = lambda chain: "rpc"
    runner._rpc_error = lambda chain, what, error, now: setattr(runner, "error", (chain, what, str(error), now))

    assert PaperRunner._refresh_soft_exit_quotes(runner) == {"pools": 0, "errors": 1}
    assert runner.gates.calls == [("rpc", "meta", 10, True)]
    assert runner.error == ("bsc", "soft_alert_exit_quote RISK", "synthetic quote failure", 124)
    assert "soft_alert_quote_pending" not in runner.state


def test_calendar_timer_evaluates_a_non_grid_boundary_without_moving_kill_grid(tmp_path, monkeypatch):
    eng = _eng(tmp_path, _src())
    eng.run_until(eng.now)  # establish the ordinary fixed kill cadence first
    normal_next = eng._timers["kill"]
    boundary = eng.now + 31 * 60  # deliberately not on the 15-minute kill grid
    monkeypatch.setattr(eng.ks, "next_calendar_transition", lambda now: None)
    eng._timers["calendar"] = boundary
    calls, real = [], eng._evaluate_kills

    def observe(t):
        calls.append(t)
        return real(t)

    monkeypatch.setattr(eng, "_evaluate_kills", observe)
    eng.run_until(boundary)
    assert calls == [boundary]
    assert eng._timers["kill"] == normal_next
    assert "calendar" not in eng._timers
