"""Review money-path counterexamples: empty overlap revisions and independent log-source watermarks."""
from copy import deepcopy
import json

import pytest

from lpbot.chain.rpc import Rpc
from lpbot.chain.secrets import SecretUrl
from lpbot.feeds import logs_fallback
from lpbot.observe.process import ObservationProcess
from observation_fakes import FakeRpc, KEY, POOL, REF, T0
from test_observation_process import process


def test_first_swap_in_previously_empty_overlap_rebuilds_hourly_decisions_and_outputs(tmp_path):
    p, world, clock, history = process(tmp_path, lag_seconds=60)
    try:
        p.step(); clock.t = T0+60; p.step()
        identity = next(iter(p.selection.episodes))
        clock.t = T0+3660; before = p.step()
        assert p.store.count_logs('bsc', POOL) == 0
        assert all(b['n_remint'] == 0 for b in before['episodes'][0]['books'])
        weekly_path = next((p.dir/'weekly').glob('*.json'))
        # The block used to contain NO logs for this pool; no old row/hash can signal its revision.
        world.add_swap(T0+3500, 8)
        clock.t = T0+3720; live = p.step()
        assert p.pollers['bsc'].reorgs == 1
        ultra = [b for b in live['episodes'][0]['books'] if b['arm'] == 'ultra']
        assert all(b['n_remint'] == 1 for b in ultra)
        assert next(b['costs_usd'] for b in ultra if b['scale'] == 'usd1000') == pytest.approx(.6587796210838632)
        expected = deepcopy(p.engine(identity).fingerprint())
        assert p.engine(identity, rebuild=True).fingerprint() == expected
        assert json.loads((p.dir/'status.json').read_text())['episodes'] == live['episodes']
        week = json.loads(weekly_path.read_text())
        assert all(b['n_remint'] == 1 for b in week['episodes'][0]['books'] if b['arm'] == 'ultra')
        p.close()
        def forbidden(*a, **k): raise AssertionError('restart must not need RPC')
        restored = ObservationProcess(p.dir, p.cfg_dir, history_path=history, rpc_factory=forbidden, clock=clock)
        try:
            restored._open()
            assert restored.engine(identity).fingerprint() == expected
            assert restored.status()['episodes'] == live['episodes']
        finally:
            restored.close()
    finally:
        p.close()


def split_transport(p, world, monkeypatch):
    """Keep primary head/state on FakeRpc, exercise the REAL dedicated _LogsRpc on another endpoint."""
    watermark = {'public': None, 'archive': None, 'fail_head': False}
    posts = []
    private_url = 'https://archive.invalid/TEST_ONLY'
    def factory(chain, use_hyperrpc=False):
        rpc, fake = Rpc(chain, use_hyperrpc=False), FakeRpc(world)
        rpc._hyper = SecretUrl(private_url)
        rpc.head, rpc.eth_call, rpc.call = fake.head, fake.eth_call, fake.call
        return rpc
    def post(url, payload, *, timeout, retries):
        assert timeout == 10 and retries == 1
        archive = url == private_url
        assert archive or url == Rpc('bsc',False).cfg.logs_rpc
        posts.append((url, deepcopy(payload)))
        source_head = watermark['archive' if archive else 'public']
        source_head = world.state(REF).block if source_head is None else source_head
        if payload['method'] == 'eth_blockNumber':
            if watermark['fail_head'] and not archive: raise OSError('synthetic source head failure')
            return {'result': hex(source_head)}
        assert payload['method'] == 'eth_getLogs'
        args = payload['params'][0]
        first, last = int(args['fromBlock'],16), int(args['toBlock'],16)
        # An unsafe toBlock would silently return only the available prefix, as in the original counterexample.
        rows = FakeRpc(world).get_logs(first,last,args['address'],hyper=archive)
        if not archive and world.public_window is not None:
            rows = [r for r in rows if int(r['blockNumber'],16) >= source_head-world.public_window+1]
        return {'result': [r for r in rows if int(r['blockNumber'],16) <= source_head]}
    p.rpc_factory = factory
    monkeypatch.setattr(logs_fallback,'_post',post)
    return watermark, posts


@pytest.mark.parametrize('archive_enabled',[False,True])
def test_logs_own_head_bounds_cursor_and_lag_gap_survives_restart_until_catchup(tmp_path, monkeypatch, archive_enabled):
    p, world, clock, history = process(tmp_path,lag_seconds=60,hyper_backfill_enabled=archive_enabled)
    watermark, posts = split_transport(p,world,monkeypatch)
    try:
        p.step(); clock.t = T0+60; p.step()
        identity = next(iter(p.selection.episodes))
        before = deepcopy(p.engine(identity).fingerprint())
        world.add_swap(T0+2500,8)  # block1250, between public1200 and primary1366
        watermark['public'] = 1200
        clock.t = T0+3660; result = p.step()
        assert p._rpc('bsc').head() == 1366
        assert all(p.store.cursor('bsc',pool) == 1200 for pool in (POOL,REF))
        episode = result['episodes'][0]
        assert episode['accounting_stopped'] and not episode['data_complete']
        assert p.engine(identity).fingerprint() == before
        assert p.store.count_logs('bsc',POOL) == 0 and result['hyper_backfill_posts'] == 0
        public_logs = [v['params'][0] for _,v in posts if v['method']=='eth_getLogs']
        assert max(int(v['toBlock'],16) for v in public_logs) == 1200
        p.close()
        restored = ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=p.rpc_factory,clock=clock)
        try:
            restored._open()
            assert restored.status()['episodes'][0]['accounting_stopped']
            assert restored.engine(identity).fingerprint() == before
            watermark['public'] = None
            clock.t = T0+3720; recovered = restored.step()
            episode = recovered['episodes'][0]
            assert not episode['data_gap'] and episode['data_complete']
            assert restored.store.cursor('bsc',POOL) == 1372
            assert restored.store.count_logs('bsc',POOL) == 1
            assert restored.engine(identity).ctx[KEY].rp.tick == world.state(POOL).tick == 8
            assert all(b['n_remint']==1 for b in episode['books'] if b['arm']=='ultra')
            expected = deepcopy(restored.engine(identity).fingerprint())
            assert restored.engine(identity,rebuild=True).fingerprint() == expected
        finally:
            restored.close()
    finally:
        p.close()


@pytest.mark.parametrize('head_error',[False,True,'primary_also_behind'])
def test_log_source_head_regression_or_failure_freezes_accounting_without_cursor_leap(tmp_path,monkeypatch,head_error):
    p, world, clock, _ = process(tmp_path)
    watermark, posts = split_transport(p,world,monkeypatch)
    try:
        p.step(); clock.t = T0+3600; p.step()
        identity = next(iter(p.selection.episodes))
        before = deepcopy(p.engine(identity).fingerprint())
        watermark['public'] = 1200
        watermark['fail_head'] = head_error is True
        if head_error == 'primary_also_behind':
            p._rpc('bsc').head = lambda: 1190
        posts.clear(); clock.t = T0+3660; result = p.step()
        assert result['episodes'][0]['accounting_stopped']
        assert p.store.cursor('bsc',POOL) == 1360
        assert p.engine(identity).fingerprint() == before
        assert not any(v['method']=='eth_getLogs' for _,v in posts)
    finally:
        p.close()


def test_archive_head_cannot_certify_a_truncated_missing_segment(tmp_path,monkeypatch):
    p, world, clock, _ = process(tmp_path,public_history_blocks={'bsc':100},hyper_backfill_enabled=True)
    watermark, posts = split_transport(p,world,monkeypatch)
    try:
        p.step(); world.add_swap(T0+1800,8)
        watermark['archive'] = 1100
        clock.t = T0+3600; result = p.step()
        assert result['episodes'][0]['accounting_stopped']
        assert p.store.cursor('bsc',POOL) == 1000
        paid = [v for url,v in posts if url.startswith('https://archive.invalid/')]
        assert paid and all(v['method']=='eth_blockNumber' for v in paid)
        assert result['hyper_backfill_posts'] == len(paid)
        watermark['archive'] = None
        clock.t = T0+7200; result = p.step()
        assert not result['episodes'][0]['accounting_stopped']
        assert p.store.count_logs('bsc',POOL) == 1
    finally:
        p.close()


@pytest.mark.parametrize('archive_enabled',[False,True])
def test_public_retention_floor_uses_its_own_ahead_head_not_primary_head(tmp_path,monkeypatch,archive_enabled):
    p, world, clock, _ = process(tmp_path,public_history_blocks={'bsc':100},hyper_backfill_enabled=archive_enabled)
    watermark, posts = split_transport(p,world,monkeypatch)
    try:
        p.step(); world.add_swap(T0+3000,8)
        world.public_window, world.silent_clamp = 100, True
        watermark['public'] = 1500  # primary1366 is wholly outside public source's retained1401..1500
        posts.clear(); clock.t = T0+3660; result = p.step()
        assert result['episodes'][0]['accounting_stopped'] is not archive_enabled
        assert p.store.cursor('bsc',POOL) == (1366 if archive_enabled else 1000)
        assert p.store.count_logs('bsc',POOL) == int(archive_enabled)
        assert not any(url==p._rpc('bsc').cfg.logs_rpc and v['method']=='eth_getLogs' for url,v in posts)
        if archive_enabled:
            archive_ranges = [v['params'][0] for url,v in posts if url.startswith('https://archive.invalid/') and v['method']=='eth_getLogs']
            assert all(int(v['fromBlock'],16)==1001 and int(v['toBlock'],16)==1366 for v in archive_ranges)
    finally:
        p.close()
