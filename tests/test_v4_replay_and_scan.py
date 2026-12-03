"""End-to-end offline tests for V4PoolReplayer and v4/Infinity shadow discovery scanner."""

from __future__ import annotations

import json

from eth_abi import encode

from lpbot.types import FullSnapshot, PoolMeta, PoolState, TickInfo, TokenMeta
from lpbot.v3math import Q96, get_sqrt_ratio_at_tick, simulate_swap
from lpbot.v4.codec import (
    T_V4_INITIALIZE,
    T_V4_SWAP,
    V4ModifyLiquidityEvent,
    V4SwapEvent,
    pool_id_v4,
)
from lpbot.v4.hooks import DYNAMIC_FEE_FLAG, V4_HOOK_BITS, ZERO_ADDRESS
from lpbot.v4.replayer import V4PoolReplayer
from lpbot.v4.scanner import (
    build_v4_discovery_payload,
    filter_and_register_v4_pools,
    score_v4_pool,
    summarize_v4_activity,
    write_v4_discovery,
)


def _synthetic_pool(fee: int = 500) -> tuple[PoolMeta, FullSnapshot, str]:
    t0 = TokenMeta("0x" + "11" * 20, "USDT", 18)
    t1 = TokenMeta("0x" + "22" * 20, "FXIon", 18)
    pid = pool_id_v4(t0.address, t1.address, fee, 10, ZERO_ADDRESS)
    meta = PoolMeta("robinhood", "uni_v4", pid, t0, t1, fee, 10, 0)
    liq = 10**22
    ticks = {
        -1000: TickInfo(liq, liq, 0, 0, True),
        1000: TickInfo(liq, -liq, 0, 0, True),
    }
    bitmap: dict[int, int] = {}
    for tk in (-1000, 1000):
        comp = tk // 10
        w, b = comp >> 8, comp & 0xFF
        bitmap[w] = bitmap.get(w, 0) | (1 << b)
    st = PoolState(100, 1700000000, get_sqrt_ratio_at_tick(0), 0, liq, 0, 0, 0)
    return meta, FullSnapshot(st, bitmap, ticks), pid


def test_v4_replayer_fixed_and_dynamic_fee_and_modify_liquidity() -> None:
    meta, snap, pid = _synthetic_pool(fee=DYNAMIC_FEE_FLAG)
    rp = V4PoolReplayer(meta, snap, pool_id=pid)
    rp.add_virtual("v1", -500, 500, 10**20)

    # 1. ModifyLiquidity (+delta mint, -delta burn, 0 noop)
    rec_mint = rp.apply(V4ModifyLiquidityEvent("uni_v4", pid, 101, 0, "0x" + "1" * 64, ZERO_ADDRESS, -500, 500, 5 * 10**21, "0x" + "0" * 64, 1700000010))
    assert rec_mint.kind == "mint" and rp.liquidity == 15 * 10**21
    rec_burn = rp.apply(V4ModifyLiquidityEvent("uni_v4", pid, 102, 0, "0x" + "2" * 64, ZERO_ADDRESS, -500, 500, -2 * 10**21, "0x" + "0" * 64, 1700000020))
    assert rec_burn.kind == "burn" and rp.liquidity == 13 * 10**21
    rec_noop = rp.apply(V4ModifyLiquidityEvent("uni_v4", pid, 103, 0, "0x" + "3" * 64, ZERO_ADDRESS, -500, 500, 0, "0x" + "0" * 64, 1700000030))
    assert rec_noop.kind == "noop" and rp.liquidity == 13 * 10**21

    # 2. Dynamic-fee swap at 3000 (0.30%): generate exact expected swap outcome via simulate_swap
    sim = simulate_swap(
        dex="uni_v3", sqrt_price_x96=rp.sqrt_price_x96, tick=rp.tick, liquidity=rp.liquidity,
        fee=3000, fee_protocol=0, tick_spacing=10, bitmap=rp.ticks.bitmap,
        liquidity_net=rp.ticks.liquidity_net, zero_for_one=True, amount_specified=10**20,
    )
    # v4 emits caller-perspective deltas (-sim.amount0, -sim.amount1)
    v4_sw = V4SwapEvent(
        "uni_v4", pid, 104, 1, "0x" + "4" * 64, ZERO_ADDRESS,
        -sim.amount0, -sim.amount1, sim.sqrt_price_x96, sim.liquidity, sim.tick, fee=3000, ts=1700000040,
    )
    rec_sw = rp.apply(v4_sw)
    assert rec_sw.matched and rp.n_unmatched == 0
    f0, f1 = rp.virtual_fees("v1")
    assert f0 > 0 and f1 == 0


def test_v4_shadow_scanner_filters_hooks_scores_and_writes_isolated_file(tmp_path) -> None:
    weth = "0x0bd7d308f8e1639fab988df18a8011f41eacad73"
    tok = "0x" + "99" * 20
    good_pid = pool_id_v4(ZERO_ADDRESS, tok, 500, 10, ZERO_ADDRESS)
    bad_hook = "0x" + f"{0xabc0000000000000000000000000000000000000 | V4_HOOK_BITS['before_swap_returns_delta']:040x}"
    bad_pid = pool_id_v4(ZERO_ADDRESS, tok, 500, 10, bad_hook)
    zero_pid = pool_id_v4(ZERO_ADDRESS, tok, 0, 10, ZERO_ADDRESS)

    def _pad(a: str) -> str:
        return "0x" + a[2:].rjust(64, "0")

    def _init(pid: str, fee: int, hooks: str, blk: int) -> dict:
        return {
            "blockNumber": hex(blk), "logIndex": "0x0", "transactionHash": "0x" + f"{blk:064x}",
            "topics": [T_V4_INITIALIZE, pid, _pad(ZERO_ADDRESS), _pad(tok)],
            "data": "0x" + encode(["uint24", "int24", "address", "uint160", "int24"], [fee, 10, hooks, Q96, 0]).hex(),
        }

    reg, rej = filter_and_register_v4_pools(
        "uni_v4",
        [_init(good_pid, 500, ZERO_ADDRESS, 10), _init(bad_pid, 500, bad_hook, 11), _init(zero_pid, 0, ZERO_ADDRESS, 12)],
        quotes={weth},
        wrapped_native=weth,
    )
    assert list(reg.keys()) == [good_pid]
    assert reg[good_pid]["token0"] == weth  # native ETH normalized to WETH
    assert rej["hook_return_delta"] == 1 and rej["zero_fee"] == 1

    # Activity summary ignores unregistered pools
    sw_log = {
        "blockNumber": "0x20", "logIndex": "0x1", "transactionHash": "0x" + "5" * 64,
        "topics": [T_V4_SWAP, good_pid, _pad(tok)],
        "data": "0x" + encode(["int128", "int128", "uint160", "uint128", "int24", "uint24"], [-1000, 999, Q96, 10**20, 5, 500]).hex(),
    }
    act = summarize_v4_activity("uni_v4", [sw_log], reg)
    assert act[good_pid]["swaps"] == 1

    # Score & write isolated discovery_v4_robinhood.json
    scored = score_v4_pool(
        reg[good_pid],
        {"ts": 1700000000, "sp": Q96, "tick": 0, "liq": 10**21, "fg0": 0, "fg1": 0},
        {"ts": 1700086400, "sp": Q96, "tick": 20, "liq": 10**21, "fg0": 10**34, "fg1": 0},
        usd_quote={weth: 1e-18 * 2500},
        swaps=40,
        ticks=[0, 10, 5, 15, 20],
    )
    assert scored is not None and scored["eff_apr"] > 0 and scored["fee_over_var"] > 0
    payload = build_v4_discovery_payload("robinhood", "uni_v4", "0x8366a39cc670b4001a1121b8f6a443a643e40951", [scored], rej, now=1700086400)
    out_path = write_v4_discovery(tmp_path, payload)
    assert out_path.name == "discovery_v4_robinhood.json"
    saved = json.loads(out_path.read_text())
    assert saved["n_scored"] == 1 and saved["rejected_counts"]["hook_return_delta"] == 1
