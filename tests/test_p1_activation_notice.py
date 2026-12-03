import json
import shutil

import pytest
import yaml

from lpbot import config
from test_wp8_ops import Clock, BASE, make_runner, alerts
from test_c100_mint_exit_cap import iso


@pytest.mark.parametrize('offset',[None,-3601,-3600,0,60])
def test_startup_notice_is_advisory_persisted_and_cleared_by_corrected_since(tmp_path,smoke_run,offset):
    cfg=tmp_path/'cfg';shutil.copytree(config.CONFIG_DIR,cfg)
    now=BASE+1290;clock=Clock(now)
    path=cfg/'strategy.yaml';strategy=yaml.safe_load(path.read_text())
    strategy['management']={'since':iso(now-7200),'slots':{'main':{'enabled':False},'stock':{'enabled':False}}}
    path.write_text(yaml.safe_dump(strategy))
    state=tmp_path/'state';first=make_runner(smoke_run,state,clock,cfg_dir=cfg)
    first.init();first.close()
    strategy['management']['slots']['main']={'enabled':True,'since':None if offset is None else iso(now+offset)}
    path.write_text(yaml.safe_dump(strategy))
    upgraded=make_runner(smoke_run,state,clock,cfg_dir=cfg)
    try:
        upgraded._open()
        expected=offset is None or offset < -3600
        warnings=upgraded.status().get('management_activation_warnings',[])
        assert bool(warnings)==expected
        assert ('CONFIG WARNING' in upgraded.render_status_md(upgraded.status()))==expected
        assert all(w['slot']=='main' for w in warnings)
        assert upgraded.state['management_enabled']['satellite'] is True
        upgraded._save_state()
    finally:upgraded.close()
    again=make_runner(smoke_run,state,clock,cfg_dir=cfg)
    try:
        again._open()
        assert bool(again.status().get('management_activation_warnings'))==expected
        notices=[a for a in alerts(state) if a.get('management_activation')]
        assert len(notices)==int(expected)
    finally:again.close()
    strategy['management']['slots']['main']['since']=iso(now)
    path.write_text(yaml.safe_dump(strategy))
    corrected=make_runner(smoke_run,state,clock,cfg_dir=cfg)
    try:
        corrected._open()
        assert not corrected.status().get('management_activation_warnings')
    finally:corrected.close()


def test_first_upgrade_without_old_flags_checks_explicit_enable_without_warning_legacy_satellite(tmp_path,smoke_run):
    cfg=tmp_path/'cfg';shutil.copytree(config.CONFIG_DIR,cfg)
    now=BASE+1290;clock=Clock(now)
    path=cfg/'strategy.yaml';strategy=yaml.safe_load(path.read_text())
    strategy['management']={'since':iso(now-7200),'slots':{'main':{'enabled':False},'stock':{'enabled':False}}}
    path.write_text(yaml.safe_dump(strategy))
    state=tmp_path/'state';first=make_runner(smoke_run,state,clock,cfg_dir=cfg)
    first.init();first.close()
    data=json.loads((state/'runner_state.json').read_text());data.pop('management_enabled');data.pop('management_activation_warnings')
    (state/'runner_state.json').write_text(json.dumps(data))
    strategy['management']['slots']['main']={'enabled':True,'since':None}
    path.write_text(yaml.safe_dump(strategy))
    upgraded=make_runner(smoke_run,state,clock,cfg_dir=cfg)
    try:
        upgraded._open()
        warnings=upgraded.status()['management_activation_warnings']
        assert len(warnings)==1 and warnings[0]['slot']=='main' and warnings[0]['previous_enabled'] is None
    finally:upgraded.close()
