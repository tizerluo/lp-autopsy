from copy import deepcopy
import json

import pytest
import yaml

from lpbot.observe.config import load
from lpbot.observe.selection import Selection
from lpbot.observe.state import append, read_lines
from lpbot.rotation.discovery_history import record_scan, summarize
from observation_fakes import KEY, T0, make_cfg, scan


def test_null_history_has_no_files_and_since_is_inclusive(tmp_path):
    cfg=make_cfg(tmp_path/'cfg',since=None)
    assert record_scan(tmp_path,{'ts':T0,'chains':{'bsc':{}}},cfg)==[]
    assert not (tmp_path/'discovery_history.jsonl').exists()
    settings=yaml.safe_load((cfg/'observation.yaml').read_text());settings['since']='2027-01-15T08:00:00Z'
    (cfg/'observation.yaml').write_text(yaml.safe_dump(settings))
    row={'key':KEY,'name':'TEST','dex':'uni_v3','category':['low_volatility'],'metrics':{'eff_apr':2.,'valid_sample_count':20}}
    (tmp_path/'discovery_bsc.json').write_text(json.dumps({'scan_ts':T0,'top_steady':[row],'top_wash':[row],
                                                        'eff_apr_method':'capped_legacy_sampled_k5_v1'}))
    assert record_scan(tmp_path,{'ts':T0-1,'chains':{'bsc':{}}},cfg)==[]
    records=record_scan(tmp_path,{'ts':T0,'chains':{'bsc':{}}},cfg)
    assert len(records)==1 and records[0]['success']
    assert records[0]['steady'][0]['valid_sample_count']==20
    assert record_scan(tmp_path,{'ts':T0,'chains':{'bsc':{}}},cfg)==[]
    assert len(read_lines(tmp_path/'discovery_history.jsonl'))==1


def test_success_failure_and_both_lists_count_once():
    a=scan(T0);a['wash']=deepcopy(a['steady'])
    rows=[a,scan(T0+7200,success=False),scan(T0+14400),scan(T0+21600,keys=()),scan(T0+28800)]
    actual=next(r for r in summarize(rows) if r['list']=='either')
    assert actual['appearances']==3 and actual['longest_streak']==2 and actual['streak']==1
    assert actual['first_ts']==T0 and actual['last_ts']==T0+28800


def test_partial_tail_is_quarantined_before_append(tmp_path):
    path=tmp_path/'journal.jsonl'
    append(path,{'n':1});path.write_bytes(path.read_bytes()+b'{"broken":')
    append(path,{'n':2})
    assert read_lines(path)==[{'n':1},{'n':2}]
    assert len(list(tmp_path.glob('journal.jsonl.partial-*')))==1


def test_selection_streak_samples_identity_and_chain_caps(tmp_path):
    cfg=load(make_cfg(tmp_path/'cfg',min_streak=2,max_pools_per_chain=1,max_pools_total=2))
    selector=Selection(cfg)
    key2='bsc:0x'+'77'*20
    selector.scan(scan(T0,(KEY,key2)))
    selector.scan(scan(T0+7200,success=False))
    selector.scan(scan(T0+14400,(KEY,key2)))
    candidates=selector.admissions()
    assert len(candidates)==1 and candidates[0]['pool']==KEY
    assert candidates[0]['qualified_ts']==T0+14400
    bad=Selection(cfg);bad.scan(scan(T0,samples=19));bad.scan(scan(T0+7200,samples=19))
    assert bad.admissions()==[]
    bad.scan(scan(T0+14400,suspect=True));assert bad.admissions()==[]
    assert len(selector.admissions(exclude={KEY}))==1


def test_drop_threshold_failure_and_requalification_episode_ids(tmp_path):
    selector=Selection(load(make_cfg(tmp_path/'cfg')))
    selector.scan(scan(T0));selector.scan(scan(T0+7200))
    a=selector.admissions()[0];identity=selector.episode_id(KEY,a['qualified_ts'])
    selector.episodes[identity]={'id':identity,'pool':KEY,'retired_ts':None}
    selector.scan(scan(T0+14400,keys=()));assert selector.retirements()==[]
    selector.scan(scan(T0+21600,keys=()));assert selector.retirements()==[(identity,T0+21600,'dropped')]
    selector.scan(scan(T0+28800,success=False))
    assert selector.retirements()==[(identity,T0+21600,'dropped')]
    selector.episodes[identity]['retired_ts']=T0+21600
    selector.scan(scan(T0+36000));selector.scan(scan(T0+43200))
    assert selector.episode_id(KEY,selector.admissions()[0]['qualified_ts'])!=identity


def test_duplicate_scan_is_idempotent_but_conflict_and_time_reversal_fail(tmp_path):
    selector=Selection(load(make_cfg(tmp_path/'cfg')))
    first=scan(T0);assert selector.scan(first)
    assert not selector.scan(deepcopy(first))
    with pytest.raises(ValueError):selector.scan(scan(T0,keys=()))
    with pytest.raises(ValueError):selector.scan(scan(T0-1))


def test_default_twelve_successful_records_and_both_chain_limits(tmp_path):
    cfg=load(make_cfg(tmp_path/'cfg',min_streak=12,max_pools_per_chain=6,max_pools_total=12))
    selector=Selection(cfg)
    keys={chain:[chain+':0x'+format(1000+n,'040x') for n in range(7)] for chain in ('bsc','robinhood')}
    for n in range(12):
        for chain in keys:
            selector.scan(scan(T0+n*7200,keys[chain],chain=chain))
        if n<11:assert not selector.admissions()
    chosen=selector.admissions()
    assert len(chosen)==12
    assert all(sum(c['pool'].startswith(chain+':') for c in chosen)==6 for chain in keys)
    assert all(c['qualified_ts']==T0+11*7200 for c in chosen)
