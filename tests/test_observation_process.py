from copy import deepcopy
import json

import pytest
import yaml

from lpbot.observe.process import ObservationProcess
from lpbot.observe.state import append
from lpbot.ops import cli
from observation_fakes import Clock, KEY, POOL, T0, World, make_cfg, scan


def process(tmp_path,clock=None,world=None,**cfg_values):
    clock=clock or Clock();world=world or World(clock)
    cfg=make_cfg(tmp_path/'cfg',**cfg_values)
    history=tmp_path/'history.jsonl'
    append(history,scan(T0-7200));append(history,scan(T0))
    p=ObservationProcess(tmp_path/'observe_state',cfg,history_path=history,rpc_factory=world.factory,clock=clock)
    return p,world,clock,history


def test_null_and_future_process_do_not_create_state_or_call_rpc(tmp_path):
    for n,since in enumerate([None,'2030-01-01T00:00:00Z']):
        cfg=make_cfg(tmp_path/f'cfg{n}',since=since)
        def forbidden(*a,**k):raise AssertionError('inactive observer touched RPC')
        p=ObservationProcess(tmp_path/f'state{n}',cfg,rpc_factory=forbidden,clock=Clock())
        assert p.step()=={'enabled':False}
        p.run(hours=.01,install_signals=False)
        assert p.report()=={'enabled':False}
        assert not p.dir.exists()
        assert cli.main(['--cfg-dir',str(cfg),'--state-dir',str(p.dir),'observe','run','--hours','0'])==0
        assert not p.dir.exists()


def test_real_snapshot_log_ledger_path_and_restart_use_journal_not_current_history(tmp_path):
    p,world,clock,history=process(tmp_path)
    try:
        initial=p.step()
        assert len(initial['episodes'])==1,initial['errors']
        assert not initial['errors']
        identity=initial['episodes'][0]['id']
        engine=p.engine(identity)
        assert len(engine.ledger.books)==6
        from lpbot.v3math import get_sqrt_ratio_at_tick,Q96
        narrow=next(book for key,book in engine.ledger.books.items() if key.arm=='ultra')
        lo,hi=narrow.position.tick_lower,narrow.position.tick_upper
        assert lo%engine.ctx[KEY].meta.tick_spacing==hi%engine.ctx[KEY].meta.tick_spacing==0
        assert (get_sqrt_ratio_at_tick(lo)/Q96)**2<=1-.0005
        assert (get_sqrt_ratio_at_tick(hi)/Q96)**2>=1+.0005
        assert set(engine._active)=={'observe'} and engine.active_pool('observe')==KEY
        assert engine.ks._peak is None and engine.ks._live_peak is None
        assert all(b['costs_usd']>0 and b['pnl_usd']==pytest.approx(-b['costs_usd'],abs=1e-9) for b in initial['episodes'][0]['books'])
        assert all(b['window']['total']==b['pnl_usd'] and b['window']['costs']==b['costs_usd'] for b in initial['episodes'][0]['books'])
        world.add_swap(T0+1800,8)
        clock.t=T0+3600
        result=p.step();books=result['episodes'][0]['books']
        assert not result['errors']
        ultra=[b for b in books if b['arm']=='ultra'];primary=[b for b in books if b['arm']=='primary']
        assert all(b['n_remint']==1 and b['costs_usd']>0 and b['fees_usd']>0 for b in ultra),result['errors']
        assert all(b['n_remint']==0 for b in primary)
        historical=p._summary(identity,start=T0,end=T0)
        assert all(b['n_remint']==0 and b['fees_usd']==0 for b in historical['books'])
        assert all(b['costs_usd']<next(x['costs_usd'] for x in books if x['arm']==b['arm'] and x['scale']==b['scale']) for b in historical['books'] if b['arm']=='ultra')
        expected=deepcopy(engine.fingerprint())
        assert p.engine(identity,rebuild=True).fingerprint()==expected
        p.close()
        history.write_text('this current file is intentionally not valid history\n')
        restored=ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=lambda *a,**k:(_ for _ in ()).throw(AssertionError('offline rebuild RPC')),clock=clock)
        try:
            restored._open()
            assert restored.engine(identity).fingerprint()==expected
        finally:restored.close()
    finally:p.close()


def test_retirement_then_reentry_is_a_fresh_episode_with_old_costs_preserved(tmp_path):
    p,world,clock,history=process(tmp_path)
    try:
        first=p.step()['episodes'][0]['id']
        append(history,scan(T0+7200,keys=()));append(history,scan(T0+14400,keys=()))
        clock.t=T0+14400
        retired=p.step()
        assert retired['episodes'][0]['retired_ts']==T0+14400,retired['errors']
        before=deepcopy(retired['episodes'][0])
        assert all(b['costs_usd']>0 for b in before['books'])
        append(history,scan(T0+21600));append(history,scan(T0+28800))
        clock.t=T0+28800
        result=p.step()
        assert len(result['episodes'])==2,result['errors']
        old=next(e for e in result['episodes'] if e['id']==first)
        new=next(e for e in result['episodes'] if e['id']!=first)
        assert old==before
        assert all(b['fees_usd']==0 and b['pnl_usd']==pytest.approx(-b['costs_usd'],abs=1e-9) for b in new['books'])
        assert {b['allocation_usd'] for b in new['books']}=={90,1000}
    finally:p.close()


def test_pull_failure_has_own_counters_and_does_not_advance_or_duplicate_money(tmp_path):
    p,world,clock,_=process(tmp_path)
    try:
        p.step();identity=next(iter(p.selection.episodes))
        before=deepcopy(p.engine(identity).fingerprint())
        world.fail.add(POOL);clock.t=T0+3600
        result=p.step()
        assert result['errors'] and p.engine(identity).fingerprint()==before
        assert all(a['kind'].startswith('observe_') for a in [json.loads(x) for x in (p.dir/'alerts.log').read_text().splitlines()])
        assert not (p.dir/'live_target.json').exists()
        errors=deepcopy(p.errors);p.close();p._open()
        assert p.errors==errors
    finally:p.close()


def test_own_state_lock_prevents_a_second_collector(tmp_path):
    p,world,clock,history=process(tmp_path)
    try:
        p.step()
        other=ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=world.factory,clock=clock)
        with pytest.raises(RuntimeError):other.step()
        other.close()
    finally:p.close()


def test_a_kill_only_exits_its_own_pool_and_portfolio_layers_are_absent(tmp_path):
    from lpbot.risk import Observations
    clock=Clock();second='0x'+'77'*20
    world=World(clock,pools=(POOL,second))
    p,_,_,history=process(tmp_path,clock,world)
    history.unlink();keys=(KEY,'bsc:'+second)
    append(history,scan(T0-7200,keys));append(history,scan(T0,keys))
    try:
        assert len(p.step()['episodes'])==2
        world.paused.add(world.metas[POOL].token0.address)
        clock.t=T0+3600;p.step()
        clock.t=T0+4500;result=p.step()
        bad=next(e for e in result['episodes'] if e['pool']==KEY)
        good=next(e for e in result['episodes'] if e['pool']!='bsc:'+POOL)
        assert all(b['state']=='idle' for b in bad['books'])
        assert all(b['state']=='open' for b in good['books'])
        assert bad['kill_log'] and not good['kill_log']
        engine=p.engine(good['id']);obs=Observations()
        obs.portfolio.equity=[(T0,1000.),(T0+4500,1.)]
        engine.ks.evaluate(T0+4500,obs)
        assert engine.ks._peak is None and not engine.ks.halted and not engine.ks.layers_active(T0+4500)
        assert engine.ks.observe_live_slot('observe',T0+4500,0.) is None
    finally:p.close()


def test_hourly_narrow_check_waits_for_grid_and_does_not_remint_in_range(tmp_path):
    p,world,clock,_=process(tmp_path)
    try:
        result=p.step();identity=result['episodes'][0]['id']
        world.add_swap(T0+1800,8)
        clock.t=T0+3590;p.step()
        assert all(book.n_remint==0 for key,book in p.engine(identity).ledger.books.items() if key.arm=='ultra')
        clock.t=T0+3660;p.step()
        assert all(book.n_remint==1 for key,book in p.engine(identity).ledger.books.items() if key.arm=='ultra')
        clock.t=T0+7200;p.step()
        assert all(book.n_remint==1 for key,book in p.engine(identity).ledger.books.items() if key.arm=='ultra')
    finally:p.close()


def test_catching_up_history_cannot_erase_a_past_retirement(tmp_path):
    p,world,clock,history=process(tmp_path)
    try:
        first=p.step()['episodes'][0]['id']
        for ts,keys in [(T0+7200,()),(T0+14400,()),(T0+21600,(KEY,)),(T0+28800,(KEY,))]:
            append(history,scan(ts,keys))
        clock.t=T0+28800
        p.step()
        assert p.selection.episodes[first]['retired_ts']==T0+14400
        result=p.step()
        assert len(result['episodes'])==2
        assert next(e for e in result['episodes'] if e['id']!=first)['entered_at']==T0+28800
    finally:p.close()


def test_factory_mismatch_retires_and_cannot_reuse_an_old_admission_id(tmp_path):
    p,world,clock,_=process(tmp_path)
    try:
        first=p.step()['episodes'][0]['id']
        world.factory_overrides[POOL]='0x'+'00'*20
        clock.t=T0+3600;p.step()
        clock.t=T0+3660;result=p.step()
        assert result['episodes'][0]['retire_reason']=='factory_mismatch'
        assert p.selection.episodes[first]['retired_ts']==T0+3600
        p.step()
        assert len(p.selection.episodes)==1 and not p.selection.admissions()
    finally:p.close()


def test_late_scan_does_not_rewind_an_already_advanced_episode(tmp_path):
    p,world,clock,history=process(tmp_path)
    try:
        identity=p.step()['episodes'][0]['id']
        clock.t=T0+28800;p.step()
        append(history,scan(T0+14400,keys=()));append(history,scan(T0+21600,keys=()))
        result=p.step()
        episode=next(e for e in result['episodes'] if e['id']==identity)
        assert not result['errors']
        assert episode['retire_qualifying_scan_ts']==T0+21600
        assert episode['retired_ts']==T0+28800
        expected=deepcopy(p.engine(identity).fingerprint())
        assert p.engine(identity,rebuild=True).fingerprint()==expected
    finally:p.close()


def test_invalid_erc20_decimals_are_rejected_before_snapshot_and_sizing(tmp_path):
    from dataclasses import replace
    p,world,clock,_=process(tmp_path)
    world.metas[POOL]=replace(world.metas[POOL],token0=replace(world.metas[POOL].token0,decimals=10**8))
    try:
        result=p.step()
        assert not result['episodes']
        assert result['errors'][KEY+':admit']==1
        assert not any(r['kind']=='admit' for r in p.journal)
    finally:p.close()


def test_later_week_report_uses_period_return_instead_of_lifetime_profit(tmp_path):
    p,world,clock,_=process(tmp_path,public_history_blocks={'bsc':None})
    try:
        p.step();world.add_swap(T0+1800,8)
        clock.t=T0+8*86400;p.step()
        value=p.report(int(clock()))
        book=next(b for b in value['episodes'][0]['books'] if b['arm']=='ultra')
        assert abs(book['pnl_usd'])>1e-8
        assert book['window']['total']==pytest.approx(0,abs=1e-9)
        assert book['window']['fees']==pytest.approx(0,abs=1e-9)
        assert book['window']['costs']==pytest.approx(0,abs=1e-9)
        assert '期间 P&L USD' in p.render(value)
    finally:p.close()


def test_ambiguous_admit_journal_write_stops_and_restarts_without_duplicate_episode(tmp_path,monkeypatch):
    import lpbot.observe.process as module
    p,world,clock,history=process(tmp_path)
    real=module.append
    def uncertain(path,value):
        real(path,value)
        if value.get('kind')=='admit':raise OSError('synthetic uncertainty after durable append')
    monkeypatch.setattr(module,'append',uncertain)
    try:
        with pytest.raises(module.ObservationJournalError):p.step()
        before=deepcopy(world.calls)
        with pytest.raises(module.ObservationJournalError):p.step()
        assert world.calls==before
    finally:p.close()
    monkeypatch.setattr(module,'append',real)
    restored=ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=world.factory,clock=clock)
    try:
        result=restored.step()
        assert len(result['episodes'])==1 and not result['errors']
        assert all(b['n_open']==1 for b in result['episodes'][0]['books'])
    finally:restored.close()
