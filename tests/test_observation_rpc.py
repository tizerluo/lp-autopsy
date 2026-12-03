from copy import deepcopy
import json
from pathlib import Path

import pytest

from lpbot.observe.process import ObservationProcess
from test_observation_process import process
from observation_fakes import KEY, POOL, REF, T0, World, Clock


def test_batch_logs_and_checkpoint_success_use_one_call_per_chain(tmp_path):
    p,world,clock,_=process(tmp_path)
    try:
        assert not p.step()['errors']
        world.calls.clear();world.log_requests.clear();clock.t=T0+60
        p.step()
        assert world.calls['get_logs']==1 and world.calls['head']==2
        assert world.calls['eth_call']==1
        assert set(world.log_requests[0]['addresses'])=={POOL,REF}
        assert world.log_requests[0]['hyper'] is False
    finally:p.close()


def test_failed_batch_falls_back_per_pool_and_freezes_only_affected_episode(tmp_path):
    second='0x'+'77'*20;clock=Clock();world=World(clock,(POOL,second))
    p,_,_,history=process(tmp_path,clock,world)
    from lpbot.observe.state import append
    from observation_fakes import scan
    history.unlink();keys=(KEY,'bsc:'+second)
    append(history,scan(T0-7200,keys));append(history,scan(T0,keys))
    try:
        p.step();world.calls.clear();world.fail.add(POOL);clock.t=T0+3600
        result=p.step()
        assert world.calls['get_logs']==4  # one failed list call, then three individual pools
        bad=next(e for e in result['episodes'] if e['pool']==KEY)
        good=next(e for e in result['episodes'] if e['pool']=='bsc:'+second)
        assert bad['accounting_stopped'] and bad['data_gap']
        assert not good['accounting_stopped'] and good['engine_now']==T0+3600
    finally:p.close()


@pytest.mark.parametrize('silent',[False,True])
def test_outside_public_window_without_archive_stops_accounting_and_survives_restart(tmp_path,silent):
    p,world,clock,history=process(tmp_path,public_history_blocks={'bsc':100})
    world.public_window=100;world.silent_clamp=silent
    try:
        initial=p.step();identity=initial['episodes'][0]['id'];before=deepcopy(p.engine(identity).fingerprint())
        world.add_swap(T0+1800,8);clock.t=T0+3600;world.log_requests.clear()
        result=p.step();episode=result['episodes'][0]
        assert episode['accounting_stopped'] and not episode['data_complete']
        assert episode['engine_now']==T0 and p.engine(identity).fingerprint()==before
        assert world.calls['hyper_get_logs']==0
        assert not world.log_requests  # Retention preflight prevents even a silently clamped query.
        assert 'data_gap' in (p.dir/'status.md').read_text()
        p.close();restored=ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=world.factory,clock=clock)
        try:
            restored._open();assert restored.status()['episodes'][0]['accounting_stopped']
            assert restored.engine(identity).fingerprint()==before
        finally:restored.close()
    finally:p.close()


def test_hyper_only_fills_the_missing_segment_and_matches_continuous_polling(tmp_path):
    baseline,bw,bc,_=process(tmp_path/'continuous',public_history_blocks={'bsc':100})
    recovered,rw,rc,_=process(tmp_path/'interrupted',public_history_blocks={'bsc':100},hyper_backfill_enabled=True)
    for world in (bw,rw):world.public_window=100
    try:
        baseline.step();recovered.step()
        for world in (bw,rw):
            world.add_swap(T0+1800,8);world.add_swap(T0+3000,-8)
        for offset in range(300,3601,300):bc.t=T0+offset;baseline.step()
        rc.t=T0+3600;rw.log_requests.clear();result=recovered.step()
        assert not result['episodes'][0]['accounting_stopped']
        archive=[r for r in rw.log_requests if r['hyper']]
        assert len(archive)==1 and archive[0]['from']==1001 and archive[0]['to']==1260
        assert result['hyper_backfill_posts']==2  # archive head plus one page; both intents are durable
        a=baseline.engine(next(iter(baseline.selection.episodes))).fingerprint()
        b=recovered.engine(next(iter(recovered.selection.episodes))).fingerprint()
        assert a==b
    finally:baseline.close();recovered.close()


def test_sparse_advance_journal_and_progress_rebuild_match_every_step_journaling(tmp_path):
    a,aw,ac,_=process(tmp_path/'dense',journal_checkpoint_seconds=1,state_seconds=60)
    b,bw,bc,_=process(tmp_path/'sparse',journal_checkpoint_seconds=300,state_seconds=60)
    try:
        a.step();b.step()
        for world in (aw,bw):world.add_swap(T0+180,8)
        for offset in range(60,241,60):
            ac.t=bc.t=T0+offset;a.step();b.step()
        identity=next(iter(b.selection.episodes));expected=a.engine(next(iter(a.selection.episodes))).fingerprint()
        assert b.engine(identity).fingerprint()==expected
        assert sum(r['kind']=='advance' for r in b.journal)<sum(r['kind']=='advance' for r in a.journal)
        assert b.engine(identity,rebuild=True).fingerprint()==expected
        assert json.loads((b.dir/'progress.json').read_text())['targets'][identity]==T0+240
        b.store.close();b.store=None;b.lock.close();b.lock=None  # Crash without a graceful checkpoint/close.
        restored=ObservationProcess(b.dir,b.cfg_dir,history_path=b.history_path,
                                    rpc_factory=lambda *a,**k:(_ for _ in ()).throw(AssertionError('restart RPC')),clock=bc)
        try:
            restored._open();assert restored.engine(identity).fingerprint()==expected
        finally:restored.close()
    finally:a.close();b.close()


@pytest.mark.parametrize('lag,blocked',[(2000,False),(2001,True)])
def test_robinhood_default_history_window_boundary_in_blocks(tmp_path,lag,blocked):
    import yaml
    from lpbot.observe.state import append
    from observation_fakes import scan
    clock=Clock();world=World(clock,chain='robinhood');world.public_window=2000;world.silent_clamp=True
    p,_,_,history=process(tmp_path,clock,world)
    chains=yaml.safe_load((p.cfg_dir/'chains.yaml').read_text());chains['robinhood']=dict(chains['bsc'])
    (p.cfg_dir/'chains.yaml').write_text(yaml.safe_dump(chains))
    history.unlink();keys=('robinhood:'+POOL,)
    append(history,scan(T0-7200,keys,chain='robinhood'));append(history,scan(T0,keys,chain='robinhood'))
    try:
        p.step();clock.t=T0+lag*10
        result=p.step()
        assert result['episodes'][0]['accounting_stopped'] is blocked
        assert world.calls['hyper_get_logs']==0
    finally:p.close()


@pytest.mark.parametrize('lag,blocked',[(5000,False),(5001,True)])
def test_bsc_default_history_window_boundary_in_blocks(tmp_path,lag,blocked):
    p,world,clock,_=process(tmp_path)
    world.public_window=5000;world.silent_clamp=True
    try:
        p.step();clock.t=T0+lag*10
        result=p.step()
        assert result['episodes'][0]['accounting_stopped'] is blocked
        assert world.calls['hyper_get_logs']==0
    finally:p.close()


def test_archive_retry_is_bounded_across_restart(tmp_path):
    p,world,clock,history=process(tmp_path,public_history_blocks={'bsc':100},hyper_backfill_enabled=True)
    world.public_window=100
    try:
        p.step();world.fail.add(POOL);clock.t=T0+3600;p.step()
        paid=world.calls['hyper_get_logs'];assert paid>0
        clock.t=T0+3660;p.step();assert world.calls['hyper_get_logs']==paid
        p.close()
        restored=ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=world.factory,clock=clock)
        try:
            clock.t=T0+3720;restored.step()
            assert world.calls['hyper_get_logs']==paid
            assert restored.status()['episodes'][0]['accounting_stopped']
        finally:restored.close()
    finally:p.close()


def test_new_episode_does_not_pay_to_fill_an_interval_with_no_active_exposure(tmp_path):
    from lpbot.observe.state import append
    from observation_fakes import scan
    p,world,clock,history=process(tmp_path,public_history_blocks={'bsc':100})
    world.public_window=100
    try:
        first=p.step()['episodes'][0]['id']
        append(history,scan(T0+3600,keys=()));append(history,scan(T0+7200,keys=()))
        for offset in range(600,7201,600):clock.t=T0+offset;p.step()
        assert p.selection.episodes[first]['retired_ts']==T0+7200
        append(history,scan(T0+14400));append(history,scan(T0+21600));clock.t=T0+21600
        result=p.step()
        assert len(result['episodes'])==2 and not result['episodes'][-1]['accounting_stopped']
        assert world.calls['hyper_get_logs']==0
        assert any(r['kind']=='source_reanchor' for r in p.journal)
    finally:p.close()
