from copy import deepcopy
from dataclasses import asdict

import pytest

from lpbot.paper.management import config_for_slot
from test_p1_slot_enable import scenario, json_bytes, live_target, main_view
from test_c100_mint_exit_cap import iso
from test_wp6_paper import T0, DAY


def rules(since):
    return {'since':iso(T0),'slots':{'stock':{'enabled':False},'main':{
        'enabled':True,'since':iso(since),'remint':{'oor_wait_s':7200,'payback_max_h':24}}}}


def test_delayed_main_is_byte_identical_until_boundary_then_adopts_current_equity(tmp_path):
    at=T0+DAY+123  # deliberately not on the five-minute grid
    old=scenario(tmp_path/'old',{'since':iso(T0),'slots':{'main':{'enabled':False},'stock':{'enabled':False}}})
    new=scenario(tmp_path/'new',rules(at))
    for e in (old,new): e.run_until(at-1)
    assert json_bytes(new.fingerprint())==json_bytes(old.fingerprint())
    assert live_target(new)==live_target(old)
    assert not any(key.slot=='main' for key in new._management.trails)
    assert not any(key.slot=='main' for key in new._management.episodes)
    assert not new._management.active(at-1,'main')
    old.run_until(at); new.run_until(at)
    manager=new._management
    assert manager.active(at,'main') and manager.active(at+1,'main')
    assert manager.last_check['main']==at and manager.next_check['main']==at+300
    key=next(k for k in new.ledger.books if k.slot=='main' and k.arm=='primary' and k.scale==new.risk_scale)
    book=new.ledger.books[key]; ctx=new.ctx[key.pool]; prices=new.u_pair(key.pool,at)
    ep=manager.episodes[key]
    assert ep.start==at and ep.baseline==pytest.approx(old.ledger.valuation(old.ledger.books[key],old.ctx[key.pool],at,*prices).equity)
    assert ep.peak==pytest.approx(ep.baseline)
    assert manager.episode_value(book,ctx,prices,ep)==pytest.approx(ep.baseline)
    assert manager.lines['main'].principal==pytest.approx(old._slot_equity('main',old.risk_scale,'primary',at))
    assert manager.trails[key].fees[0][0]==at
    assert all(row.get('slot')!='main' or row['ts']>=at for row in new.management_stats.samples)
    for slot in ('satellite','stock'):
        assert {k:asdict(b) for k,b in new.ledger.books.items() if k.slot==slot}=={
               k:asdict(b) for k,b in old.ledger.books.items() if k.slot==slot}
    new.run_until(at+1)
    assert manager.next_check['main']==at+300
    rebuilt=scenario(tmp_path/'rebuilt',rules(at));rebuilt.run_until(at+1)
    assert json_bytes(rebuilt.fingerprint())==json_bytes(new.fingerprint())


def test_future_only_enabled_slot_has_no_management_fingerprint_or_legacy_effect(tmp_path):
    at=T0+3*DAY
    off={'since':iso(T0),'slots':{'main':{'enabled':False},'satellite':{'enabled':False},'stock':{'enabled':False}}}
    raw=deepcopy(off);raw['slots']['main']={'enabled':True,'since':iso(at)}
    old,new=scenario(tmp_path/'old',off),scenario(tmp_path/'new',raw)
    for e in (old,new): e.run_until(at-1)
    assert json_bytes(new.fingerprint())==json_bytes(old.fingerprint())
    assert main_view(new)==main_view(old)
    assert new.management_stats.total==0


def test_null_slot_since_keeps_existing_global_managed_fingerprint(tmp_path):
    common={'since':iso(T0)}
    a,b=scenario(tmp_path/'a',common),scenario(tmp_path/'b',{**common,'slots':{'main':{'since':None}}})
    for e in (a,b):e.run_until(T0+DAY)
    assert json_bytes(a.fingerprint())==json_bytes(b.fingerprint())


@pytest.mark.parametrize('value',[iso(T0-1),'not-a-time',True,5])
def test_invalid_slot_activation_rejected_even_if_slot_disabled(value):
    with pytest.raises(ValueError):
        config_for_slot({'since':iso(T0),'slots':{'main':{'enabled':False,'since':value}}},'main')


def test_global_off_remains_off_with_a_slot_timestamp():
    assert config_for_slot({'since':None,'slots':{'main':{'since':iso(T0)}}},'main')['since'] is None
