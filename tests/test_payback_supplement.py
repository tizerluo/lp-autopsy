"""Supplement provenance, independent probe isolation and no future USD reads."""
from copy import deepcopy
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location('payback_supplement', Path(__file__).parents[1] / 'scripts/payback_supplement.py')
supplement = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(supplement)


def test_hourly_grid_keeps_real_cutoff_exact24h_and_midnight():
    cutoff = 1794382730
    values = supplement.hypothesis_times(cutoff)
    assert values[0] == cutoff and values[-1] == 1794441600
    assert 1794406841 in values
    assert len(values) == 19 and len(set(values)) == 19
    assert [v for v in values if v % 3600 == 0] == list(range(1794384000, 1794441601, 3600))


def test_frozen_usd_source_never_reads_later_database_rows():
    class Source:
        def __init__(self): self.calls = []
        def usd(self, chain, token, ts):
            self.calls.append(ts)
            return ts / 100
    source = Source()
    frozen = supplement.FrozenUSDSource(source, 100)
    assert frozen.usd('bsc', 'token', 80) == .8
    assert frozen.usd('bsc', 'token', 1000) == 1
    assert source.calls == [80, 100]
    with pytest.raises(RuntimeError, match='future market'):
        frozen.events_until('pool', 101)


def test_position_divergence_ignores_gas_only_difference_and_keeps_exact_bounds():
    key = ['main', 'pool', 'primary', 'dust']
    history = [{'ts': 0, 'slot': 'main', 'pool': 'pool'}]
    original = [[0, key, 'open', {'tick_lower': -10, 'tick_upper': 10, 'liquidity': 9}],
                [20, key, 'remint', {'tick_lower': -10, 'tick_upper': 10, 'liquidity': 9, 'gas_usd': .1}],
                [30, key, 'remint', {'tick_lower': 10, 'tick_upper': 30, 'liquidity': 8}]]
    candidate = deepcopy(original[:2])
    candidate[1][3]['gas_usd'] = .05
    found = supplement.first_position_divergence(original, history, candidate, history, 'dust', 5)
    assert found['ts'] == 30
    assert found['baseline']['position']['tick_lower'] == 10
    assert found['candidate']['position']['tick_lower'] == -10


def test_independent_real_execute_probe_keeps_real_end_and_market_unchanged(tmp_path, monkeypatch):
    from lpbot.ops import runner as module
    from lpbot.paper.management import BookTrail, PositionManagement
    from test_p1_management import managed_engine, move
    from test_c100_mint_exit_cap import T0, iso
    engine = managed_engine(tmp_path / 'case', rules={'remint_fallback_since': iso(T0),
        'remint': {'payback_max_h': 24, 'oor_wait_s': 0}}, scales={'k1000': 1000, 'dust': 90})
    engine.run_until(T0 + 7200)
    pool = engine._active['main']
    book = engine._book('main', pool, 'primary', 'dust')
    engine.ledger.accrue(book, 100 * 10 ** 18, 0, *engine.u_pair(pool, engine.now))
    engine._management.observe(book, engine.ctx[pool], engine.now, engine.u_pair(pool, engine.now), sample=True)
    move(engine, 1000, T0 + 7201)
    engine.now = T0 + 26 * 3600
    engine._management.observe(book, engine.ctx[pool], engine.now, engine.u_pair(pool, engine.now), sample=True)
    before = supplement.H.encoded(engine.fingerprint())
    for owner, name in ((module, 'PaperEngine'), (PositionManagement, '_decision'),
                        (BookTrail, 'statistics'), (BookTrail, 'in_range_statistics')):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    ref = {'trace': None, 'phase': 'unit', 'started': 0., 'progress': 0.}
    supplement.install_tracing(module, ref)
    directory = tmp_path / 'trace'; directory.mkdir()
    trace = supplement.CheckTrace(directory, engine.now)
    try:
        one = supplement.independent_probe(engine, engine.now + 3600, trace, ref)
        two = supplement.independent_probe(engine, engine.now + 7200, trace, ref)
    finally:
        trace.close()
    assert supplement.H.encoded(engine.fingerprint()) == before
    assert one['before']['position_id'] == two['before']['position_id'] == book.pos_id
    assert one['receipts'][-1]['payback']['window'] == 'in_range_fallback'
    assert one['receipts'][-1]['outcome'] == two['receipts'][-1]['outcome'] == 'remint'
    assert one['future_fee_usd'] == two['future_fee_usd'] == 0
    assert one['physical_market_unchanged'] and two['physical_market_unchanged']
    assert one['after']['position_id'] != one['before']['position_id']


def test_fallback_groups_are_actual_adjacent_checks_and_preserve_reasons():
    def point(ts, window, hours, reason, position='old'):
        return {'ts': ts, 'iso': str(ts), 'before': {'position_id': position},
                'receipts': [{'payback': {'window': window, 'hours': hours}, 'refusal_detail': reason}]}
    rows = [point(100,'wall',30,'payback_above_maximum'),
            point(400,'in_range_fallback',None,'nonpositive_net_fee_rate'),
            point(700,'in_range_fallback',40,'payback_above_maximum'),
            point(1000,'wall',30,'payback_above_maximum'),
            point(1300,'in_range_fallback',20,'payback_gate_passed')]
    groups = supplement.fallback_groups(rows)
    assert [(r['first_check'],r['last_check'],r['checks']) for r in groups] == [(400,700,2),(1300,1300,1)]
    assert groups[0]['hours_unavailable'] == 1
    assert groups[0]['hours_min'] == groups[0]['hours_max'] == 40
    assert groups[0]['reasons'] == {'nonpositive_net_fee_rate':1,'payback_above_maximum':1}
