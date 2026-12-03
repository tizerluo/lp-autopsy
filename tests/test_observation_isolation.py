from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import time
import shutil
import yaml

from lpbot import config

from lpbot.paper.weekly import pa1
from test_observation_process import process
from test_wp8_ops import Clock, STEP_TIMES, alerts, make_runner


def test_active_observation_changes_none_of_the_existing_runner_artifacts(smoke_run, tmp_path, monkeypatch):
    import lpbot.ops.runner as R
    monkeypatch.setattr(R.time,'monotonic',lambda:12345.)
    cfg=tmp_path/'main-config';shutil.copytree(config.CONFIG_DIR,cfg)
    risk=yaml.safe_load((cfg/'risk.yaml').read_text())
    risk['kill'].update(risk_layers_since='2026-10-01T00:00:00Z',live_slot='main',live_slot_drawdown_exit=.12)
    (cfg/'risk.yaml').write_text(yaml.safe_dump(risk))
    clock=Clock(STEP_TIMES[0])
    baseline=make_runner(smoke_run,tmp_path/'main-baseline',clock,cfg_dir=cfg)
    candidate=make_runner(smoke_run,tmp_path/'main-with-observer',clock,cfg_dir=cfg)
    observer,world,obs_clock,_=process(tmp_path/'observation')
    try:
        baseline.init();candidate.init()
        for ts in STEP_TIMES[:4]:
            clock.t=ts
            baseline.step()
            observer.step()
            candidate.step()
            assert candidate.engine.fingerprint()==baseline.engine.fingerprint()
            assert candidate.live_target()==baseline.live_target()
            # Owner CLI commands contain their respective temporary state directories.
            assert json.dumps(candidate.status(),sort_keys=True).replace(str(candidate.dir),'<STATE>')==json.dumps(baseline.status(),sort_keys=True).replace(str(baseline.dir),'<STATE>')
            assert pa1(candidate.engine)==pa1(baseline.engine)
            assert alerts(candidate.dir)==alerts(baseline.dir)
        assert set(candidate.engine.slot_by_name)=={'main','satellite','stock'}
        assert all(key.slot!='observe' for key in candidate.engine.ledger.books)
    finally:
        baseline.close();candidate.close();observer.close()


def test_blocked_independent_observer_process_cannot_block_main(smoke_run,tmp_path):
    observer,world,obs_clock,history=process(tmp_path/'observer')
    marker=tmp_path/'blocked.marker'
    code='''
import sys,time
from pathlib import Path
from lpbot.observe.process import ObservationProcess
def blocked(*args,**kwargs):
    Path(sys.argv[4]).write_text('observer reached an independent blocking RPC factory')
    time.sleep(30)
    raise OSError('synthetic delay')
process=ObservationProcess(sys.argv[1],sys.argv[2],history_path=sys.argv[3],rpc_factory=blocked,clock=lambda:1800000000)
process.step()
'''
    child=subprocess.Popen([sys.executable,'-c',code,str(observer.dir),str(observer.cfg_dir),str(history),str(marker)])
    clock=Clock(STEP_TIMES[0]);main=make_runner(smoke_run,tmp_path/'main',clock)
    try:
        deadline=time.perf_counter()+5
        while not marker.exists() and time.perf_counter()<deadline:time.sleep(.01)
        assert marker.exists() and child.poll() is None
        main.init();started=time.perf_counter();main.step();elapsed=time.perf_counter()-started
        assert main.engine.now is not None and elapsed<2
        assert child.poll() is None
    finally:
        child.terminate();child.wait(timeout=5)
        main.close();observer.close()
