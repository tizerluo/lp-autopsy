import pytest

from lpbot.rotation import discovery_history as H,onchain_scan as S


@pytest.mark.parametrize('error',[KeyError,AttributeError])
def test_optional_history_failure_cannot_fail_a_published_scan(tmp_path,monkeypatch,capsys,error):
    def fail(*args,**kwargs):raise error('sensitive-error-text-must-not-be-printed')
    monkeypatch.setattr(H,'record_scan',fail)
    monkeypatch.setattr(S,'scan_chain',lambda ch,*a,**k:{'chain':ch,'cands':[]})
    result=S.run(tmp_path,['bsc'],gt=False,now=1800000000)
    assert (tmp_path/'universe_onchain.json').exists() and result['chains']['bsc']['cands']==[]
    stderr=capsys.readouterr().err
    assert error.__name__ in stderr and 'sensitive-error-text' not in stderr
