"""Research accounting counterexamples, independent of production rule tests."""
from copy import deepcopy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import json
import sys

import pytest

SPEC=importlib.util.spec_from_file_location('ks_replay',Path(__file__).resolve().parents[1]/'scripts/ks_replay.py')
R=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(R)
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import ks_report as REPORT


@pytest.mark.parametrize('quote',[0,1])
def test_quote_factor_cannot_be_mislabelled_as_rule_profit(quote):
    # Risk price doubles in quote units while quote USD halves. Risk USD is
    # unchanged, but quote holdings lose $10; symmetric attribution retains
    # the opposing +$15 relative-price and -$25 quote-factor changes.
    first=SimpleNamespace(u0=2.,u1=1.,hodl=40.)
    last=SimpleNamespace(u0=2.,u1=.5,hodl=30.)
    book=SimpleNamespace(deposit0=10,deposit1=20)
    if quote==0:
        first.u0,first.u1=first.u1,first.u0;last.u0,last.u1=last.u1,last.u0
        book.deposit0,book.deposit1=book.deposit1,book.deposit0
    out=R.hodl_components(book,quote,first,last)
    assert out['valid'] and out['hodl']==-10
    assert out['quote_usd_factor']==-25 and out['risky_relative_price']==15


def test_variants_preserve_all_other_legacy_fields_and_future_is_after_cutoff():
    original={'kill':{'clear_hysteresis':{'since':'2026-10-22T17:30:00Z','triggers':['tvl_drop_24h']},'stock':{'drop_24h':.08}},'cooldown_after_exit_s':259200}
    saved=deepcopy(original)
    for variant in ('base','r1','r13','r123','future'):
        actual=R.research_risk(original,variant,100,200)
        stripped=deepcopy(actual)
        for k in R.NEW_KEYS:stripped['kill'].pop(k)
        assert stripped==saved and original==saved
    future=R.research_risk(original,'future',100,200)
    assert all(future['kill'][k]['since']==R.utc(200+86400) for k in R.NEW_KEYS)
    current=R.research_risk(original,'future',100,200,activation_at=201)
    assert all(current['kill'][k]['since']==R.utc(201) for k in R.NEW_KEYS)
    assert R.research_risk(original,'base',100,200)['kill']['event_calendar']['events']==[]
    assert R.research_risk(original,'r123',100,200)['kill']['event_calendar']['events'][0]['ts_utc']=='2026-10-28T20:00:00Z'


def test_live_swap_proxy_excludes_gas_reserve_and_repeated_receipts(tmp_path):
    base={'tx_hash':'tx','ts':R.E33+11*3600,'iso':'2026-10-29T07:05:00Z'}
    records=[{**base,'event':'broadcast','tx_hash':None,'bid':'intent-1','kind':'swap','spend_usd':100.2,'gas_usd_max':.2},
        {**base,'event':'sent','bid':'intent-1'},
        {**base,'event':'mined','gas_usd':.1,'status':1,'block':100,'gas_used':10},
        {**base,'event':'receipt_bound','status':1,'block':100,'gas_used':10,'gas_price':1},
        {**base,'event':'returned','returned_usd':99.7},
        {**base,'event':'returned','returned_usd':99.7,'recheck':1}]
    p=tmp_path/'audit.jsonl';p.write_text(''.join(json.dumps(r)+'\n' for r in records))
    day=REPORT.live_cost_evidence(p)[1]
    assert day['tx_count']==day['receipt_bound_count']==day['swap_cost_proxy_n']==1
    assert day['gas_usd_recorded']==.1
    assert day['swap_cost_proxy_usd']==pytest.approx(.3)


def test_report_refuses_changed_future_fingerprint_and_broken_money_bridge():
    with pytest.raises(ValueError,match='fingerprint'):
        REPORT.compare_fidelity({'fingerprint':'a'},{'fingerprint':'b'}, {})
    assert REPORT.financial_bridge({'total':5,'net':2,'hodl':3})['valid']
    assert not REPORT.financial_bridge({'total':5,'net':2,'hodl':4})['valid']


def test_actual_null_key_config_upgrade_is_visible_but_does_not_change_engine(tmp_path):
    import yaml
    from test_p1_owner_ops import runner_case,new_runner
    run=runner_case(tmp_path)
    path=run.cfg_dir/'risk.yaml';new=yaml.safe_load(path.read_text())
    old=deepcopy(new)
    for key in R.NEW_KEYS:
        new['kill'][key]['since']=None   # deployed config carries real since keys; this case is the null-key upgrade
        old['kill'].pop(key)
    path.write_text(yaml.safe_dump(old))
    run.step();before=deepcopy(run.engine.fingerprint());old_hash=run.state['cfg_hash']
    run.close();path.write_text(yaml.safe_dump(new))
    restored=new_runner(run.dir,run.cfg_dir,run.clock)
    restored.step()
    assert restored.engine.fingerprint()==before
    assert restored.state['cfg_hash']!=old_hash
    alerts=[json.loads(s) for s in (run.dir/'alerts.log').read_text().splitlines()]
    assert any(r['kind']=='config_changed' and r['old']==old_hash for r in alerts)
    assert 'soft_alert_quote_pending' not in restored.state
    restored.close()
