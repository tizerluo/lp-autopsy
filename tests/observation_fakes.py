"""Read-only ABI-shaped chain for observation tests and load measurements (no network)."""
from collections import Counter
from dataclasses import replace
from pathlib import Path
import shutil

from eth_abi import decode, encode
import yaml

from lpbot import config
from lpbot.accounting import PoolReplayer
from lpbot.chain import abi
from lpbot.types import FullSnapshot, PoolMeta, PoolState, SwapEvent, TokenMeta
from lpbot.v3math import Q96, get_sqrt_ratio_at_tick

T0 = 1_800_000_000
USD = "0x" + "22" * 20
NATIVE = "0x" + "33" * 20
FACTORY = "0x" + "44" * 20
REF = "0x" + "55" * 20
POOL = "0x" + "66" * 20
KEY = "bsc:" + POOL


class Clock:
    def __init__(self, t=T0): self.t=t
    def __call__(self): return self.t


def make_cfg(folder, *, since="2027-01-15T00:00:00Z", **overrides):
    folder=Path(folder)
    shutil.copytree(config.CONFIG_DIR,folder)
    obs=yaml.safe_load((folder/'observation.yaml').read_text())
    obs.update(since=since,min_streak=2,drop_streak=2,lag_seconds=0,risk_seconds=3600,poll_seconds=30,state_seconds=60,
               hyper_backfill_enabled=False,liq_share_cap_since=None,meme_since=None,v4_since=None)  # Tests opt into deployed feature flags explicitly.
    obs.update(overrides)
    (folder/'observation.yaml').write_text(yaml.safe_dump(obs))
    chains={'bsc':{'dex':'uni_v3','factory':FACTORY,'wrapped_native':NATIVE,'stables':[USD],
                   'usd_ref_pool':REF,'poll_seconds':3}}
    (folder/'chains.yaml').write_text(yaml.safe_dump(chains))
    return folder


def scan(ts, keys=(KEY,), *, success=True, samples=20, suspect=False, chain='bsc'):
    rows=[{'key':key,'chain':key.split(':')[0],'pool':key.split(':')[1],'name':'TEST / USD',
           'dex':'uni_v3','category':['low_volatility'],'sigma':.01,'eff_apr':2.,
           'eff_apr_method':'capped_legacy_sampled_k5_v1','valid_sample_count':samples,
           'identity_suspect':suspect,'invalidated':False} for key in keys]
    return {'schema':1,'chain':chain,'scan_ts':ts,'success':success,'steady':rows,'wash':[],
            'reason':None if success else 'scan_unavailable'}


class World:
    def __init__(self,clock,pools=(POOL,),chain='bsc'):
        self.clock=clock
        self.chain=chain
        self.metas={}
        self.snapshots={}
        self.events={}
        self.calls=Counter()
        self.fail=set()
        self.paused=set()
        self.factory_overrides={}
        self.public_window=None
        self.silent_clamp=False
        self.log_requests=[]
        for n,pool in enumerate([REF,*pools]):
            t0,t1=(TokenMeta(USD,'USD',18),TokenMeta(NATIVE,'NATIVE',18)) if pool==REF else (
                TokenMeta('0x'+format(100+n,'040x'),'TEST'+str(n),18),TokenMeta(USD,'USD',18))
            meta=PoolMeta(chain,pool,'uni_v3',t0,t1,500,1,0)
            self.metas[pool]=meta
            self.snapshots[pool]=FullSnapshot(PoolState(1000,T0,Q96,0,10**26,0,0,0),
                                             {w:0 for w in range(-40,41)},{})
            self.events[pool]=[]

    def replay(self,pool,block):
        rp=PoolReplayer(self.metas[pool],self.snapshots[pool])
        for event in self.events[pool]:
            if event.block<=block:rp.apply(event)
        return rp

    def state(self,pool):
        block=1000+int((self.clock()-T0)//10)
        rp=self.replay(pool,block)
        return replace(rp.state,block=block,ts=int(self.clock()))

    def add_swap(self,ts,tick,pool=POOL):
        block=1000+int((ts-T0)//10)
        rp=self.replay(pool,block-1)
        limit=get_sqrt_ratio_at_tick(tick)
        out=rp._simulate(limit<rp.sqrt_price_x96,10**35,limit)
        event=SwapEvent(block,0,'0x'+format(block,'064x'),out.amount0,out.amount1,out.sqrt_price_x96,out.liquidity,out.tick,ts)
        self.events[pool].append(event)
        return event

    def factory(self,chain,use_hyperrpc=False):
        assert chain==self.chain
        return FakeRpc(self)


class FakeRpc:
    def __init__(self,world): self.world=world;self.chain=world.chain
    def head(self):
        self.world.calls['head']+=1
        return self.world.state(REF).block
    def get_logs(self,frm,to,address,**kw):
        hyper=kw.get('hyper',False)
        self.world.calls['hyper_get_logs' if hyper else 'get_logs']+=1
        addresses=[address] if isinstance(address,str) else address
        self.world.log_requests.append({'from':frm,'to':to,'addresses':list(addresses),'hyper':hyper})
        if any(p in self.world.fail for p in addresses):raise OSError('synthetic log failure')
        if not hyper and self.world.public_window is not None:
            floor=self.world.state(REF).block-self.world.public_window+1
            if frm<floor:
                if self.world.silent_clamp:frm=floor
                else:raise OSError('synthetic pruned public history')
        out=[]
        for pool in addresses:
            for event in self.world.events[pool]:
                if not frm<=event.block<=to:continue
                values=(event.amount0,event.amount1,event.sqrt_price_x96,event.liquidity,event.tick)
                out.append({'address':pool,'topics':[abi.T_SWAP_UNI,'0x'+'00'*32,'0x'+'00'*32],
                    'data':'0x'+encode(['int256','int256','uint160','uint128','int24'],values).hex(),
                    'blockNumber':hex(event.block),'logIndex':hex(event.log_index),
                    'transactionHash':event.tx,'blockHash':'0x'+format(event.block,'064x'),'removed':False})
        return out
    def call(self,method,params,**kw):
        self.world.calls[method]+=1
        if method=='eth_getStorageAt':return '0x'+'00'*32
        if method=='eth_getCode':return '0x60016000'
        raise AssertionError(method)
    def eth_call(self,to,data,block='latest',**kw):
        self.world.calls['eth_call']+=1
        if to in self.world.fail:raise OSError('synthetic state failure')
        if to==abi.MULTICALL3:
            calls=decode(['(address,bool,bytes)[]'],bytes.fromhex(data[10:]))[0]
            result=[]
            for target,allowed,body in calls:
                selector='0x'+body[:4].hex()
                result.append((True,self._value(target.lower(),selector,body)))
            return '0x'+encode(['(bool,bytes)[]'],[result]).hex()
        if data==abi.SEL['factory']:return '0x'+encode(['address'],[self.world.factory_overrides.get(to,FACTORY)]).hex()
        if data=='0x5c975abb':return '0x'+encode(['bool'],[to in self.world.paused]).hex()
        if data.startswith(abi.SEL['balanceOf']):return '0x'+self._value(to,data[:10],bytes.fromhex(data[2:])).hex()
        raise AssertionError((to,data))
    def _value(self,target,sel,body):
        world=self.world
        if target in world.fail:raise OSError('synthetic pool failure')
        if target==abi.MULTICALL3 or target==abi.ARBSYS.lower():
            state=world.state(REF)
            return encode(['uint256'],[state.ts if sel==abi.SEL['getCurrentBlockTimestamp'] else state.block])
        if target in world.metas:
            meta,state=world.metas[target],world.state(target)
            if sel==abi.SEL['slot0']:
                return encode(['uint160','int24','uint16','uint16','uint16','uint256','bool'],
                              [state.sqrt_price_x96,state.tick,0,0,0,state.fee_protocol,True])
            fields={'liquidity':state.liquidity,'feeGrowthGlobal0X128':state.fee_growth_global0_x128,
                    'feeGrowthGlobal1X128':state.fee_growth_global1_x128,'fee':meta.fee,'tickSpacing':meta.tick_spacing}
            for name,value in fields.items():
                if sel==abi.SEL[name]:return encode(['uint256'],[value])
            if sel in (abi.SEL['tickBitmap'],abi.SEL['ticks']):return encode(['uint256'],[0])
            if sel==abi.SEL['token0']:return encode(['address'],[meta.token0.address])
            if sel==abi.SEL['token1']:return encode(['address'],[meta.token1.address])
        for meta in world.metas.values():
            for token in (meta.token0,meta.token1):
                if token.address==target:
                    if sel==abi.SEL['symbol']:return encode(['string'],[token.symbol])
                    if sel==abi.SEL['decimals']:return encode(['uint256'],[token.decimals])
                    if sel==abi.SEL['balanceOf']:return encode(['uint256'],[10**24])
        raise AssertionError((target,sel))
