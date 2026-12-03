from copy import deepcopy
from dataclasses import replace
import hashlib
import json

import pytest
import yaml

from lpbot.observe import config
from lpbot.observe.process import ObservationProcess
from observation_fakes import KEY, POOL, T0
from test_observation_process import process

WIDTHS = {'ultra':.0005,'ultra01':.0001}


def set_widths(p, widths=None, legacy=None):
    path = p.cfg_dir/'observation.yaml'
    values = yaml.safe_load(path.read_text())
    values.pop('narrow_half_widths',None)
    if widths is not None: values['narrow_half_widths'] = widths
    if legacy is not None: values['narrow_half_width'] = legacy
    path.write_text(yaml.safe_dump(values))
    p.cfg = config.load(p.cfg_dir)


@pytest.mark.parametrize('spacing,fee,wide,tight',[(1,100,[-6,5],[-2,1]),(10,500,[-10,10],[-10,10]),(60,3000,[-60,60],[-60,60])])
def test_three_arms_round_outwards_and_keep_identical_ranges_as_separate_books(tmp_path,spacing,fee,wide,tight):
    p, world, _, _ = process(tmp_path)
    world.metas[POOL] = replace(world.metas[POOL],tick_spacing=spacing,fee=fee)
    try:
        result = p.step(); assert not result['errors']
        books = result['episodes'][0]['books']
        assert len(books) == 6
        for arm, bounds in [('ultra',wide),('ultra01',tight)]:
            subset = [b for b in books if b['arm']==arm]
            assert len(subset)==2 and all(b['range']==bounds and b['costs_usd']>0 for b in subset)
        narrow = [b for b in books if b['arm']=='ultra01']
        assert all((b['same_range_as']=='ultra') == (spacing>1) for b in narrow)
        assert ('取整后与 ultra 相同' in p.render(result)) == (spacing>1)
        assert len(p.report(T0)['episodes'][0]['books'])==6
        identity = result['episodes'][0]['id']
        assert p._packet(identity)['half_widths']==WIDTHS
        frozen = json.loads((p._episode_folder(identity)/'config/observation.yaml').read_text())
        assert frozen['narrow_half_widths']==WIDTHS
    finally:p.close()


def test_each_narrow_arm_has_its_own_hourly_decisions_and_costs(tmp_path):
    p, world, clock, _ = process(tmp_path)
    try:
        identity = p.step()['episodes'][0]['id']
        world.add_swap(T0+1800,3)
        clock.t=T0+3540; p.step()
        assert all(b.n_remint==0 for b in p.engine(identity).ledger.books.values())
        clock.t=T0+3600; first=p.step()['episodes'][0]['books']
        assert all(b['n_remint']==(b['arm']=='ultra01') for b in first)
        world.add_swap(T0+3700,8)
        clock.t=T0+7140; p.step()
        clock.t=T0+7200; second=p.step()['episodes'][0]['books']
        for book in second:
            assert book['n_remint']=={'primary':0,'ultra':1,'ultra01':2}[book['arm']]
            old=next(b for b in first if (b['arm'],b['scale'])==(book['arm'],book['scale']))
            if book['arm']!='primary': assert book['costs_usd']>old['costs_usd']
        expected=deepcopy(p.engine(identity).fingerprint())
        assert p.engine(identity,rebuild=True).fingerprint()==expected
    finally:p.close()


@pytest.mark.parametrize('widths',[{}, {'primary':.0001}, {'bad/name':.0001}, {'a':.0001,'b':.0001},
                                  {'a':0}, {'a':1}, {'a':True}, {'a':float('nan')}, {'a':float('inf')}])
def test_invalid_narrow_configuration_is_rejected(tmp_path,widths):
    p, _, _, _ = process(tmp_path)
    with pytest.raises(ValueError):set_widths(p,widths)


def test_settings_only_state_upgrades_without_reset_or_new_directory(tmp_path):
    p, world, clock, history=process(tmp_path)
    set_widths(p,legacy=.0005)
    p._open(); prefix=(p.dir/'journal.jsonl').read_bytes(); ino=(p.dir/'lpbot.sqlite').stat().st_ino
    assert not p.selection.episodes
    p.close(); set_widths(p,WIDTHS)
    restored=ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=world.factory,clock=clock)
    try:
        result=restored.step()
        assert (p.dir/'lpbot.sqlite').stat().st_ino==ino
        assert (p.dir/'journal.jsonl').read_bytes().startswith(prefix)
        assert sum(v['kind']=='settings' for v in restored.journal)==2
        assert len(result['episodes'][0]['books'])==6
    finally:restored.close()


def test_legacy_genesis_is_frozen_when_current_settings_add_more_arms(tmp_path):
    p, world, clock, history=process(tmp_path)
    set_widths(p,legacy=.0005)
    try:
        identity=p.step()['episodes'][0]['id']
        assert p.engine(identity).arms==['primary','ultra']
        expected=deepcopy(p.engine(identity).fingerprint()); p.close()
        # Recreate the exact old packet shape and matching journal dependency in this private fixture.
        genesis=p._episode_folder(identity)/'genesis.json'; packet=json.loads(genesis.read_text())
        packet['half_width']=packet.pop('half_widths')['ultra']
        genesis.write_text(json.dumps(packet))
        digest=hashlib.sha256(genesis.read_bytes()).hexdigest()
        rows=[json.loads(line) for line in (p.dir/'journal.jsonl').read_text().splitlines()]
        for row in rows:
            if row['kind']=='admit':row['genesis_sha256']=digest
        (p.dir/'journal.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in rows))
        (p._episode_folder(identity)/'config/observation.yaml').unlink()
        set_widths(p,WIDTHS)
        restored=ObservationProcess(p.dir,p.cfg_dir,history_path=history,rpc_factory=world.factory,clock=clock)
        try:
            restored._open()
            assert restored.engine(identity).arms==['primary','ultra']
            assert restored.engine(identity).fingerprint()==expected
            assert 'half_widths' not in restored._packet(identity)
        finally:restored.close()
    finally:p.close()


def test_extra_arm_does_not_add_rpc_calls_or_change_existing_books(tmp_path):
    a, aw, ac, _=process(tmp_path/'legacy');set_widths(a,legacy=.0005)
    b, bw, bc, _=process(tmp_path/'multi')
    try:
        for offset in (0,60,3600,3660):
            ac.t=bc.t=T0+offset
            ar,br=a.step(),b.step()
            assert not ar['errors'] and not br['errors']
            assert aw.calls==bw.calls
            old=ar['episodes'][0]['books'];new=[book for book in br['episodes'][0]['books'] if book['arm']!='ultra01']
            assert old==new
        assert aw.calls['head']>0 and aw.calls['get_logs']>0
    finally:a.close();b.close()
