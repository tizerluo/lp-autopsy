"""Wide paper arms: continuous OOR timing and strict isolation of existing books."""
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from lpbot.paper import BookKey, PaperEngine
from lpbot.paper.weekly import pa1, weekly_report, week_start_of
from lpbot.strategy import snap_range
from lpbot.types import KillLevel
from test_c100_mint_exit_cap import POOL, T0, iso
from test_p1_management import managed_engine, move

LEGACY = ('primary', 'k0.5', 'k2', 'strict')
WIDE = ('k6', 'k10')
WIDE_CONFIG = yaml.safe_load((Path(__file__).resolve().parents[1] / 'config/strategy.yaml').read_text())['shadow']


def engine(tmp_path, *, mode='managed', arms=None, metadata=None, management_every=None):
    seed = managed_engine(tmp_path, arms=LEGACY, scales={'k1000': 1000, 'dust': 90})
    st = deepcopy(seed.strategy_cfg)
    st['shadow'].update({arm: {**WIDE_CONFIG[arm], 'enabled_at': metadata} for arm in WIDE})
    if mode == 'legacy':
        st['management'] = {'since': None}
    elif mode == 'disabled':
        st['management']['slots'] = {'main': {'enabled': False}}
    elif mode == 'deferred':
        st['management']['slots'] = {'main': {'since': iso(T0 + 10 * 86400)}}
    if management_every is not None:
        st['management']['check_every_s'] = management_every
    (seed.cfg_dir / 'strategy.yaml').write_text(yaml.safe_dump(st))
    e = PaperEngine(seed.cfg_dir, seed.source, arms=arms, scales={'k1000': 1000, 'dust': 90},
                    sigma_fallback={POOL: .01}, apply_static_caps=False)
    e.ledger.slippage_cap_bps = 1000
    return e


def wide_books(e):
    return [b for k, b in e.ledger.books.items() if k.arm in WIDE]


def price(e, tick, t):
    move(e, tick, t)
    e._observe_wide_pool(POOL, t)


def check(e, t):
    e._check_pool('main', POOL, t)


def old_projection(e):
    fp = e.fingerprint()
    return {'books': {k: v for k, v in fp['books'].items() if k[2] in LEGACY},
            'ledger': [v for v in fp['ledger'] if v[1][2] in LEGACY],
            'decisions': [v for v in fp['decisions'] if v['key'][2] in LEGACY],
            'kill': fp['kill'], 'active': fp['active']}


@pytest.mark.parametrize('mode', ['legacy', 'managed', 'disabled', 'deferred'])
def test_width_and_in_range_hold_in_all_slot_management_modes(tmp_path, mode):
    e = engine(tmp_path, mode=mode)
    e.run_until(T0)
    assert e.arms == [*LEGACY, *WIDE]
    assert len(wide_books(e)) == 4
    for book in wide_books(e):
        assert book.n_open == 1
        assert (book.position.tick_lower, book.position.tick_upper) == snap_range(0, .01 * (6 if book.key.arm == 'k6' else 10),
                                                                                e.ctx[POOL].meta.tick_spacing)
    price(e, 400, T0 + 1)
    for t in (T0 + 3600, T0 + 86400, T0 + 3 * 86400):
        check(e, t)
        e._check_wide_due(t)
    assert all(b.n_remint == 0 for b in wide_books(e))


@pytest.mark.parametrize('mode', ['legacy', 'managed', 'disabled', 'deferred'])
def test_outside_24h_wait_and_return_resets_continuous_clock(tmp_path, mode):
    e = engine(tmp_path, mode=mode)
    e.run_until(T0)
    price(e, 4000, T0 + 1)
    e._check_wide_due(T0 + 86400)
    assert all(b.n_remint == 0 for b in wide_books(e))
    # A brief return between checks must clear the deadline, even when the slot is legacy/disabled.
    price(e, 0, T0 + 86400)
    price(e, 4000, T0 + 86401)
    e._check_wide_due(T0 + 86402)
    assert all(b.n_remint == 0 for b in wide_books(e))
    e._check_wide_due(T0 + 2 * 86400)
    assert all(b.n_remint == 0 for b in wide_books(e))
    e._check_wide_due(T0 + 2 * 86400 + 1)
    assert all(b.n_remint == 1 for b in wide_books(e))
    assert all(e._wide_trails[b.key].oor_since is None for b in wide_books(e))
    # New widths centre at current price using the identical primary sigma estimator.
    for book in wide_books(e):
        assert book.position.tick_lower <= 4000 < book.position.tick_upper


def test_wide_no_payback_gate_and_rejected_remint_keeps_deadline(tmp_path, monkeypatch):
    e = engine(tmp_path)
    e.run_until(T0)
    price(e, 4000, T0 + 1)
    original = e._dyn_cap
    monkeypatch.setattr(e, '_dyn_cap', lambda *a, **k: 0)
    e._check_wide_due(T0 + 86401)
    assert all(b.n_remint == 0 for b in wide_books(e))
    assert all(e._wide_trails[b.key].oor_since == T0 + 1 for b in wide_books(e))
    monkeypatch.setattr(e, '_dyn_cap', original)
    def forbidden(*a, **k):
        raise AssertionError('wide arm reached a payback estimate')
    monkeypatch.setattr(e.ledger, 'remint_cost_usd', forbidden)
    e._check_wide_due(T0 + 86402)
    assert all(b.n_remint == 1 for b in wide_books(e))


def test_risk_clock_never_opens_pending_or_reenters_idle_books(tmp_path):
    e = engine(tmp_path)
    e._check_wide_due(T0 + 86400)
    assert all(b.state == 'pending' for b in wide_books(e))
    e.run_until(T0)
    e._exit_pool(POOL, T0 + 1, 'test')
    e._check_wide_due(T0 + 2 * 86400)
    assert all(b.position is None for b in wide_books(e))
    assert not e._wide_trails


def test_wide_only_exit_cannot_trigger_slot_switch_or_change_global_exit_log(tmp_path):
    e = engine(tmp_path)
    e.run_until(T0)
    for k, b in e.ledger.books.items():
        if k.arm in LEGACY:
            e.ledger.exit(b, e.ctx[POOL], T0 + 1, *e.u_pair(POOL, T0 + 1), trigger='fixture')
    before = deepcopy(e.slot_active_history), list(e.kill_exits)
    assert e._exit_pool(POOL, T0 + 2, 'fixture') is False
    assert (e.slot_active_history, e.kill_exits) == before
    assert all(b.n_exit == 1 for b in wide_books(e))
    assert all(b.position is None for b in wide_books(e))


def test_due_remint_uses_existing_risk_guard_and_cannot_change_old_books(tmp_path):
    e = engine(tmp_path)
    e.run_until(T0)
    price(e, 4000, T0 + 1)
    before = old_projection(e)
    e.ks.trigger_exit(POOL, T0 + 86401, 'fixture', 1, 2)
    e._check_wide_due(T0 + 86401)
    assert all(b.n_remint == 0 for b in wide_books(e))
    after = old_projection(e)
    assert {k: v for k, v in after.items() if k != 'kill'} == {k: v for k, v in before.items() if k != 'kill'}


def test_metadata_does_not_change_any_calculation_and_custom_arms_stay_exact(tmp_path):
    a = engine(tmp_path / 'a', metadata=None)
    b = engine(tmp_path / 'b', metadata=iso(T0 + 100 * 86400))
    for e in (a, b):
        e.run_until(T0)
        price(e, 4000, T0 + 1)
        e._check_wide_due(T0 + 86401)
    assert a.fingerprint() == b.fingerprint()
    assert a.wide_shadow_metadata()['k6']['enabled_at'] is None
    assert b.wide_shadow_metadata()['k6']['before_enabled_at'] == 'replay_backfill'
    custom = engine(tmp_path / 'custom', arms=['primary', 'k2'])
    assert custom.arms == ['primary', 'k2'] and not custom._wide_arms
    assert custom.wide_shadow_metadata() == {} and not custom._wide_by_pool


def test_wide_rejections_do_not_enter_old_weekly_count_or_pa1(tmp_path):
    e = engine(tmp_path)
    e.run_until(T0)
    prior = pa1(e)
    for b in wide_books(e):
        b.n_rejected = 100
    rep = weekly_report(e, week_start_of(T0))
    assert rep['n_rejected'] == sum(b.n_rejected for k, b in e.ledger.books.items() if k.arm in LEGACY)
    assert rep['pa1'] == prior
    assert set(rep['arms']) == set((*LEGACY, *WIDE))
    assert set(rep['wide_shadow']) == set(WIDE)


def test_real_pool_events_clear_oor_between_checks(tmp_path):
    from lpbot.types import SwapEvent
    from lpbot.v3math import get_sqrt_ratio_at_tick
    e = engine(tmp_path, mode='disabled')
    e.run_until(T0)
    def event(tick, ts, block):
        rp = e.ctx[POOL].rp
        limit = get_sqrt_ratio_at_tick(tick)
        quote = rp._simulate(limit < rp.sqrt_price_x96, 10**35, limit)
        e._apply_event(POOL, SwapEvent(block, 0, '0x' + format(block, '064x'), quote.amount0, quote.amount1,
                                      quote.sqrt_price_x96, quote.liquidity, quote.tick, ts))
    event(4000, T0 + 1, 10)
    assert all(e._wide_trails[b.key].oor_since == T0 + 1 for b in wide_books(e))
    event(0, T0 + 86400 - 1, 11)
    assert all(e._wide_trails[b.key].oor_since is None for b in wide_books(e))
    event(4000, T0 + 86400, 12)
    e._check_wide_due(T0 + 86401)
    assert all(b.n_remint == 0 for b in wide_books(e))
    e._check_wide_due(T0 + 2 * 86400)
    assert all(b.n_remint == 1 for b in wide_books(e))


def test_generic_custom_arm_named_k6_keeps_its_explicit_policy(tmp_path):
    e = engine(tmp_path, arms=['primary'])
    st = deepcopy(e.strategy_cfg)
    st['shadow']['k6'] = {'k': 6, 'lazy_frac': .5}
    (e.cfg_dir / 'strategy.yaml').write_text(yaml.safe_dump(st))
    custom = PaperEngine(e.cfg_dir, e.source, arms=['primary', 'k6'], sigma_fallback={POOL: .01},
                         apply_static_caps=False, scales={'k1000': 1000})
    assert custom.arms == ['primary', 'k6']
    assert not custom._wide_arms and custom.wide_shadow_metadata() == {}


@pytest.mark.parametrize('mode', ['legacy', 'managed'])
@pytest.mark.parametrize('arms,expected_arm', [
    (['k6', 'k10'], None),
    (['k6', 'k2'], 'k2'),
])
def test_r2_kill_quote_fallback_ignores_wide_but_keeps_old_arm(tmp_path, monkeypatch, mode, arms, expected_arm):
    # No primary book: force the actual kill-observation fallback to choose among
    # an earlier wide book and, when present, a later pre-existing shadow book.
    e = engine(tmp_path, mode=mode, arms=arms)
    e.run_until(T0)
    assert all(b.position is not None for b in e.ledger.books.values())
    quotes, observations = [], []
    def quote(book, *args, **kwargs):
        quotes.append(book.key)
        return 123.0
    def evaluate(t, obs):
        observations.append(obs)
        return []
    monkeypatch.setattr(e.ledger, 'exit_cost_bps', quote)
    monkeypatch.setattr(e.ks, 'evaluate', evaluate)
    e._on_kill(T0 + e.kill_every)
    assert len(observations) == 1
    if expected_arm is None:
        assert quotes == []
        assert observations[0].slots[POOL].exit_cost_bps is None
    else:
        assert quotes == [BookKey('main', POOL, expected_arm, 'k1000')]
        assert observations[0].slots[POOL].exit_cost_bps == 123.0


@pytest.mark.parametrize('mode', ['legacy', 'managed', 'disabled', 'deferred'])
def test_r2_daily_check_cannot_remint_wide_after_only_five_hours_out(tmp_path, mode):
    e = engine(tmp_path, mode=mode)
    e.run_until(T0 + 19 * 3600)
    price(e, 1500, T0 + 19 * 3600)
    before = {b.key: asdict(b) for b in wide_books(e)}
    assert all(e._wide_trails[b.key].oor_since == T0 + 19 * 3600 for b in wide_books(e))
    assert e._timers['check'] == T0 + 86400
    # Deliberately enter via the scheduled daily handler, not the due-only helper:
    # legacy/disabled/deferred slots have no manager's second OOR wait guard.
    e._on_check(T0 + 86400)
    assert {b.key: asdict(b) for b in wide_books(e)} == before
    assert all(b.n_remint == 0 for b in wide_books(e))


@pytest.mark.parametrize('mode', ['legacy', 'managed'])
def test_r2_kill_clock_remints_expired_wide_before_next_daily_or_management_check(tmp_path, monkeypatch, mode):
    # The management clock is hourly so the 00:15 risk check lands strictly
    # between management checks. It cannot mask a missing risk-clock dispatch.
    e = engine(tmp_path, mode=mode, management_every=3600)
    left = T0 + 601
    deadline, risk_check = left + 86400, T0 + 86400 + 900
    e.run_until(left)
    price(e, 1500, left)
    e.run_until(deadline - 1)
    assert all(b.n_remint == 0 for b in wide_books(e))
    assert e._timers['check'] > risk_check
    if mode == 'managed':
        assert e._management.next_check['main'] > risk_check
    checked = []
    original = e._on_kill
    def on_kill(t):
        original(t)
        checked.append((t, tuple(b.n_remint for b in wide_books(e))))
    monkeypatch.setattr(e, '_on_kill', on_kill)
    # Drive the ordinary event/timer loop; never invoke _check_wide_due directly.
    e.run_until(risk_check)
    assert checked == [(risk_check, (1, 1, 1, 1))]
    receipts = [row for row in e.ledger.entries if row.key.arm in WIDE and row.kind == 'remint']
    assert len(receipts) == 4 and all(row.ts == risk_check for row in receipts)
    assert all(e._wide_trails[b.key].oor_since is None for b in wide_books(e))


def test_r3_wide_remints_without_payback_while_same_slot_old_arm_is_refused(tmp_path):
    e = engine(tmp_path)
    manager = e._management
    assert manager.active(T0, 'main')
    rules = manager.config['main']['remint']
    rules.update(payback_max_h=24, payback_window_h=48)
    # Retain an hour in range inside the real payback window, so zero fees and
    # positive divergence loss give a known negative net, not missing history.
    e.run_until(T0 + 3600)
    left = T0 + 3601
    price(e, 1500, left)
    old = [b for k, b in e.ledger.books.items() if k.arm == 'k2']
    before = {b.key: asdict(b) for b in old}
    assert len(old) == 2
    assert all(e._wide_trails[b.key].oor_since == left for b in wide_books(e))
    due = left + 86400
    manager.check_slot('main', due)
    refusals = [r for r in e.decisions if r['ts'] == due and r['key'][2] == 'k2']
    assert len(refusals) == 2
    for row in refusals:
        assert row['trigger'] == 'payback' and row['outcome'] == 'refused: payback'
        estimate = row['payback']
        assert estimate['cost_usd'] > 0 and estimate['fee_per_hour'] == 0
        assert estimate['divergence_per_hour'] > 0 and estimate['net_per_hour'] < 0
        assert estimate['hours'] is None
    assert {b.key: asdict(b) for b in old} == before
    assert all(b.n_remint == 1 for b in wide_books(e))
    receipts = [r for r in e.ledger.entries if r.ts == due and r.key.arm in WIDE and r.kind == 'remint']
    assert {r.key for r in receipts} == {b.key for b in wide_books(e)}
    acted = [r for r in e.decisions if r['ts'] == due and r['key'][2] in WIDE]
    assert len(acted) == 4
    assert all(r['trigger'] == 'management_remint' and r['payback'] is None for r in acted)
    assert rules['payback_max_h'] == 24  # The slot gate stays enabled for its old arms.
