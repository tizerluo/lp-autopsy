"""Publish KS paired rule results; reads saved replay/audit files only."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from ks_replay import E33_START, E33_END, GOOGL, ORDER, ROOT, utc


def read(path):
    return json.loads(Path(path).read_text())


def gas_evidence(result):
    """Saved policy and explicit charges only; old payloads do not inherit today's gas config."""
    recorded={};missing=Counter()
    for entry in result.get('ledger',[]):
        gas=entry.get('data',{}).get('gas_usd')
        if gas is None:
            missing[entry['kind']]+=1
            continue
        chain=entry['key'][1].split(':',1)[0]
        row=recorded.setdefault(chain,{'entries':0,'total_usd':0.0,'per_action_usd':set()})
        row['entries']+=1;row['total_usd']+=gas;row['per_action_usd'].add(gas)
    for row in recorded.values():row['per_action_usd']=sorted(row['per_action_usd'])
    policy=result.get('gas_policy')
    if policy is None:
        policy_note='旧重放缺少 gas 策略元数据，base/since/分链策略未知；不从当前配置补推'
    elif not policy.get('schedule_metadata_available'):
        policy_note=f"重放 Ledger base=${policy['base_gas_usd']:.12g}，since/分链策略元数据未知"
    else:
        since=policy['gas_since']
        when='null（分链表未生效）' if since is None else utc(since)+'（含该时刻）'
        overrides=', '.join(f'{chain}=${value:.12g}' for chain,value in sorted(policy['gas_usd_by_chain'].items())) or '空'
        policy_note=f"重放 Ledger base=${policy['base_gas_usd']:.12g}，gas_since={when}，分链表 {overrides}"
    if policy is not None:
        cutoff=', '.join(f'{chain}=${value:.12g}' for chain,value in sorted(policy['cutoff_gas_usd_by_chain'].items())) or '无链'
        policy_note+=f"；截止 {utc(policy['cutoff_ts'])} 的 {policy['cutoff_lookup']}：{cutoff}"
    charges='；'.join(f"{chain} {row['entries']}条，合计${row['total_usd']:.12g}，逐动作值="
                     +'/'.join(f'${value:.12g}' for value in row['per_action_usd'])
                     for chain,row in sorted(recorded.items())) or '无显式 gas_usd 账本动作记录'
    return {'policy':policy,'recorded_charges_by_chain':recorded,'entries_without_gas_usd':dict(missing),
        'scope':'saved primary ledger actions across all slots/scales, including shadow books; switch costs not split into gas; not real audit gas',
        'note':policy_note+'。纸面账本显式实扣：'+charges+'。全槽/scale 含影子账本，不作为唯一组合成本；换池总成本中的 gas 未另拆分，真钱 audit gas 单列且不重复扣。'}


def gas_note_lines(report):
    evidence=report.get('gas_evidence')
    if evidence is None:
        # Rendering an older report must also avoid asserting a policy that was not saved.
        evidence={name:gas_evidence(result) for name,result in report['variants'].items()}
    return ['', '## 本次重放的 gas 口径', '', *[f"- {name}：{row['note']}" for name,row in evidence.items()]]


def financial_bridge(window):
    if window is None:return None
    error=window['total']-window['net']-window['hodl']
    return {'valid':abs(error)<1e-6,'error_usd':error,'formula':'total=net+hodl; costs include switches once'}


def active_exits(result,slot=None,scale='k1000'):
    out=[]
    for step in result['trace']:
        for item in step['exits']:
            key=item['key'];logical,pool,arm,size=key
            if arm!='primary' or size!=scale or (slot and logical!=slot):continue
            if step['active_before'].get(logical)==pool:out.append(item)
    return out


def event_counts(result,pool=None):
    events=[r for r in result['kill_log'] if pool is None or r['slot']==pool]
    return {'soft_starts':sum(r['detail'].startswith('ALERT: pool_drop_soft ') for r in events),
            'soft_clears':sum(r['detail'].startswith('CLEARED: ALERT: pool_drop_soft ') for r in events),
            'price_starts':sum(r['trigger'] in ('drop_24h','drop_from_7d_high') and r['level']=='exit_slot' for r in events),
            'price_clears':sum(r['trigger'] in ('drop_24h','drop_from_7d_high') and r['detail'].startswith('CLEARED:') for r in events),
            'all_events':len(events)}


def compare_fidelity(legacy,future,base):
    if legacy['fingerprint']!=future['fingerprint']:
        raise ValueError('future since changed the legacy engine fingerprint')
    # Extra shadow scales add only their own cost entries to a switch record.
    # Compare the original fields and original-scale costs, not those additions.
    history=[]
    for row in base['active_history']:
        row=dict(row)
        if 'costs' in row:row['costs']={k:v for k,v in row['costs'].items() if k in legacy['scales']}
        history.append(row)
    if legacy['kill_log']!=base['kill_log'] or legacy['active_history']!=history:
        raise ValueError('adding independent shadow scales changed production decisions')
    for name,slot in legacy['slots'].items():
        for scale,row in slot['scales'].items():
            if row!=base['slots'][name]['scales'][scale]:
                raise ValueError('adding shadow scales changed an existing book window')
    return {'future_since_matches_3033e58_fingerprint':True,'activation_at':future.get('activation_at'),'legacy_fingerprint':legacy['fingerprint'],
        'future_fingerprint':future['fingerprint'],'research_shadow_books_preserve_existing_windows_and_kills':True}


def variant_stats(result,base):
    out={k:result[k] for k in ('variant','start_ts','now','n_events','fingerprint','code_sha256','seconds',
        'active_history','kill_log','cooldowns','replay_health','halted','config_diff','fair_scale_note','ledger','entry_blocks')}
    out['event_counts']=event_counts(result);out['slots']={}
    out['entry_block_counts']={scale:{'all_KS_gate_checks':sum(r['key'][2]=='primary' and r['key'][3]==scale for r in result['entry_blocks']),
        'without_concurrent_hard_level':sum(r['key'][2]=='primary' and r['key'][3]==scale and r['kill_level']=='none' for r in result['entry_blocks'])}
        for scale in ('ks1000','ks90')}
    for slot,entry in result['slots'].items():
        exits=active_exits(result,slot);base_exits=active_exits(base,slot)
        identity=lambda r:(r['ts'],r['key'][1],r['trigger'])
        vanished=[r for r in base_exits if identity(r) not in {identity(x) for x in exits}]
        new=[r for r in exits if identity(r) not in {identity(x) for x in base_exits}]
        row={'switch_count':entry['switch_count'],'switches':entry['switches'],'active_exit_count':len(exits),
             'old_actions_absent':vanished,'new_actions':new,'net_fewer_active_exits':len(base_exits)-len(exits),
             'scales':{}}
        for scale,values in entry['scales'].items():
            w=values['window'];ref=base['slots'][slot]['scales'][scale]['window']
            bridge=financial_bridge(w)
            if bridge and not bridge['valid']:raise ValueError('broken net/total bridge')
            components=[s['hodl_components'] for s in values['segments'] if s['hodl_components']]
            if not all(c['valid'] for c in components):raise ValueError('broken quote attribution')
            quote=sum(c['quote_usd_factor'] for c in components)
            risky=sum(c['risky_relative_price'] for c in components)
            attribution={'quote_usd_factor':quote,'risky_relative_price':risky,'hodl_total':quote+risky,
                'valid':w is None or abs(quote+risky-w['hodl'])<1e-6}
            if not attribution['valid']:raise ValueError('whole slot quote attribution does not sum')
            delta={k:w[k]-ref[k] for k in ('net','total','hodl','fees','costs')} if w and ref else None
            row['scales'][scale]={**values,'bridge':bridge,'hodl_attribution':attribution,'delta_vs_base':delta}
        out['slots'][slot]=row
    return out


def kr_episodes(results,events):
    out=[]
    for event in events:
        row=dict(event,variants={})
        for name,result in results.items():
            matches=[e for e in result['kill_log'] if e['slot']==event['pool'] and e['trigger']==event['trigger'] and e['ts']==event['ts']]
            step=next((r for r in result['trace'] if r['ts']==event['ts']),None)
            active=step['active_before'].get(event['slot']) if step else None
            exits=[r for r in active_exits(result,event['slot']) if r['ts']==event['ts'] and r['key'][1]==event['pool']]
            row['variants'][name]={'same_time_events':matches,'active_before':active,'active_pool_exits':exits,
                'interpretation':'soft start' if any(e['detail'].startswith('ALERT: pool_drop_soft ') for e in matches)
                else 'hard start' if any(e['level']=='exit_slot' for e in matches)
                else 'no new episode at this timestamp (condition may still be active)'}
        out.append(row)
    return out


def asof(marks,ts):
    return next((m for m in reversed(marks) if m['ts']<=ts),None)


def e33_window(result,scale):
    book=result['books']['|'.join(('stock',GOOGL,'primary',scale))]
    a,b=asof(book['marks'],E33_START),asof(book['marks'],E33_END)
    if not a or not b:raise ValueError('missing E33 endpoint')
    w={k:b[k]-a[k] for k in ('equity','hodl','fees','swap_cost','gas','kill_cost')}
    w['total']=w.pop('equity');w['net']=w['total']-w['hodl'];w['costs']=w['swap_cost']+w['gas']+w['kill_cost']
    w['bridge']=financial_bridge(w)
    w['endpoints']={'requested_start':E33_START,'requested_end':E33_END,'actual_start':a['ts'],'actual_end':b['ts'],
        'start_lag_s':E33_START-a['ts'],'end_lag_s':E33_END-b['ts']}
    w['events']=[e for e in result['kill_log'] if e['slot']==GOOGL and E33_START<=e['ts']<=E33_END]
    w['exits']=[e for e in result['ledger'] if e['key']==['stock',GOOGL,'primary',scale] and e['kind']=='exit' and E33_START<=e['ts']<=E33_END]
    w['risk_cooldown_at_cutoff']=result['cooldowns'].get(GOOGL,0)
    return w


def live_cost_evidence(path):
    rows=[json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    broad={};pending={}
    for r in rows:
        if r.get('event') not in ('broadcast','sent'):continue
        identity=('bid',r['bid']) if r.get('bid') else ('legacy_desc',r.get('desc'))
        if r['event']=='broadcast':
            if r.get('tx_hash'):broad[r['tx_hash']]=r
            else:pending.setdefault(identity,[]).append(r)
        elif r.get('tx_hash'):
            matches=pending.pop(identity,[])
            if len(matches)==1:broad[r['tx_hash']]=matches[0]
            # Unknown/ambiguous sends are not guessed from a shared null bid.
    proofs={r['tx_hash']:r for r in rows if r.get('event')=='receipt_bound' and r.get('tx_hash')}
    mined={r['tx_hash']:r for r in rows if r.get('event')=='mined' and r.get('tx_hash')}
    returned={}
    for r in rows:
        if r.get('event')=='returned' and r.get('tx_hash') and r.get('returned_usd',0)>0:
            returned.setdefault(r['tx_hash'],r)  # never add collect and repeat/recheck receipts twice
    out=[]
    for day,lo,hi in (('2026-10-19',0,24),('2026-10-29',7,9)):
        chosen=[]
        for tx,row in broad.items():
            iso=row.get('iso','');hour=int(iso[11:13]) if len(iso)>=13 else -1
            if not iso.startswith(day) or not lo<=hour<hi:continue
            receipt=mined.get(tx)
            if not receipt or receipt.get('status')!=1:continue
            proof=proofs.get(tx)
            bound=bool(proof and all(receipt.get(k)==proof.get(k) for k in ('block','gas_used','status')))
            back=returned.get(tx)
            # Sender's spend_usd is gross principal + worst-case gas. Remove
            # that gas reserve before comparing swap values; actual gas is a
            # separately reported receipt line, never charged twice.
            principal=row.get('spend_usd',0)-row.get('gas_usd_max',0)
            difference=(principal-back['returned_usd']) if row.get('kind')=='swap' and back else None
            chosen.append({'tx_hash':tx,'timestamp':row['ts'],'iso':iso,'kind':row.get('kind'),
                'desc':row.get('desc'),'gas_usd_recorded':receipt.get('gas_usd'),'receipt_bound':bound,
                'gas_used':receipt.get('gas_used'),'gas_price':proof.get('gas_price') if proof else None,
                'swap_input_usd_recorded_ex_gas_reserve':principal if row.get('kind')=='swap' else None,
                'swap_output_usd_recorded':back.get('returned_usd') if row.get('kind')=='swap' and back else None,
                'input_minus_output_usd_accounting_proxy':difference})
        out.append({'day':day,'records':chosen,'tx_count':len(chosen),'gas_usd_recorded':sum(r['gas_usd_recorded'] for r in chosen),
            'receipt_bound_count':sum(r['receipt_bound'] for r in chosen),
            'swap_cost_proxy_usd':sum(r['input_minus_output_usd_accounting_proxy'] for r in chosen if r['input_minus_output_usd_accounting_proxy'] is not None),
            'swap_cost_proxy_n':sum(r['input_minus_output_usd_accounting_proxy'] is not None for r in chosen),
            'scope':'associated historical switch chain, not guaranteed savings; USD input-output uses recorded marks and includes price/time valuation differences, not pure fee/impact'})
    return out


def build(results,legacy,future,kr_report,audit):
    base=results['base'];fidelity=compare_fidelity(legacy,future,base)
    fidelity.update(legacy_code_sha256=legacy['code_sha256'],future_code_sha256=future['code_sha256'])
    if len({r['now'] for r in (*results.values(),legacy,future)})!=1:
        raise ValueError('replays do not share the frozen end')
    variants={k:variant_stats(v,base) for k,v in results.items()}
    for name,item in variants.items():
        for slot,row in item['slots'].items():
            for scale,values in row['scales'].items():
                ref=variants['base']['slots'][slot]['scales'][scale]
                delta=values['delta_vs_base']
                if delta is not None:
                    delta['quote_usd_factor']=values['hodl_attribution']['quote_usd_factor']-ref['hodl_attribution']['quote_usd_factor']
                    delta['risky_relative_price']=values['hodl_attribution']['risky_relative_price']-ref['hodl_attribution']['risky_relative_price']
                    assert abs(delta['total']-delta['net']-delta['quote_usd_factor']-delta['risky_relative_price'])<1e-6
    e33={k:{scale:e33_window(v,scale) for scale in ('ks1000','ks90')} for k,v in results.items()}
    for name,scales in e33.items():
        for scale,w in scales.items():w['delta_net_vs_base']=w['net']-e33['base'][scale]['net']
    live=live_cost_evidence(audit)
    for record in live:
        record['replayed_switches']={name:[h for h in r['active_history'] if h['slot']=='main' and h.get('prev') and utc(h['ts']).startswith(record['day'])] for name,r in results.items()}
        record['base_paper_exit_legs']=[e for e in base['ledger'] if e['key'][0]=='main' and e['key'][2]=='primary' and e['key'][3] in ('k1000','dust') and e['kind']=='exit' and utc(e['ts']).startswith(record['day'])]
    return {'schema':'ks-rule-ab-v1','status':'offline_complete_not_deployed','network_requests':0,'keychain_accesses':0,
        'source':base['source'],'fidelity':fidelity,'variants':variants,
        'kr20':kr_episodes(results,kr_report['event_summaries']),'e33':e33,
        'live_impact':live,'recommendations':None,
        'gas_evidence':{name:gas_evidence(result) for name,result in {**results,'legacy':legacy,'future':future}.items()},
        'limits':['current3033e58-config counterfactual, not all historical deployment versions',
            'same frozen historical observations, including exit quote times; no new counterfactual RPC reading is invented',
            'ks1000/ks90 independent exact-nominal shadow books; canonical k1000/dust and risk_scale retained',
            'paper gas policy and explicit charges come from each saved replay, with metadata gaps disclosed in gas_evidence; kill extra50bp model retained; actual audit gas separate, never deducted a second time',
            'Net vs original basket differs from USD profit; quote/risky attribution is symmetric accounting, not causal proof',
            'meme pool rules unchanged by R1/R2; R3 price hysteresis explicitly also applies to meme',
            'regular holidays/DST/weekends handled offline; ad-hoc exchange closures not encoded',
            'R2 one real E33 event, provided announcement20:00Z; no calendar feed or parameter advice']}


def number(v):return '缺' if v is None else f'{v:+.4f}'
def short(ts):return utc(ts)[5:16].replace('T',' ')


def render(report):
    main=report['variants']['r1']['slots']['main'];base=report['variants']['base']['slots']['main']
    d1000=main['scales']['k1000']['delta_vs_base'];d90=main['scales']['dust']['delta_vs_base']
    counts1=report['variants']['r1']['event_counts'];counts3=report['variants']['r13']['event_counts']
    ebase=report['e33']['base']['ks90'];eall=report['e33']['r123']['ks90']
    lines=['# KS 止损规则 R1–R3：实现与改动前后对比（2026-10-30）','',
        '状态：离线开发与验证完成，尚未部署。三个新生效键全部保持 `null`，财报 events 留空。','',
        '## 主要观察','',
        '以下是同一冻结输入下的真实引擎反事实，不是收益预测。Net相对原始拿币basket，美元total是权益变化；两者分开报告。R1不撤已有股票仓位但禁止换进提醒池；R3减少同一价格事件重复开关；R2仅有E33一个真实样本。','',
        f"- 主槽R1把换池{base['switch_count']}次变为{main['switch_count']}次，k1000直接switch项由${base['scales']['k1000']['switch_cost_usd']:.4f}变为${main['scales']['k1000']['switch_cost_usd']:.4f}。相对base的Net：$1000 {number(d1000['net'])}、$90 {number(d90['net'])}；美元total分别{number(d1000['total'])}/{number(d90['total'])}。币价路径差不能说成规则赚到的钱。",
        f"- 在R1基础上加R3，全部跟踪池的价格开始/解除由{counts1['price_starts']}/{counts1['price_clears']}变为{counts3['price_starts']}/{counts3['price_clears']}；原止损线不放松。提醒数与收益不是同一指标。",
        f"- E33的GOOGL单池$90续行窗：日历19:30Z退出，相对base窗口Net增加${eall['delta_net_vs_base']:.4f}，美元total从${ebase['total']:.4f}变为${eall['total']:.4f}；费用从${ebase['fees']:.4f}降到${eall['fees']:.4f}。这是一次已知财报样本，不能代替股票槽换到其它池后的组合结果。",
        '- R1/R2没有改meme本地规则，但共享组合风控和活动路径会传导到卫星结果；不能把卫星差额归为meme规则调整。各变体HALT/kill_log、逐段成本和新增/缺席动作均保留JSON。','',
        '## 共同输入与本金','',
        f"窗口 {short(report['variants']['base']['start_ts'])}Z→{short(report['variants']['base']['now'])}Z。SQLite从mode=ro原生backup取得，journal只留完整行；所有可写Runner状态都在KS副本，0网络、0Keychain。原生产目录未写。",
        '默认k1000/dust完整保留，用于历史指纹和KR主槽对照。由于生产stock的dust为0、静态组合caps也会缩小stock，另加独立ks1000/ks90影子book作每槽同名义本金对照；只跳过这两个新增尺度的初始组合分配cap，保留动态深度、报价、规则、换池成本，风险决策仍由原k1000驱动。因此这两列是同一触发路径的规模敏感性，未独立重算各本金的线上风控报价。表中列真实equity_a，不用名义数替换分母。新增影子book前后的原尺度逐段窗口、kill_log和换池路径（原尺度成本项）已逐值核对。','',
        '## 完整引擎四变体','',
        '| 变体／槽／名义$ | 实际起始$ | Net$ | 美元total$ | 换池数／成本$ | 活动池撤出 | 净少撤出 |','|---|---|---|---|---|---|---|']
    for name in ORDER:
        for slot,row in report['variants'][name]['slots'].items():
            for scale in ('ks1000','ks90'):
                value=row['scales'][scale];w=value['window']
                if w is None:continue
                lines.append(f"| {name}/{slot}/{scale[2:]} | {w['equity_a']:.2f} | {number(w['net'])} | {number(w['total'])} | {row['switch_count']}/{value['switch_cost_usd']:.4f} | {row['active_exit_count']} | {row['net_fewer_active_exits']} |")
    lines+=['','活动池撤出按当时active_before过滤，未把备用池shadow退出当真钱退出；“净少撤出”是次数差。“旧动作缺席／新增动作”逐条保留在JSON，路径分叉后的动作缺席不等于逐个因果证明。','',
        '| 变体 | R1开始／解除 | 价格开始／解除 | KS拦截检查（含硬闸）1000/90 | 无同时硬闸的KS拦截1000/90 | GOOGL冷却截止 |','|---|---|---|---|---|---|']
    for name in ORDER:
        v=report['variants'][name];c=v['event_counts'];until=v['cooldowns'].get(GOOGL)
        blocks=v['entry_block_counts']
        lines.append(f"| {name} | {c['soft_starts']}/{c['soft_clears']} | {c['price_starts']}/{c['price_clears']} | {blocks['ks1000']['all_KS_gate_checks']}/{blocks['ks90']['all_KS_gate_checks']} | {blocks['ks1000']['without_concurrent_hard_level']}/{blocks['ks90']['without_concurrent_hard_level']} | {utc(until) if until else '无'} |")
    lines+=['','开仓检查只统计primary的两档影子book，不把多arm重复计成独立机会。这段历史每档各1次KS拒绝同时已有EXIT_SLOT硬闸，因此不能称新增拦住了1次开仓；没有观察到“仅KS限制、原硬级别NONE”的被拦检查。机制分界由pending/idle/open的合成测试验证。']
    lines+=['','## 主槽美元差额拆分','',
        '恒等式 Δtotal＝ΔNet＋ΔHODL；再把HODL的风险腿／计价腿乘积用对称方式拆成相对价格与quote美元因子，交叉项各分一半。quote因子包括风险腿经WBNB计价带来的美元敞口，不只看账面WBNB币数；这仍是会计归因，不能把剩余ΔNet称为纯规则因果利润。switch已含在costs，不能重复扣。','',
        '| 变体／规模 | ΔNet$ | Δquote美元因子$ | Δ风险币相对价$ | Δ美元total$ | Δfees$ | −Δcosts$ |','|---|---|---|---|---|---|---|']
    for name in ORDER:
        for scale in ('k1000','dust'):
            row=report['variants'][name]['slots']['main']['scales'][scale];d=row['delta_vs_base']
            lines.append(f"| {name}/{scale} | {number(d['net'])} | {number(d['quote_usd_factor'])} | {number(d['risky_relative_price'])} | {number(d['total'])} | {number(d['fees'])} | {number(-d['costs'])} |")
    lines+=['','## KR原20个事件段逐项对照','',
        '保留KR冻结列表的20个事件身份，不用新触发次数覆盖旧列表。表格按同一池／trigger／时间对齐：硬=新EXIT事件，软=R1开始；未新发不等于无风险，可能仍在同段内。JSON列各变体active_before与真实活动池退出。','',
        '| UTC／池尾／类别／trigger | base | R1 | R1+R3 | R1+R2+R3 |','|---|---|---|---|---|']
    for row in report['kr20']:
        labels=[]
        for name in ORDER:
            v=row['variants'][name];kind={'soft start':'软','hard start':'硬'}.get(v['interpretation'],'未新发')
            labels.append(kind+('／撤活动池' if v['active_pool_exits'] else ''))
        lines.append(f"| {short(row['ts'])} …{row['pool'][-8:]} {row['klass']} {row['trigger']} | {' | '.join(labels)} |")
    lines+=['','## E33单池续行窗：10/28 18Z→10/29 18Z','',
        '使用各策略在此前历史中的GOOGL book续行，不在财报时重置，也不把此单池结果冒充股票槽切到NVDA后的组合收益（后者见完整槽表）。事件时间按任务给定20:00Z；calendar在19:30Z精确触发，日常15分钟风控网格不移动。计划退出本身不加72h，之后价格规则仍可启动正常冷却。','',
        '| 变体／名义$ | 窗口Net$ | ΔNet$ | 美元total$ | fees$ | costs$ | 撤出UTC |','|---|---|---|---|---|---|---|']
    for name in ORDER:
        for scale,w in report['e33'][name].items():
            exits=','.join(short(e['ts']) for e in w['exits']) or '无'
            lines.append(f"| {name}/{scale[2:]} | {number(w['net'])} | {number(w['delta_net_vs_base'])} | {number(w['total'])} | {w['fees']:.4f} | {w['costs']:.4f} | {exits} |")
    first=report['e33']['base']['ks90']['endpoints']
    lines += ['',f"窗口端点实际为{utc(first['actual_start'])}→{utc(first['actual_end'])}，asof滞后{first['start_lag_s']}/{first['end_lag_s']}秒；逐变体端点保留在JSON。只有一个真实财报样本，不由此推断长期赚钱。",'',
        '## 真钱主槽两次换池链路','',
        '下面物理gas来自冻结exec audit的mined，不联网补回执；10/19旧记录没有receipt_bound，10/29有绑定验证。仅选10/19当天与10/29 07–09Z相关链路，不把00Z常规重铺混入10/29换池。美元输入−输出是日志估值差代理，包含不同时点估值变化，不等于纯fee/impact。纸面引擎的逐笔quote损耗、gas和kill额外50bp另在JSON的ledger/成本中，不能与这些实际支出再扣一次。','',
        '| 日期 | 已挖tx／receipt绑定 | 记录gas$ | swap估值差代理$／可配对笔数 |','|---|---|---|---|']
    for row in report['live_impact']:
        lines.append(f"| {row['day']} | {row['tx_count']}/{row['receipt_bound_count']} | {row['gas_usd_recorded']:.6f} | {row['swap_cost_proxy_usd']:+.6f}/{row['swap_cost_proxy_n']} |")
    lines+=['','| 日期／变体 | 当日纸面主槽换池 |','|---|---|']
    for row in report['live_impact']:
        for name in ORDER:
            moves=row['replayed_switches'][name]
            desc='；'.join(f"{short(h['ts'])} …{h['prev'][-8:]}→…{h['pool'][-8:]}，$90 switch成本{h['costs']['dust']:.4f}" for h in moves) or '无'
            lines.append(f"| {row['day']}/{name} | {desc} |")
    lines+=gas_note_lines(report)
    lines+=['','两次旧switch对应新规则下的路径见JSON active_history：若R1不再退出FXIon/USDT，10/19就不会沿原路径换到FXIon/WBNB，10/29也不是从同一仓位再换回来。因此历史链路成本是受影响动作的量级参考，不是保证可以全部节省的现金收益。旧策略仍有其它重铺、报价拒绝、等待与修复成本，后续真钱PnL未模拟。','',
        '## 不改写历史与实现边界','',
        f"- 独立git archive 3033e58默认引擎 fingerprint=`{report['fidelity']['legacy_fingerprint']}`，新三个since全部设到回放启动时刻{utc(report['fidelity']['activation_at'])}（晚于冻结终点，含E33配置）得到同一fingerprint。覆盖完整book、marks、ledger、decisions、kill_log、活动池和事件数；并非只比较终值。",
        '- R1软提醒每段一次开始／解除；下一runner轮只重报价被提醒池，不推进小时刷新时钟。pending首次开仓和idle重入同属新进，提醒期间也拦；open仓位撤后重铺不拦，表内“拦截开仓检查”是检查被拒次数，不是唯一机会数。独立notifier补丁开始／解除各一封，固定白名单投影；仅交付worktree内候选，没有写../notify或Worker。',
        '- R2纽约时区由zoneinfo处理，含周末及常规美股休市日；没有临时紧急休市表。无联网抓财报。R3单独since，不回填clear_hysteresis旧键；R1/R2不动meme，R3按业主D3也适用于meme。',
        '- 纸面gas按本次重放保存的策略及账本实扣说明，缺少元数据时保留未知；50bp kill执行模型沿用原口径，自有虚拟交易不推动市场价格。主窗旧历史可能有unmatched／稀疏状态，逐池健康保留JSON，未伪装全链完美回放。Flash仍沿用生产虚拟费接口，未顺手修复backlog。',
        '- 所有反事实重用历史注入的exit quote与时间；额外提醒触发的未来真实RPC重报价没有离线新造，所以其潜在后续150bp/1h变化不在收益数字内。',
        '- [KR旧报告](reports/kill-rule-replay-2026-10-29.md)的60d股票类$90、72h条件留−退中位数约+$0.56～0.70、较差尾部约−$4，只引用其独立证据，未重算或重复采集。',
        '- 只给数据与观察，不给参数建议。M4a期间不部署。','',
        '## 复现','',
        '`PYTHONPATH=.ks/baseline/src PYTHONDONTWRITEBYTECODE=1 .ks/python-env/bin/python scripts/ks_replay.py --variant legacy --production-only`','',
        '`PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 .ks/python-env/bin/python scripts/ks_replay.py --variant future --production-only`','',
        '对base/r1/r13/r123逐个运行相同入口（不加--production-only），输出目录拒绝覆盖。然后运行`PYTHONPATH=src:scripts .ks/python-env/bin/python scripts/ks_report.py`。输入副本只在.ks内，SHA和代码身份见JSON。','']
    if report.get('test_validation'):
        t=report['test_validation']
        lines += ['## 测试','',f"离线全套：{t['passed']} passed、{t['skipped']} skipped、1 deselected。Keychain roundtrip按任务排除，online/fork未启用。",
            '`uv run --frozen --no-sync pytest -q -rs --deselect tests/test_exec_send.py::test_keychain_wallet_roundtrip`（隔离.ks/python-env，完整缓存/临时目录参数见JSON；JUnit在.ks/full-tests.xml）。','']
    return '\n'.join(lines)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=ROOT/'reports/kill-rule-ab-2026-10-30.json')
    args=parser.parse_args();private=ROOT/'.ks'
    results={name:read(private/'runs'/name/'result.json') for name in ORDER}
    report=build(results,read(private/'runs/legacy/result.json'),read(private/'runs/future/result.json'),
        read(ROOT/'reports/kill-rule-replay-2026-10-29.json'),private/'exec_audit.snapshot.jsonl')
    inputs=[*(private/'runs'/name/'result.json' for name in ('legacy','future',*ORDER)),private/'exec_audit.snapshot.jsonl',
        ROOT/'reports/kill-rule-replay-2026-10-29.json',ROOT/'scripts/kr_replay.py',ROOT/'patches/ks-notifier.patch']
    xml=private/'full-tests.xml'
    if xml.exists():
        suite=ET.parse(xml).getroot().find('testsuite')
        assert int(suite.get('failures',0))==int(suite.get('errors',0))==0
        skipped=int(suite.get('skipped',0))
        report['test_validation']={'passed':int(suite.get('tests'))-skipped,'skipped':skipped,'deselected':1,
            'failures':0,'errors':0,'elapsed_s':float(suite.get('time')),
            'command':'uv run --frozen --no-sync pytest -q -rs --deselect tests/test_exec_send.py::test_keychain_wallet_roundtrip -o cache_dir=.ks/pytest-cache --basetemp=.ks/final-tests-tmp --junitxml=.ks/full-tests.xml',
            'scope':'offline; online/fork opt-in disabled; Keychain roundtrip deselected; script-only follow-up6passed; format-only notifier patch follow-up4passed'}
        inputs.append(xml)
    report['inputs']={str(p):{'bytes':p.stat().st_size,'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for p in inputs}
    args.output.write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False)+'\n')
    args.output.with_suffix('.md').write_text(render(report))
    print(json.dumps({'status':report['status'],'fidelity':report['fidelity'],'kr20':len(report['kr20'])}))


if __name__=='__main__':main()
