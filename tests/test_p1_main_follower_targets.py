import pytest

from lpbot.live.follower import LiveFollower, decide
from lpbot.ops.runner import PaperRunner
from test_p1_management import managed_engine,primary
from test_c100_mint_exit_cap import T0,iso


def target(engine):
    run=object.__new__(PaperRunner);run.engine=engine;run.clock=lambda:engine.now
    return run.live_target()


@pytest.mark.parametrize('cause',['usd_stop','slot_line'])
def test_actual_management_exits_generate_supported_follower_targets_and_dispatch(tmp_path,cause):
    eng=managed_engine(tmp_path,scales={'k1000':1000,'dust':90},rules={
        'slots':{'main':{'since':iso(T0)}},'usd_stop':{'enabled':cause=='usd_stop','confirm_checks':1},
        'slot_ledger_line':{'enabled':cause=='slot_line'}})
    eng.run_until(T0);initial=target(eng)
    current={'token_id':7,'pool':initial['pool'],'tick_lower':initial['tick_lower'],'tick_upper':initial['tick_upper']}
    if cause=='usd_stop':primary(eng).gas+=150
    else:eng._slot_off['main']=-250
    eng.run_until(T0+300);out=target(eng)
    assert out['kind']=='exit' and out['flat']
    assert any(e.kind=='exit' and e.data['trigger']==cause and e.key.scale=='dust' for e in eng.ledger.entries)
    action,_=decide(out,current,eng.now,0);assert action=='exit'
    follower=object.__new__(LiveFollower);seen=[]
    follower.exit=lambda meta,token,kill:seen.append((token,kill)) or []
    meta=eng.ctx[initial['pool']].meta
    assert follower._execute(action,meta,out,current)==([],{})
    assert seen==[(7,True)]
    if cause=='slot_line':
        eng.resume_slot('main');eng.run_until(T0+600)
        reopened=target(eng)
        assert reopened['kind']=='reenter' and not reopened['flat']
        assert decide(reopened,{},eng.now,0)[0]=='open'
        follower.open_at=lambda *a:([],8);follower.clock=lambda:eng.now
        _,record=follower._execute('open',meta,reopened,{})
        assert record['target_id']==reopened['id'] and record['token_id']==8
