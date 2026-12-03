"""KS: real-engine offline A/B on disposable copies of one frozen source.

Run legacy with PYTHONPATH=.ks/baseline/src, other variants with src. Never
point PaperRunner at the source copy: only .ks/runs/<name>/state is writable.
The independent KR guard/fingerprint helpers are reused read-only.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
import shutil
import subprocess
import time

import yaml

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / '.ks'
GOOGL = 'robinhood:0x34d0dc122cf9a8eb296fc5e0d3a233625d7d19b7'
E33 = 1793217600  # issuer announcement: 2026-10-28 20:00Z (manager supplied)
E33_START, E33_END = E33 - 2 * 3600, E33 + 22 * 3600
NEW_KEYS = ('pool_drop_soft', 'event_calendar', 'price_clear_hysteresis')
ORDER = ('base', 'r1', 'r13', 'r123')


def kr_helpers():
    spec = importlib.util.spec_from_file_location('ks_kr_helpers', ROOT/'scripts/kr_replay.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def write(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False, default=str, allow_nan=False)+'\n')


def research_risk(original, variant, start, end, *, activation_at=None):
    """Only three new opt-in features differ; existing activation dates stay intact."""
    import copy
    result = copy.deepcopy(original)
    if variant == 'legacy':
        return result
    when = utc(end + 86400 if activation_at is None else activation_at) if variant == 'future' else utc(start)
    settings = {
        'pool_drop_soft': {'classes': ['stock'], 'triggers': ['liquidity_drop','tvl_drop_24h'], 'since': None},
        'event_calendar': {'since': None, 'pre_exit_s': 1800, 'events': []},
        'price_clear_hysteresis': {'frac': .10, 'triggers': ['drop_24h','drop_from_7d_high'], 'since': None},
    }
    enabled = {'base': (), 'r1': NEW_KEYS[:1], 'r13': (NEW_KEYS[0],NEW_KEYS[2]),
               'r123': NEW_KEYS, 'future': NEW_KEYS}[variant]
    for key in enabled:
        settings[key]['since'] = when
    if variant in ('future','r123'):
        settings['event_calendar']['events'] = [{'pool': GOOGL, 'ts_utc': utc(E33), 'kind': 'earnings',
            'source': 'Manager supplied E33 announcement time; 2ea70f1f-c0ff-438f-8c81-f57d8419da4b'}]
    result['kill'].update(settings)
    return result


def hodl_components(book, quote_index, first, last):
    """Symmetric product decomposition: risky relative price vs quote USD factor.

    Includes half the cross term on each side, so components sum exactly to
    HODL change. This is attribution, not a rule-specific causal profit estimate.
    """
    if first is None or last is None or book.deposit0 is None or quote_index not in (0,1):
        return None
    ri = 1-quote_index
    a, b = (first.u0, first.u1), (last.u0, last.u1)
    if a[quote_index] <= 0 or b[quote_index] <= 0:
        return None
    deposit = (book.deposit0,book.deposit1)
    p0,p1 = a[ri]/a[quote_index], b[ri]/b[quote_index]
    dq = b[quote_index]-a[quote_index]
    quote = deposit[quote_index]*dq + deposit[ri]*dq*(p0+p1)/2
    risky = deposit[ri]*(p1-p0)*(a[quote_index]+b[quote_index])/2
    actual = last.hodl-first.hodl
    return {'quote_usd_factor': quote, 'risky_relative_price': risky, 'hodl': actual,
            'error_usd': quote+risky-actual, 'valid': abs(quote+risky-actual)<1e-6,
            'cross_term': 'symmetric_half_each'}


def gas_policy_metadata(eng):
    """Describe this replay's Ledger, without consulting the current configuration."""
    ledger=eng.ledger
    contexts={ctx.meta.chain:ctx for ctx in eng.ctx.values()}
    lookup=getattr(ledger,'gas_for',None)
    return {'schema':'ks-gas-policy-v1','source':'replayed_ledger','base_gas_usd':ledger.gas_usd,
        'schedule_metadata_available':hasattr(ledger,'gas_since') and hasattr(ledger,'gas_usd_by_chain'),
        'gas_since':getattr(ledger,'gas_since',None),
        'gas_usd_by_chain':dict(getattr(ledger,'gas_usd_by_chain',{})),
        'cutoff_ts':eng.now,'cutoff_gas_usd_by_chain':{
            chain:lookup(ctx,eng.now) if callable(lookup) else ledger.gas_usd for chain,ctx in sorted(contexts.items())},
        'cutoff_lookup':'gas_for' if callable(lookup) else 'legacy_ledger_gas_usd'}


def summary(eng, variant, *, fair_scales, trace, elapsed, kr):
    from lpbot.paper.ledger import BookKey
    scales = tuple(eng.scales)
    out = {'variant': variant, 'start_ts': eng.start_ts, 'now': eng.now, 'n_events':eng.n_events,
        'fingerprint':kr.fingerprint(eng), 'seconds':elapsed, 'active_history':eng.slot_active_history,
        'kill_log':[asdict(e) for e in eng.kill_log], 'kill_exits':eng.kill_exits, 'trace':trace,
        'slots':{}, 'replay_health':eng.replay_health(), 'halted':eng.ks.halted,
        'cooldowns':{p:s.cooldown_until for p,s in eng.ks._slots.items()},'pool_slot':dict(eng.pool_slot),
        'scales':dict(eng.scales), 'fair_scale_note': 'ks1000/ks90 are isolated same-engine shadow books at exact requested nominal; existing k1000/dust books and risk_scale remain unchanged' if fair_scales else None,
        'books':{}, 'ledger':[asdict(e) for e in eng.ledger.entries if e.key.arm=='primary'],
        'gas_policy':gas_policy_metadata(eng)}
    out['entry_blocks']=[r for r in eng.decisions if r.get('reason')=='KS entry restricted']
    for slot in eng.slots:
        hist = [h for h in eng.slot_active_history if h['slot']==slot.name]
        switches = [h for h in hist if h.get('prev') and eng.start_ts<h['ts']<=eng.now]
        out['slots'][slot.name]={'switches':switches,'switch_count':len(switches),'scales':{}}
        for scale in scales:
            value = eng.slot_window(slot.name,'primary',scale,eng.start_ts,eng.now)
            segments=[]
            for a,b,pool in eng.slot_segments(slot.name,eng.start_ts,eng.now):
                key=BookKey(slot.name,pool,'primary',scale)
                if key not in eng.ledger.books:continue
                book=eng.ledger.books[key]
                if not book.marks:continue
                first=book.mark_at(a) or book.marks[0];last=eng.book_mark(key,b)
                components=hodl_components(book,eng.ctx[pool].quote_idx,first,last)
                segments.append({'start_ts':a,'end_ts':b,'pool':pool,'window':eng.window(key,a,b),
                    'entry_switch_cost_usd':sum(c for ts,c in eng.switch_costs.get((slot.name,'primary',scale),[]) if eng.start_ts<ts==a),
                    'hodl_components':components,'marks':{'first':asdict(first),'last':asdict(last)} if last else None})
            out['slots'][slot.name]['scales'][scale]={'window':value,'segments':segments,
                'switch_cost_usd':sum(c for ts,c in eng.switch_costs.get((slot.name,'primary',scale),[]) if eng.start_ts<ts<=eng.now)}
    for key,book in eng.ledger.books.items():
        if key.arm!='primary':continue
        if not book.marks:continue
        out['books']['|'.join(key)]={'key':list(key),'capital':book.capital,'state':book.state,
            'final':asdict(eng.book_mark(key)), 'deposit':[book.deposit0,book.deposit1],
            'marks':[asdict(m) for m in book.marks if E33_START-3600<=m.ts<=E33_END],
            'counts':{k:getattr(book,k) for k in ('n_open','n_remint','n_exit','n_rejected')},
            'pool_meta':asdict(eng.ctx[key.pool].meta),'quote_index':eng.ctx[key.pool].quote_idx}
    return out


def replay(variant, *, fair_scales=True):
    from lpbot.ops import runner as module
    from lpbot.paper.ledger import BookKey
    from lpbot.risk import killswitch
    kr=kr_helpers();meta=json.loads((PRIVATE/'source-metadata.json').read_text())
    source=PRIVATE/'source';folder=PRIVATE/'runs'/variant
    folder.mkdir(parents=True,exist_ok=False)
    state,cfg=folder/'state',folder/'config'
    subprocess.run(['cp','-cR',str(source),str(state)],check=True)
    shutil.copytree(PRIVATE/'config-base',cfg)
    original=yaml.safe_load((cfg/'risk.yaml').read_text())
    start=json.loads((source/'runner_state.json').read_text())['start_ts']
    activation_at=int(time.time()) if variant=='future' else None
    if activation_at is not None:assert activation_at>meta['engine_now']
    risk=research_risk(original,variant,start,meta['engine_now'],activation_at=activation_at)
    if variant!='legacy':(cfg/'risk.yaml').write_text(yaml.safe_dump(risk))
    differences=kr.differences(original,risk)
    assert all(path.startswith(tuple('kill.'+key for key in NEW_KEYS)) for path in differences)
    trace=[];original_engine=module.PaperEngine
    code_paths=[Path(module.__file__),Path(inspect.getfile(original_engine)),Path(killswitch.__file__)]
    identities={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in code_paths}

    class ResearchEngine(original_engine):
        def _build_books(self,apply_caps):
            super()._build_books(apply_caps)
            if fair_scales:
                # Research shadow books only. Keep production books/risk funding
                # and all dynamic quote/liquidity/entry gates unchanged.
                for name,amount in (('ks1000',1000.),('ks90',90.)):
                    self.scales[name]=amount
                    for slot in self.slots:
                        self.capital[(slot.name,name)]=amount
                        for pool in self.members[slot.name]:
                            for arm in self.arms:self.ledger.add_book(BookKey(slot.name,pool,arm,name),amount)

        def _record_kill(self,t,call):
            before=dict(self._active);first=len(self.kill_log);exits=len(self.kill_exits)
            call(t)
            new=self.kill_log[first:]
            if new or len(self.kill_exits)>exits:
                trace.append({'ts':t,'active_before':before,'active_after':dict(self._active),
                    'events':[asdict(e) for e in new], 'exits':self.kill_exits[exits:]})

        def _on_kill(self,t):
            if hasattr(original_engine,'_evaluate_kills'):
                return super()._on_kill(t)
            self._record_kill(t,super()._on_kill)

        def _evaluate_kills(self,t):
            self._record_kill(t,super()._evaluate_kills)

    module.PaperEngine=ResearchEngine
    runner=module.PaperRunner(state,cfg_dir=cfg,rpc_factory=kr.blocked,hyper_rpc_factory=kr.blocked,
        clock=lambda:meta['engine_now'])
    began=time.monotonic()
    try:
        with kr.offline_guard():
            eng=runner.build_engine(until=meta['engine_now'])
            assert eng.now==meta['engine_now'], 'journal advanced beyond the frozen engine cutoff'
            result=summary(eng,variant,fair_scales=fair_scales,trace=trace,elapsed=time.monotonic()-began,kr=kr)
            result['config_diff']=differences
            result['activation_at']=activation_at
            result['source']=meta
            assert identities=={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in code_paths}, 'source changed during replay'
            result['code_sha256']=identities
            result['network_requests']=0
            write(folder/'result.json',result)
            print(json.dumps({'variant':variant,'seconds':result['seconds'],'fingerprint':result['fingerprint'],
                'n_events':result['n_events'],'now':eng.now,'output':str(folder/'result.json')}),flush=True)
    finally:
        runner.close();module.PaperEngine=original_engine


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--variant',choices=('legacy','future',*ORDER),required=True)
    parser.add_argument('--production-only',action='store_true')
    args=parser.parse_args()
    replay(args.variant,fair_scales=not args.production_only)


if __name__=='__main__':main()
