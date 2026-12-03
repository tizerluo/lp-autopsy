"""KS gas prose follows the saved replay policy and charges, including older payloads."""
from copy import deepcopy
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from lpbot import config
from lpbot.paper.ledger import BookKey, Ledger
from test_c100_mint_exit_cap import AT, POOL, T0, engine
from test_ks_replay import R, REPORT


def real_replay(tmp_path, *, since=AT, cutoff=AT, chain='bsc', remint=False):
    seed, _, original=engine(tmp_path, fee=500, liquidity=200000, state='pending')
    pool=chain+':'+original.meta.address
    ctx=replace(original,key=pool,meta=replace(original.meta,chain=chain))
    ledger=Ledger(slippage_cap_bps=1000,gas_since=since,gas_usd_by_chain={'bsc':.05})
    book=ledger.add_book(BookKey('main',pool,'primary','k1000'),1000)
    prices=seed.u_pair(POOL,cutoff)
    opened=ledger.open_wallet(book,ctx,T0 if remint else cutoff,-200,200,*prices,capital=1000)
    assert opened.kind=='open' and opened.data['swap_cost_usd']>0
    if remint:
        book.fees_usd=7.25
        assert ledger.deploy(book,ctx,cutoff,-200,200,*prices).kind=='remint'
    eng=SimpleNamespace(ledger=ledger,ctx={pool:ctx},now=cutoff)
    return eng,{'ledger':[asdict(e) for e in ledger.entries],'gas_policy':R.gas_policy_metadata(eng),
                'fees_usd':book.fees_usd,'swap_cost_usd':book.swap_cost}


@pytest.mark.parametrize('since,cutoff,chain,expected',[
    (AT,AT-1,'bsc',.10),(AT,AT,'bsc',.05),(AT,AT,'robinhood',.10),(None,AT,'bsc',.10),
])
def test_saved_actual_ledger_policy_and_gas_prose(tmp_path,since,cutoff,chain,expected):
    _,payload=real_replay(tmp_path,since=since,cutoff=cutoff,chain=chain)
    before=deepcopy(payload)
    evidence=REPORT.gas_evidence(payload)
    policy=evidence['policy'];charges=evidence['recorded_charges_by_chain'][chain]
    assert policy['schema']=='ks-gas-policy-v1' and policy['source']=='replayed_ledger'
    assert policy['schedule_metadata_available'] and policy['cutoff_lookup']=='gas_for'
    assert policy['base_gas_usd']==.10 and policy['gas_since']==since
    assert policy['gas_usd_by_chain']=={'bsc':.05}
    assert policy['cutoff_ts']==cutoff and policy['cutoff_gas_usd_by_chain']=={chain:expected}
    assert charges=={'entries':1,'total_usd':expected,'per_action_usd':[expected]}
    assert f'{chain}=${expected:.12g}' in evidence['note']
    assert '含影子账本' in evidence['note'] and '真钱 audit gas 单列且不重复扣' in evidence['note']
    if since is None:assert 'gas_since=null（分链表未生效）' in evidence['note']
    else:assert R.utc(since)+'（含该时刻）' in evidence['note']
    assert payload==before  # Reporting does not alter swap fees or actual financial records.


def test_saved_policy_is_not_replaced_by_current_config_or_changed_ledger(tmp_path,monkeypatch):
    eng,payload=real_replay(tmp_path,remint=True)
    before=deepcopy(payload)
    eng.ledger.gas_since=T0-1;eng.ledger.gas_usd=9;eng.ledger.gas_usd_by_chain['bsc']=8
    monkeypatch.setattr(config,'load',lambda *args,**kwargs:pytest.fail('report read current config'))
    evidence=REPORT.gas_evidence(payload)
    charges=evidence['recorded_charges_by_chain']['bsc']
    assert evidence['policy']['gas_since']==AT and evidence['policy']['gas_usd_by_chain']=={'bsc':.05}
    assert charges['entries']==2 and charges['total_usd']==pytest.approx(.15)
    assert charges['per_action_usd']==[.05,.10] and '合计$0.15' in evidence['note']
    assert payload['fees_usd']==7.25 and payload['swap_cost_usd']>0 and payload==before


def test_old_payload_reports_unknown_since_and_actual_charges_without_guessing(tmp_path):
    _,payload=real_replay(tmp_path,remint=True)
    payload.pop('gas_policy')
    payload['ledger'].append({'kind':'switch','key':['main',POOL,'primary','k1000'],
                              'data':{'costs':{'k1000':.70}}})
    evidence=REPORT.gas_evidence(payload)
    assert evidence['policy'] is None
    assert 'base/since/分链策略未知' in evidence['note']
    assert '不从当前配置补推' in evidence['note']
    assert evidence['recorded_charges_by_chain']['bsc']['total_usd']==pytest.approx(.15)
    assert evidence['entries_without_gas_usd']=={'switch':1}
    assert '换池总成本中的 gas 未另拆分' in evidence['note']
    assert 'unchanged' not in evidence['note'] and '0.10/logical' not in evidence['note']


def test_legacy_ledger_metadata_keeps_unknown_schedule_and_known_scalar():
    ledger=SimpleNamespace(gas_usd=.12)
    ctx=SimpleNamespace(meta=SimpleNamespace(chain='bsc'))
    eng=SimpleNamespace(ledger=ledger,ctx={'pool':ctx},now=AT)
    policy=R.gas_policy_metadata(eng)
    assert not policy['schedule_metadata_available'] and policy['cutoff_lookup']=='legacy_ledger_gas_usd'
    assert policy['cutoff_gas_usd_by_chain']=={'bsc':.12}
    note=REPORT.gas_evidence({'ledger':[],'gas_policy':policy})['note']
    assert 'base=$0.12' in note and 'since/分链策略元数据未知' in note
    assert '无显式 gas_usd 账本动作记录' in note


def report_replay(name,policy=None):
    scales={key:1000 for key in ('k1000','dust','ks1000','ks90')}
    first={'ts':R.E33_START,'equity':1000.,'hodl':1000.,'fees':0.,'swap_cost':0.,'gas':0.,'kill_cost':0.}
    last={**first,'ts':R.E33_END,'equity':1007.,'hodl':1005.,'fees':3.,'swap_cost':.8,'gas':.2}
    values={'window':{'equity_a':1000.,'net':2.,'total':7.,'hodl':5.,'fees':3.,'costs':1.},
            'switch_cost_usd':0.,'segments':[{'hodl_components':{
                'valid':True,'quote_usd_factor':2.,'risky_relative_price':3.}}]}
    payload={'variant':name,'start_ts':R.E33_START,'now':R.E33_END,'n_events':1,'fingerprint':'same',
        'code_sha256':{},'seconds':0.,'active_history':[],'kill_log':[],'cooldowns':{},'replay_health':{},
        'halted':False,'config_diff':{},'fair_scale_note':None,'ledger':[],'entry_blocks':[],
        'trace':[],'scales':scales,'source':{},'activation_at':R.E33_END+86400,
        'slots':{slot:{'switch_count':0,'switches':[],
            'scales':{scale:deepcopy(values) for scale in scales}} for slot in ('main','stock')},
        'books':{'|'.join(('stock',R.GOOGL,'primary',scale)):{'marks':[first,last]}
                 for scale in ('ks1000','ks90')}}
    if policy is not None:payload['gas_policy']=deepcopy(policy)
    return payload


def test_build_and_markdown_keep_fees_and_use_each_saved_replay_policy(tmp_path):
    _,saved=real_replay(tmp_path,cutoff=R.E33_END)
    results={name:report_replay(name,saved['gas_policy']) for name in R.ORDER}
    results['base'].pop('gas_policy')  # An old artifact may be compared with newly saved ones.
    before=deepcopy(results)
    audit=tmp_path/'empty-audit.jsonl';audit.write_text('')
    report=REPORT.build(results,report_replay('legacy'),report_replay('future'),{'event_summaries':[]},audit)
    markdown=REPORT.render(report)
    assert set(report['gas_evidence'])=={*R.ORDER,'legacy','future'}
    assert report['gas_evidence']['base']['policy'] is None
    assert report['gas_evidence']['r1']['policy']==saved['gas_policy']
    assert 'base：旧重放缺少 gas 策略元数据' in markdown
    assert 'r1：重放 Ledger base=$0.1' in markdown and 'gas_for：bsc=$0.05' in markdown
    assert 'paper gas0.10/logical' not in '\n'.join(report['limits'])
    assert '沿用当前纸面gas' not in markdown
    assert report['variants']['r1']['slots']['main']['scales']['k1000']['window']['fees']==3.
    assert results==before
    report.pop('gas_evidence')
    old_markdown=REPORT.render(report)
    assert 'r1：旧重放缺少 gas 策略元数据' in old_markdown
