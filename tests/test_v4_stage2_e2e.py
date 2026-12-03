"""Comprehensive offline tests for Q1 Stage 2:
  - Bit-exact live BSC Infinity CL protocolFee / feeGrowthGlobal regression
  - V4PoolReplayer.quote() for static, dynamic, and protocol-fee pools
  - Atomic Multicall3 v4/Infinity snapshots, checkpoints, and coverage expansion
  - Live shadow scanner (BSC poolIdToPoolKey & Robinhood Initialize resolution)
  - discovery_history + Selection v4 gating & quota isolation
  - Full end-to-end ObservationProcess admitting, polling, replaying, reporting, and retiring v4/Infinity pools
"""
from __future__ import annotations

import json
from eth_abi import decode, encode
import pytest

from lpbot.chain import abi
from lpbot.observe import config as obs_config
from lpbot.observe.process import ObservationProcess
from lpbot.observe.selection import Selection
from lpbot.observe.state import append
from lpbot.rotation.discovery_history import record_scan, summarize
from lpbot.types import FullSnapshot, PoolMeta, PoolState, TickInfo, TokenMeta
from lpbot.v3math import Q96, get_sqrt_ratio_at_tick, simulate_swap
from lpbot.v4 import codec, hooks, live_scan, snapshot as v4snap
from lpbot.v4.replayer import V4PoolReplayer
from observation_fakes import Clock, make_cfg

WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
USDT = "0x55d398326f99059ff775485246999027b3197955"
WETH = "0x0bd7d308f8e1639fab988df18a8011f41eacad73"
USDG = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
TOKEN_A = "0x" + "aa" * 20
REF_BSC = "0x36696169c63e42cd08ce11f5deebbcebae652050"
REF_RH = "0x69bfaf19c9f377bb306a89aed9f6b07e2c1a8d9a"


def _enc(types, vals) -> str:
    return "0x" + encode(types, vals).hex()


def _pad(addr: str) -> str:
    return "0x" + addr[2:].lower().rjust(64, "0")


def _pack_v4_slot0(sp: int, tick: int, pfee: int, lpfee: int) -> str:
    raw_tick = tick & ((1 << 24) - 1)
    word = sp | (raw_tick << 160) | ((pfee & 0xFFFFFF) << 184) | ((lpfee & 0xFFFFFF) << 208)
    return "0x" + word.to_bytes(32, "big").hex()


def _pack_v4_tick(liq_gross: int, liq_net: int) -> str:
    raw_net = liq_net & ((1 << 128) - 1)
    word = (liq_gross & ((1 << 128) - 1)) | (raw_net << 128)
    return "0x" + word.to_bytes(32, "big").hex()


def _inf_params(spacing: int, bitmap: int = 0) -> str:
    val = (bitmap & 0xFFFF) | ((spacing & 0xFFFFFF) << 16)
    return "0x" + val.to_bytes(32, "big").hex()


# --------------------------------------------------------------------------- 1. Live BSC Infinity bit-exact regression
def test_bsc_infinity_live_protocol_fee_bit_exact_regression() -> None:
    """Actual 5-swap sequence captured live on BSC Infinity CL 2026-12-02 (0-wei fg0 & fg1 error)."""
    pid = "0x4b9e1b813f7c31024df709f4f7a9c0903618be85f438be0726911669b60b429c"
    t0 = TokenMeta(USDT, "USDT", 18)
    t1 = TokenMeta("0xb2d97c4ed2d0ef452654f5cab3da3735b5e6f3ab", "TOK", 18)
    meta = PoolMeta("bsc", pid, "pcs_infinity_cl", t0, t1, 67, 10, 131104)
    liq = 9165573291979040584680259
    fg0_start = 2226462589592082476402609525438922250
    fg1_start = 270762555816274961535780932181216591973
    fg0_end = 2226463647714566362028286820926743790
    fg1_end = 270762580236786687762398537040863995077
    ticks = {
        36000: TickInfo(liq, liq, 0, 0, True),
        38000: TickInfo(liq, -liq, 0, 0, True),
    }
    bm = {}
    for tk in ticks:
        c = tk // 10
        bm[c >> 8] = bm.get(c >> 8, 0) | (1 << (c & 0xFF))
    st0 = PoolState(137035998, 1796231600, 506818165384539907823170897237, 37118, liq, fg0_start, fg1_start, 131104)
    rp = V4PoolReplayer(meta, FullSnapshot(st0, bm, ticks), pool_id=pid)
    rp.add_virtual("v1", 36500, 37500, liq // 100)

    # Replay the exact 5 live swaps (amount0/amount1 in caller-perspective v4/Infinity sign convention;
    # swaps 0/2/3 were exact-output on-chain and swaps 1/4 were exact-input, matching to 0 wei).
    live_swaps = [
        (137035999, 0, -285985873505551830749, 11699305836282163700014, "out"),
        (137036001, 0, 68945691008494202096, -2820608842362898593535, "in"),
        (137036004, 0, -68340998444025824205, 2795318150984045455637, "out"),
        (137036004, 1, -71057303283941999023, 2906139159137766591571, "out"),
        (137036006, 0, 171033060701001434705, -6996873913786789376020, "in"),
    ]
    for blk, li, a0, a1, mode in live_swaps:
        z = a0 < 0
        amt_spec = (-a0 if z else -a1) if mode == "in" else -(a1 if z else a0)
        sim = simulate_swap(
            dex="uni_v3", sqrt_price_x96=rp.sqrt_price_x96, tick=rp.tick, liquidity=rp.liquidity,
            fee=99, fee_protocol=0, tick_spacing=10, bitmap=rp.ticks.bitmap,
            liquidity_net=rp.ticks.liquidity_net, zero_for_one=z, amount_specified=amt_spec,
        )
        ev = codec.V4SwapEvent(
            "pcs_infinity_cl", pid, blk, li, "0x" + f"{blk:064x}", hooks.ZERO_ADDRESS,
            a0, a1, sim.sqrt_price_x96, sim.liquidity, sim.tick, fee=99, protocol_fee=32, ts=1796231600 + blk - 137035998,
        )
        rec = rp.apply(ev)
        assert rec.matched

    assert rp.n_unmatched == 0
    assert rp.fee_growth_global0_x128 == fg0_end
    assert rp.fee_growth_global1_x128 == fg1_end
    f0, f1 = rp.virtual_fees("v1")
    assert f0 > 0 and f1 > 0
    # Local quote must succeed on pcs_infinity_cl without raising unknown dex
    q = rp.quote(True, 10**19)
    assert q.amount0 == 10**19 and q.amount1 < 0 and q.steps[0].protocol_fee > 0


# --------------------------------------------------------------------------- Offline Multicall3 Fake RPC for v4 + v3
class FakeV4Rpc:
    """In-memory Multicall3 + eth_getLogs RPC supporting v3 ref pool + uni_v4 + pcs_infinity_cl."""

    def __init__(self, chain: str, protocol: str, *, start_block: int = 5000, start_ts: int = 1_800_000_000):
        self.chain = chain
        self.protocol = protocol
        self.pm = codec.V4_DEPLOYMENTS[chain]["pool_manager"].lower()
        self.block = start_block
        self.ts = start_ts
        self.tokens: dict[str, tuple[str, int]] = {
            USDT: ("USDT", 18), WBNB: ("WBNB", 18), USDG: ("USDG", 18), WETH: ("WETH", 18), TOKEN_A: ("TOKA", 18),
        }
        self.v3_pools: dict[str, dict] = {}
        self.v4_pools: dict[str, dict] = {}
        self.logs: list[dict] = []
        self.init_logs: list[dict] = []

    def add_v3_ref(self, addr: str, t0: str, t1: str, sp: int = Q96, tick: int = 0, liq: int = 10**24, factory: str = ""):
        self.v3_pools[addr.lower()] = {
            "t0": t0.lower(), "t1": t1.lower(), "fee": 500, "spacing": 10, "sp": sp, "tick": tick,
            "liq": liq, "fg0": 0, "fg1": 0, "fp": 0, "factory": factory.lower(),
            "bitmap": {}, "ticks": {},
        }

    def add_v4_pool(
        self, pid: str, c0: str, c1: str, fee: int, spacing: int, hook: str,
        *, sp: int = Q96, tick: int = 0, liq: int = 10**22, fg0: int = 0, fg1: int = 0,
        pfee: int = 0, lpfee: int | None = None, params: str | None = None,
    ):
        ticks = {
            -1000: TickInfo(liq, liq, 0, 0, True),
            1000: TickInfo(liq, -liq, 0, 0, True),
        }
        bm: dict[int, int] = {}
        for tk in ticks:
            comp = tk // spacing
            bm[comp >> 8] = bm.get(comp >> 8, 0) | (1 << (comp & 0xFF))
        self.v4_pools[pid.lower()] = {
            "c0": c0.lower(), "c1": c1.lower(), "fee": fee, "spacing": spacing, "hooks": hook.lower(),
            "params": params or _inf_params(spacing, 0),
            "sp": sp, "tick": tick, "liq": liq, "fg0": fg0, "fg1": fg1,
            "pfee": pfee, "lpfee": (fee if not hooks.is_dynamic_fee(fee) else (lpfee or 500)),
            "bitmap": bm, "ticks": ticks,
        }

    def add_v4_init_log(self, pid: str, block: int) -> None:
        p = self.v4_pools[pid.lower()]
        if self.protocol == "uni_v4":
            data = _enc(["uint24", "int24", "address", "uint160", "int24"],
                        [p["fee"], p["spacing"], p["hooks"], p["sp"], p["tick"]])
            t0 = codec.T_V4_INITIALIZE
        else:
            data = _enc(["address", "uint24", "bytes32", "uint160", "int24"],
                        [p["hooks"], p["fee"], bytes.fromhex(p["params"][2:]), p["sp"], p["tick"]])
            t0 = codec.T_INF_INITIALIZE
        self.init_logs.append({
            "address": self.pm, "blockNumber": hex(block), "logIndex": "0x0",
            "blockHash": "0x" + f"{block:064x}", "transactionHash": "0x" + f"{block:064x}",
            "topics": [t0, pid.lower(), _pad(p["c0"]), _pad(p["c1"])], "data": data,
        })

    def emit_v4_swap(self, pid: str, amount_in: int, zero_for_one: bool, *, block: int, log_index: int = 0) -> dict:
        p = self.v4_pools[pid.lower()]
        swap_fee = p["lpfee"] if hooks.is_dynamic_fee(p["fee"]) else p["fee"]
        sim = simulate_swap(
            dex="uni_v3", sqrt_price_x96=p["sp"], tick=p["tick"], liquidity=p["liq"],
            fee=swap_fee, fee_protocol=0, tick_spacing=p["spacing"], bitmap=p["bitmap"],
            liquidity_net={tk: ti.liquidity_net for tk, ti in p["ticks"].items()},
            zero_for_one=zero_for_one, amount_specified=amount_in,
        )
        p["sp"], p["tick"], p["liq"] = sim.sqrt_price_x96, sim.tick, sim.liquidity
        if zero_for_one:
            p["fg0"] = (p["fg0"] + sim.fee_growth_global_delta_x128) & ((1 << 256) - 1)
        else:
            p["fg1"] = (p["fg1"] + sim.fee_growth_global_delta_x128) & ((1 << 256) - 1)
        # v4/Infinity emit caller-perspective BalanceDelta (-sim.amount0, -sim.amount1)
        if self.protocol == "uni_v4":
            data = _enc(["int128", "int128", "uint160", "uint128", "int24", "uint24"],
                        [-sim.amount0, -sim.amount1, sim.sqrt_price_x96, sim.liquidity, sim.tick, swap_fee])
            t0 = codec.T_V4_SWAP
        else:
            data = _enc(["int128", "int128", "uint160", "uint128", "int24", "uint24", "uint16"],
                        [-sim.amount0, -sim.amount1, sim.sqrt_price_x96, sim.liquidity, sim.tick, swap_fee, 0])
            t0 = codec.T_INF_SWAP
        lg = {
            "address": self.pm, "blockNumber": hex(block), "logIndex": hex(log_index),
            "blockHash": "0x" + f"{block:064x}", "transactionHash": "0x" + f"{block * 10 + log_index:064x}",
            "topics": [t0, pid.lower(), _pad(hooks.ZERO_ADDRESS)], "data": data,
        }
        self.logs.append(lg)
        return lg

    def head(self) -> int:
        return self.block

    def _slot_value(self, slot_hex: str) -> str:
        s = slot_hex.lower()
        for pid, p in self.v4_pools.items():
            s0, s_fg0, s_fg1, s_liq = codec.v4_core_slots(pid)
            if s == s0:
                return _pack_v4_slot0(p["sp"], p["tick"], p["pfee"], p["lpfee"])
            if s == s_fg0:
                return "0x" + p["fg0"].to_bytes(32, "big").hex()
            if s == s_fg1:
                return "0x" + p["fg1"].to_bytes(32, "big").hex()
            if s == s_liq:
                return "0x" + p["liq"].to_bytes(32, "big").hex()
            for w, bits in p["bitmap"].items():
                if s == codec.v4_tick_bitmap_slot(pid, w):
                    return "0x" + bits.to_bytes(32, "big").hex()
            for tk, ti in p["ticks"].items():
                sl, sf0, sf1 = codec.v4_tick_info_slots(pid, tk)
                if s == sl:
                    return _pack_v4_tick(ti.liquidity_gross, ti.liquidity_net)
                if s == sf0:
                    return "0x" + ti.fee_growth_outside0_x128.to_bytes(32, "big").hex()
                if s == sf1:
                    return "0x" + ti.fee_growth_outside1_x128.to_bytes(32, "big").hex()
        return "0x" + "00" * 32

    def _single_call(self, target: str, data: str) -> str:
        to = target.lower()
        sel = data[:10].lower()
        if to == abi.ARBSYS.lower() and sel == abi.SEL["arbBlockNumber"]:
            return _enc(["uint256"], [self.block])
        if to == abi.MULTICALL3.lower():
            if sel == abi.SEL["getBlockNumber"]:
                return _enc(["uint256"], [self.block])
            if sel == abi.SEL["getCurrentBlockTimestamp"]:
                return _enc(["uint256"], [self.ts])
        if to == self.pm:
            if sel == codec.SEL_V4["extsload_many"]:
                (slots,) = decode(["bytes32[]"], bytes.fromhex(data[10:]))
                words = [bytes.fromhex(self._slot_value("0x" + s.hex())[2:]) for s in slots]
                return _enc(["bytes32[]"], [words])
            if sel == codec.SEL_V4["inf_poolIdToPoolKey"]:
                (pid_b,) = decode(["bytes32"], bytes.fromhex(data[10:]))
                p = self.v4_pools["0x" + pid_b.hex()]
                return _enc(["address", "address", "address", "address", "uint24", "bytes32"],
                            [p["c0"], p["c1"], p["hooks"], self.pm, p["fee"], bytes.fromhex(p["params"][2:])])
            if sel == codec.SEL_V4["inf_getSlot0"]:
                (pid_b,) = decode(["bytes32"], bytes.fromhex(data[10:]))
                p = self.v4_pools["0x" + pid_b.hex()]
                return _enc(["uint160", "int24", "uint24", "uint24"], [p["sp"], p["tick"], p["pfee"], p["lpfee"]])
            if sel == codec.SEL_V4["inf_getLiquidity"]:
                (pid_b,) = decode(["bytes32"], bytes.fromhex(data[10:]))
                p = self.v4_pools["0x" + pid_b.hex()]
                return _enc(["uint128"], [p["liq"]])
            if sel == codec.SEL_V4["inf_getFeeGrowthGlobals"]:
                (pid_b,) = decode(["bytes32"], bytes.fromhex(data[10:]))
                p = self.v4_pools["0x" + pid_b.hex()]
                return _enc(["uint256", "uint256"], [p["fg0"], p["fg1"]])
            if sel == codec.SEL_V4["inf_getPoolBitmapInfo"]:
                pid_b, w = decode(["bytes32", "int16"], bytes.fromhex(data[10:]))
                p = self.v4_pools["0x" + pid_b.hex()]
                return _enc(["uint256"], [p["bitmap"].get(w, 0)])
            if sel == codec.SEL_V4["inf_getPoolTickInfo"]:
                pid_b, tk = decode(["bytes32", "int24"], bytes.fromhex(data[10:]))
                ti = self.v4_pools["0x" + pid_b.hex()]["ticks"].get(tk, TickInfo(0, 0, 0, 0, False))
                return _enc(["uint128", "int128", "uint256", "uint256"],
                            [ti.liquidity_gross, ti.liquidity_net, ti.fee_growth_outside0_x128, ti.fee_growth_outside1_x128])
        if to in self.v3_pools:
            p = self.v3_pools[to]
            if sel == abi.SEL["token0"]:
                return _enc(["address"], [p["t0"]])
            if sel == abi.SEL["token1"]:
                return _enc(["address"], [p["t1"]])
            if sel == abi.SEL["fee"]:
                return _enc(["uint24"], [p["fee"]])
            if sel == abi.SEL["tickSpacing"]:
                return _enc(["int24"], [p["spacing"]])
            if sel == abi.SEL["factory"]:
                return _enc(["address"], [p["factory"]])
            if sel == abi.SEL["slot0"]:
                return _enc(["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"],
                            [p["sp"], p["tick"], 0, 1, 1, p["fp"], True])
            if sel == abi.SEL["liquidity"]:
                return _enc(["uint128"], [p["liq"]])
            if sel == abi.SEL["feeGrowthGlobal0X128"]:
                return _enc(["uint256"], [p["fg0"]])
            if sel == abi.SEL["feeGrowthGlobal1X128"]:
                return _enc(["uint256"], [p["fg1"]])
            if sel == abi.SEL["tickBitmap"]:
                (w,) = decode(["int16"], bytes.fromhex(data[10:]))
                return _enc(["uint256"], [p["bitmap"].get(w, 0)])
        if to in self.tokens:
            sym, dec = self.tokens[to]
            if sel == abi.SEL["symbol"]:
                return _enc(["string"], [sym])
            if sel == abi.SEL["decimals"]:
                return _enc(["uint8"], [dec])
        raise ValueError(f"unhandled eth_call to={to} sel={sel}")

    def eth_call(self, to: str, data: str, block: str | int = "latest") -> str:
        if to.lower() == abi.MULTICALL3.lower() and data[:10].lower() == abi.SEL["aggregate3"]:
            (calls,) = decode(["(address,bool,bytes)[]"], bytes.fromhex(data[10:]))
            out = []
            for target, allow_fail, cdata in calls:
                try:
                    ret = bytes.fromhex(self._single_call(target, "0x" + cdata.hex())[2:])
                    out.append((True, ret))
                except Exception:
                    if not allow_fail:
                        raise
                    out.append((False, b""))
            return _enc(["(bool,bytes)[]"], [out])
        return self._single_call(to, data)

    def get_logs(self, frm: int, to: int, address, topics=None, *, hyper=None) -> list[dict]:
        addrs = {address.lower()} if isinstance(address, str) else {a.lower() for a in address}
        pool = self.init_logs + self.logs
        out = []
        for lg in pool:
            blk = int(lg["blockNumber"], 16)
            if lg["address"].lower() not in addrs or not (frm <= blk <= to):
                continue
            if topics:
                ok = True
                for idx, want in enumerate(topics):
                    if want is None:
                        continue
                    if idx >= len(lg["topics"]):
                        ok = False
                        break
                    val = lg["topics"][idx].lower()
                    if isinstance(want, list):
                        if val not in {w.lower() for w in want}:
                            ok = False
                            break
                    elif val != want.lower():
                        ok = False
                        break
                if not ok:
                    continue
            out.append(lg)
        return out


# --------------------------------------------------------------------------- 2. Atomic v4/Infinity snapshots
@pytest.mark.parametrize("chain,protocol,c0,c1,wrapped,fee", [
    ("robinhood", "uni_v4", hooks.ZERO_ADDRESS, TOKEN_A, WETH, 500),
    ("robinhood", "uni_v4", USDG, TOKEN_A, WETH, hooks.DYNAMIC_FEE_FLAG),
    ("bsc", "pcs_infinity_cl", USDT, TOKEN_A, WBNB, 500),
])
def test_v4_snapshot_and_coverage_atomic(chain, protocol, c0, c1, wrapped, fee) -> None:
    rpc = FakeV4Rpc(chain, protocol)
    hook = "0x" + "10" * 20 if hooks.is_dynamic_fee(fee) else hooks.ZERO_ADDRESS
    params = _inf_params(10, 0)
    pid = (codec.pool_id_v4(c0, c1, fee, 10, hook) if protocol == "uni_v4"
           else codec.pool_id_infinity(c0, c1, hook, rpc.pm, fee, params))
    rpc.add_v4_pool(pid, c0, c1, fee, 10, hook, params=params, lpfee=2500)

    init_entry = {"currency0": c0, "currency1": c1, "fee": fee, "tick_spacing": 10, "hooks": hook, "parameters": params}
    meta = v4snap.v4_pool_meta(rpc, chain, protocol, pid, init_entry, wrapped)
    assert meta.address == pid and meta.dex == protocol
    assert meta.token0.address == (wrapped if c0 == hooks.ZERO_ADDRESS else c0)
    assert meta.fee == (2500 if hooks.is_dynamic_fee(fee) else fee)

    full = v4snap.v4_full_snapshot(rpc, meta)
    assert full.state.block == rpc.block and full.state.liquidity == 10**22
    assert -1000 in full.ticks and 1000 in full.ticks and full.ticks[-1000].liquidity_net == 10**22

    st, bm, tks = v4snap.v4_coverage_snapshot(rpc, meta, [-1, 0])
    assert st.block == rpc.block and (-1000 in tks or 1000 in tks)


# --------------------------------------------------------------------------- 3. Live shadow scanner (BSC + RH)
@pytest.mark.parametrize("chain,protocol,quote,wrapped,ref_pool", [
    ("bsc", "pcs_infinity_cl", USDT, WBNB, REF_BSC),
    ("robinhood", "uni_v4", USDG, WETH, REF_RH),
])
def test_v4_live_scan_two_rounds_discovers_filters_and_scores(tmp_path, chain, protocol, quote, wrapped, ref_pool) -> None:
    rpc = FakeV4Rpc(chain, protocol, start_block=20_000, start_ts=1_800_000_000)
    rpc.add_v3_ref(ref_pool, quote, wrapped)
    params_ok = _inf_params(10, 0)
    params_bad = _inf_params(10, hooks.INFINITY_HOOK_BITS["before_swap_returns_delta"])
    bad_hook_v4 = "0x" + f"{0xabc0000000000000000000000000000000000000 | hooks.V4_HOOK_BITS['after_swap_returns_delta']:040x}"

    good_pid = (codec.pool_id_v4(quote, TOKEN_A, 500, 10, hooks.ZERO_ADDRESS) if protocol == "uni_v4"
                else codec.pool_id_infinity(quote, TOKEN_A, hooks.ZERO_ADDRESS, rpc.pm, 500, params_ok))
    bad_pid = (codec.pool_id_v4(quote, TOKEN_A, 500, 10, bad_hook_v4) if protocol == "uni_v4"
               else codec.pool_id_infinity(quote, TOKEN_A, "0x" + "22" * 20, rpc.pm, 500, params_bad))

    rpc.add_v4_pool(good_pid, quote, TOKEN_A, 500, 10, hooks.ZERO_ADDRESS, params=params_ok)
    rpc.add_v4_pool(bad_pid, quote, TOKEN_A, 500, 10, bad_hook_v4 if protocol == "uni_v4" else "0x" + "22" * 20, params=params_bad)
    rpc.add_v4_init_log(good_pid, block=15_000)
    rpc.add_v4_init_log(bad_pid, block=15_001)
    for k in range(5):
        rpc.emit_v4_swap(good_pid, 10**20, k % 2 == 0, block=19_500 + k)
        rpc.emit_v4_swap(bad_pid, 10**20, True, block=19_500 + k, log_index=1)

    chains_cfg = {chain: {"dex": "pcs_v3" if chain == "bsc" else "uni_v3", "stables": [quote],
                          "wrapped_native": wrapped, "usd_ref_pool": ref_pool}}
    # Scan 1: bootstraps registry + first snapshot
    p1 = live_scan.scan_v4_chain(chain, tmp_path, chains_cfg, 1_800_000_000, rpc=rpc, logs_rpc=rpc)
    assert p1["registry_safe"] == 1 and p1["rejected_counts"]["hook_return_delta"] == 1
    assert p1["n_scored"] == 0  # needs >= 2 snapshots

    # Advance 2 hours + more swaps -> Scan 2 scores the pool
    rpc.block = 25_000
    rpc.ts = 1_800_007_200
    for k in range(20):
        rpc.emit_v4_swap(good_pid, 2 * 10**20, k % 2 == 0, block=24_500 + k)
    p2 = live_scan.scan_v4_chain(chain, tmp_path, chains_cfg, 1_800_007_200, rpc=rpc, logs_rpc=rpc)
    assert p2["n_scored"] == 1 and len(p2["top_v4"]) == 1
    row = p2["top_v4"][0]
    assert row["key"] == f"{chain}:{good_pid}" and row["dex"] == protocol
    assert row["metrics"]["eff_apr"] > 0 and row["metrics"]["valid_sample_count"] == 25
    assert row["v4_init"]["pool_id"] == good_pid
    assert (tmp_path / f"discovery_v4_{chain}.json").exists()
    # Never created legacy v3 universe/discovery files
    assert not (tmp_path / f"discovery_{chain}.json").exists()


# --------------------------------------------------------------------------- 4. discovery_history + Selection gating
def test_v4_discovery_history_gating_and_quota_isolation(tmp_path) -> None:
    v3_key = "bsc:" + "0x" + "11" * 20
    v4_pid1 = "0x" + "a1" * 32
    v4_pid2 = "0x" + "a2" * 32
    v4_pid3 = "0x" + "a3" * 32
    v3_row = {"key": v3_key, "name": "V3 / USDT", "dex": "pcs_v3", "category": ["low_volatility"],
              "metrics": {"eff_apr": 1.0, "vol_tvl": 1.0, "sigma": 0.01, "price_width_24h": 0.02, "valid_sample_count": 30}}
    v4_rows = [
        {"key": f"bsc:{pid}", "name": f"V4{i} / USDT 0.05%", "dex": "pcs_infinity_cl", "category": ["v4"],
         "metrics": {"eff_apr": 2.0, "vol_tvl": None, "sigma": 0.02, "price_width_24h": 0.03, "valid_sample_count": 30},
         "v4_init": {"protocol": "pcs_infinity_cl", "pool_id": pid, "currency0": USDT, "currency1": TOKEN_A,
                     "fee": 500, "tick_spacing": 10, "hooks": hooks.ZERO_ADDRESS, "parameters": _inf_params(10)}}
        for i, pid in enumerate((v4_pid1, v4_pid2, v4_pid3), 1)
    ]

    cfg_off = make_cfg(tmp_path / "cfg_off", since="2027-01-15T00:00:00Z", v4_since=None)
    cfg_on = make_cfg(tmp_path / "cfg_on", since="2027-01-15T00:00:00Z", v4_since="2027-01-15T00:00:00Z",
                      max_pools_per_chain=1, max_pools_total=1, max_v4_pools_per_chain=2, max_v4_pools_total=2)

    out_off, out_on = tmp_path / "off", tmp_path / "on"
    for folder in (out_off, out_on):
        folder.mkdir()
        (folder / "discovery_bsc.json").write_text(json.dumps({
            "chain": "bsc", "scan_ts": 1800000000, "eff_apr_method": "capped_legacy_sampled_k5_v1",
            "history_complete": True, "top_steady": [v3_row], "top_wash": [], "rows": [v3_row],
        }))
        (folder / "discovery_v4_bsc.json").write_text(json.dumps({
            "chain": "bsc", "scan_ts": 1800000000, "eff_apr_method": "v4_fee_growth_probe_v1", "top_v4": v4_rows,
        }))

    rec_off, = record_scan(out_off, {"ts": 1800000000, "chains": {"bsc": {}}}, cfg_off)
    assert "v4" not in rec_off

    rec_on, = record_scan(out_on, {"ts": 1800000000, "chains": {"bsc": {}}}, cfg_on)
    assert len(rec_on["v4"]) == 3 and rec_on["v4"][0]["v4_init"]["pool_id"] == v4_pid1
    summary = summarize([rec_on])
    assert any(s["list"] == "v4" and s["key"] == f"bsc:{v4_pid1}" for s in summary)

    # Selection admits default (capped at 1) AND v4 (isolated cap = 2) independently
    sel = Selection(obs_config.load(cfg_on))
    for step in range(2):
        r = {**rec_on, "scan_ts": 1800000000 + step * 7200}
        assert sel.scan(r)
    admits = sel.admissions()
    assert len([a for a in admits if a.get("track") is None]) == 1
    v4_admits = [a for a in admits if a.get("track") == "v4"]
    assert len(v4_admits) == 2 and {a["pool"] for a in v4_admits} == {f"bsc:{v4_pid1}", f"bsc:{v4_pid2}"}


# --------------------------------------------------------------------------- 5. Full E2E ObservationProcess with v4 & Infinity
@pytest.mark.parametrize("chain,protocol,quote,wrapped,ref_pool", [
    ("bsc", "pcs_infinity_cl", USDT, WBNB, REF_BSC),
    ("robinhood", "uni_v4", USDG, WETH, REF_RH),
])
def test_observation_process_e2e_v4_admission_polling_replay_and_retire(tmp_path, chain, protocol, quote, wrapped, ref_pool) -> None:
    t0 = 1_800_000_000
    clock = Clock(t0)
    rpc = FakeV4Rpc(chain, protocol, start_block=5000, start_ts=t0)
    factory_addr = "0x" + "44" * 20
    rpc.add_v3_ref(ref_pool, quote, wrapped, factory=factory_addr)

    params = _inf_params(10, 0)
    pid = (codec.pool_id_v4(quote, TOKEN_A, 500, 10, hooks.ZERO_ADDRESS) if protocol == "uni_v4"
           else codec.pool_id_infinity(quote, TOKEN_A, hooks.ZERO_ADDRESS, rpc.pm, 500, params))
    rpc.add_v4_pool(pid, quote, TOKEN_A, 500, 10, hooks.ZERO_ADDRESS, params=params)

    cfg_dir = make_cfg(
        tmp_path / "cfg",
        since="2027-01-15T00:00:00Z",
        v4_since="2027-01-15T00:00:00Z",
        min_streak=2,
        drop_streak=2,
        max_v4_pools_per_chain=2,
        max_v4_pools_total=4,
    )
    # Align chains.yaml to the test chain
    import yaml
    chains_yaml = {chain: {"dex": "pcs_v3" if chain == "bsc" else "uni_v3", "factory": factory_addr,
                           "wrapped_native": wrapped, "stables": [quote], "usd_ref_pool": ref_pool, "poll_seconds": 3}}
    (cfg_dir / "chains.yaml").write_text(yaml.safe_dump(chains_yaml))

    history_path = tmp_path / "discovery_history.jsonl"
    v4_row = {
        "key": f"{chain}:{pid}", "chain": chain, "pool": pid, "name": "Q / TOKA 0.05%", "dex": protocol,
        "category": ["v4"], "eff_apr_method": "v4_fee_growth_probe_v1", "eff_apr": 2.5, "vol_tvl": None,
        "sigma": 0.02, "price_width_24h": 0.04, "valid_sample_count": 30,
        "wash_score": None, "identity_verified": True, "identity_suspect": False, "invalidated": False,
        "v4_init": {"protocol": protocol, "pool_id": pid, "currency0": quote, "currency1": TOKEN_A,
                    "fee": 500, "tick_spacing": 10, "hooks": hooks.ZERO_ADDRESS, "parameters": params},
    }
    # 2 qualifying scans -> qualifies at t0
    for ts in (t0 - 7200, t0):
        append(history_path, {"schema": 1, "chain": chain, "scan_ts": ts, "success": True,
                              "reason": None, "steady": [], "wash": [], "v4": [v4_row]})

    class _NoRisk:
        @staticmethod
        def token_status(_rpc, _tok, _prev):
            return {"paused": False, "implementation_changed": False, "baseline": {"code_hash": "0x1"}}

    proc = ObservationProcess(
        tmp_path / "obs",
        cfg_dir=cfg_dir,
        history_path=history_path,
        rpc_factory=lambda ch, use_hyperrpc=False: rpc,
        risk_reader=_NoRisk,
        clock=clock,
    )
    try:
        st1 = proc.step()
        assert len(st1["episodes"]) == 1
        ep = st1["episodes"][0]
        assert ep["pool"] == f"{chain}:{pid}" and ep["track"] == "v4"
        assert ep["data_gap"] == [] and ep["retired_ts"] is None

        # Advance 2 hours with live v4/Infinity swaps -> verify virtual positions open & earn fees with 0 unmatched
        for step_i in range(1, 5):
            rpc.block += 100
            rpc.ts += 1800
            clock.t = rpc.ts
            for j in range(4):
                rpc.emit_v4_swap(pid, 2 * 10**20, (step_i + j) % 2 == 0, block=rpc.block - 10 + j, log_index=j)
            st = proc.step()

        ep = st["episodes"][0]
        assert ep["data_gap"] == [] and ep["fee_mismatches"] == 0
        assert ep["replay_health"][f"{chain}:{pid}"]["unmatched"] == 0
        primary_1000 = next(b for b in ep["books"] if b["arm"] == "primary" and b["scale"] == "usd1000")
        assert primary_1000["state"] == "open" and primary_1000["fees_usd"] > 0
        assert primary_1000["alpha_50_50_pct"] is not None

        # 2 missing scans -> clean retirement
        for miss_i in range(1, 3):
            rpc.block += 100
            rpc.ts += 7200
            clock.t = rpc.ts
            append(history_path, {"schema": 1, "chain": chain, "scan_ts": rpc.ts, "success": True,
                                  "reason": None, "steady": [], "wash": [], "v4": []})
            st_end = proc.step()
        assert st_end["episodes"][0]["retired_ts"] is not None
        assert st_end["episodes"][0]["retire_reason"] == "dropped"
        assert (tmp_path / "obs" / "status.md").exists()
    finally:
        proc.close()
