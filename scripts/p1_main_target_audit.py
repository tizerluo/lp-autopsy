from collections import Counter,defaultdict
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path

from lpbot.live.follower import decide,LiveFollower

ap=argparse.ArgumentParser(description='Offline planning estimate from observed main-target transitions; never signs or sends.')
ap.add_argument('--input',type=Path,required=True)
ap.add_argument('--output',type=Path,required=True)
args=ap.parse_args()
r=json.loads(args.input.read_text())
def utc(t):return datetime.fromtimestamp(t,timezone.utc).isoformat().replace('+00:00','Z')
grouped={row['observed_at']:row for row in r['targets']}
paper_capital=next(row['entry']['data']['capital_usd'] for row in r['targets']
                   if row['entry']['kind']=='open' and row['entry']['key'][0]=='main'
                   and row['entry']['key'][2:]==['primary','dust'])
ratio=90/paper_capital
current={};actions=[];moves=[];costs=defaultdict(float);equities=defaultdict(list)
for t,row in sorted(grouped.items()):
 target=row['target'];post=t>=r['activation'];day=utc(t)[:10]
 # Coalesce all money records at a timestamp, matching a runner step's final published target.
 for iteration in range(2):
  action,why=decide(target,current,t,row['current_tick'])
  if post:actions.append({'utc':utc(t),'day':day,'action':action,'why':why,'target_id':target['id']})
  if action in ('open','rebalance'):
   current={'token_id':1,'pool':target['pool'],'tick_lower':target['tick_lower'],'tick_upper':target['tick_upper']}
  elif action=='exit':current={}
  if action!='exit' or target['flat'] or target['halted']:break
 if post:
  moves.append({'utc':utc(t),'kind':target['kind'],'pool':target['pool'],'bounds':[target['tick_lower'],target['tick_upper']],
                'halted':target['halted'],'flat':target['flat'],'cause':row['entry_trigger'] or row['cause'],
                'paper_equity':None if target['paper'] is None else target['paper']['equity'],'id':target['id']})
  if target['paper'] is not None:equities[day].append(target['paper']['equity'])
# The money-model costs are from actual dust entries, not the risk-scale intermediate target notifications.
seen=set()
for row in r['targets']:
 e=row['entry'];t=e['ts'];key=e['key']
 identity=(t,tuple(key),e['kind'])
 if t<r['activation'] or key[0]!='main' or key[2:]!=['primary','dust'] or identity in seen:continue
 seen.add(identity);data=e['data'];day=utc(t)[:10]
 # Use actual first capital injected, not nominal allocation: static caps make main dust start at90 here.
 costs[day]+=ratio*(data.get('swap_cost_usd',0)+data.get('kill_extra_usd',0))+data.get('gas_usd',0)
days=defaultdict(Counter)
for a in actions:days[a['day']][a['action']]+=1
daily=[]
for day,c in sorted(days.items()):
 # Conservative planning scenario: at most90 remains deployed, plus one90 conversion/mint stage, model costs,
 # and the equity deficit against the actual first injected capital (including older losses).
 shortfall=max(0,90-ratio*min(equities.get(day,[paper_capital])))
 envelope=180+costs[day]+shortfall
 daily.append({'day':day,'actions':dict(c),'modeled_costs_live_usd':costs[day],
               'equity_shortfall_buffer_usd':shortfall,'planning_peak_net_new_usd':envelope,
               'cap_200_headroom_usd':200-envelope})
times=[datetime.fromisoformat(a['utc'].replace('Z','+00:00')).timestamp() for a in actions if a['action'] in ('open','rebalance','exit')]
gaps=[b-a for a,b in zip(times,times[1:]) if b>a]
result={'activation':r['activation'],'activation_utc':utc(r['activation']),'moves':moves,'actions':actions,'daily':daily,
        'counts':dict(Counter(a['action'] for a in actions)),'minimum_positive_action_gap_s':min(gaps,default=None),
        'same_timestamp_exit_then_open_pairs':sum(a==b for a,b in zip(times,times[1:])),
        'follower_plan_deadline_budgets_s':{k:LiveFollower.PLAN_SETUP_S+LiveFollower.PLAN_CALL_S*v for k,v in LiveFollower.PLAN_CALLS.items()},
        'paper_actual_initial_capital_usd':paper_capital,'live_to_paper_capital_ratio':ratio,
        'planning_assumptions':'Not a Sender execution simulation or a hard bound:90 maximum outstanding principal +90 temporary stage, dust swap/exit cost scaled by live budget / actual initial capital (1 here), unchanged model gas, and worst observed book-equity deficit. Verified returns are credited; actual transaction gas/returns, stage min-outs, wallet balances and same-day prior sends can differ. Sender caps remain authoritative.',
        'model_per_tx_principal_ceiling_usd':90,'per_tx_cap_usd':100,'per_day_cap_usd':200,
        'observed_management_exit_triggers':sorted({m['cause'] for m in moves if m['kind']=='exit' and m['cause'] in ('usd_stop','slot_line')})}
args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(result,ensure_ascii=False,indent=2))
