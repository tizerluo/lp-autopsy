"""Offline proof on a frozen, disposable paper-state COPY; never polls, signs or sends."""
from copy import deepcopy
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import time

import yaml

from lpbot.ops import runner as module


def canonical(value):
    if isinstance(value,dict):
        return sorted([(repr(k),canonical(v)) for k,v in value.items()])
    if isinstance(value,(tuple,list)):
        return [canonical(v) for v in value]
    return value


def digest(value):
    return hashlib.sha256(json.dumps(canonical(value),default=str,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def projection(value):
    if isinstance(value,dict):
        return {key if isinstance(key,str) else repr(key):projection(item) for key,item in value.items()}
    if isinstance(value,(list,tuple,deque)):
        return [projection(item) for item in value]
    if isinstance(value,float) and not math.isfinite(value):
        return repr(value)
    return value


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--variant',choices=['master','null','current','audit'],required=True)
    ap.add_argument('--source',type=Path,required=True)
    ap.add_argument('--output',type=Path,required=True)
    ap.add_argument('--cfg-dir',type=Path,required=True)
    args=ap.parse_args()
    root=Path(__file__).resolve().parents[1]
    output=args.output.resolve()
    if not output.is_relative_to(root/'.flash') or output.exists():
        ap.error('output must be a NEW disposable directory under this worktree .flash/')
    source=args.source.resolve()
    if source in [(root.parent/'m4/paper_state').resolve(),(root.parent/'m4/live_state').resolve()]:
        ap.error('source must already be a frozen read-only backup')
    output.mkdir(parents=True)
    state,cfg=output/'state',output/'config'
    subprocess.run(['cp','-cR',str(source),str(state)],check=True)
    shutil.copytree(args.cfg_dir,cfg)
    saved=json.loads((state/'runner_state.json').read_text())
    end=saved['engine_now'];cut=end-1
    strategy=yaml.safe_load((cfg/'strategy.yaml').read_text())
    activation=None
    if args.variant!='master':
        main_cfg=strategy['management'].setdefault('slots',{}).setdefault('main',{})
        main_cfg.update(enabled=args.variant!='null',since=None,
                        remint={'oor_wait_s':7200,'in_range_lazy_frac':None,'payback_max_h':24,'payback_window_h':24})
        if args.variant in ('current','audit'):
            activation=end if args.variant=='current' else int(datetime.fromisoformat(strategy['management']['since'].replace('Z','+00:00')).timestamp())
            main_cfg['since']=datetime.fromtimestamp(activation,timezone.utc).isoformat()
        (cfg/'strategy.yaml').write_text(yaml.safe_dump(strategy))
    targets=[];prefix=None;last_target=None;run=None
    def target_at(engine,t):
        view=object.__new__(module.PaperRunner);view.engine=engine;view.clock=lambda:t
        value=view.live_target();value['engine_now']=t
        return value
    def snapshot(engine,t):
        fp=engine.fingerprint()
        return {'at':t,'fingerprint':digest(fp),'books':digest(fp['books']),'ledger':digest(fp['ledger']),
                'decisions':digest(fp['decisions']),'kill':digest(fp['kill']),'active':digest(fp['active']),
                'slots':{s:digest({k:v for k,v in fp['books'].items() if k[0]==s}) for s in ('main','satellite','stock')},
                'live_target':target_at(engine,t),'management':canonical(fp.get('management'))}
    class TracedEngine(module.PaperEngine):
        def __init__(self,*a,**kw):
            super().__init__(*a,**kw)
            original=self.ledger.log
            def logged(t,key,kind,**data):
                nonlocal last_target
                value=original(t,key,kind,**data)
                target=target_at(self,t)
                identity=(target['id'],target['active'],target['halted'])
                if target['id'] is not None and identity!=last_target:
                    last_target=identity
                    entry=self.ledger.entries[-1]
                    targets.append({'observed_at':t,'target':target,'cause':kind,'entry_trigger':entry.data.get('trigger'),
                                    'current_tick':self.ctx[target['pool']].rp.tick,
                                    'entry':asdict(entry),'risk_scale':self.risk_scale})
                return value
            self.ledger.log=logged
        def run_until(self,t):
            nonlocal prefix
            if self.now<=cut<t:
                super().run_until(cut)
                prefix=snapshot(self,cut)
            super().run_until(t)
    module.PaperEngine=TracedEngine
    def offline(*a,**kw):raise AssertionError('offline replay must not construct RPC')
    run=module.PaperRunner(state,cfg_dir=cfg,clock=lambda:end,rpc_factory=offline,
                           review_path=root.parent/'reports/contract-review-data.json')
    started=time.monotonic()
    try:
        engine=run.build_engine(until=end);run.engine=engine
        result={'variant':args.variant,'activation':activation,'end':end,'prefix':prefix,
                'final':snapshot(engine,end),'events':engine.n_events,'seconds':time.monotonic()-started,
                'targets':targets,'management_stats':{'total':engine.management_stats.total,
                    'dropped':engine.management_stats.dropped,'counts':dict(engine.management_stats.counts)}}
        # Regenerate exactly the engine's alert projection, independently of startup/config-change alerts.
        alerts=[]
        run._alert=lambda kind,**data:alerts.append({'kind':kind,**data})
        run.state['kill_alerted']=run.state['switch_alerted']=0
        run._engine_alerts()
        result['engine_alerts']=alerts
        (output/'result.json').write_text(json.dumps(projection(result),default=str,ensure_ascii=False,allow_nan=False)+'\n')
        print(json.dumps({k:v for k,v in result.items() if k not in ('targets','management_stats','engine_alerts','prefix','final')}),flush=True)
    finally:run.close()


if __name__=='__main__':main()
