"""Unit tests for Uniswap v4 & PancakeSwap Infinity CL ABI/log/storage codecs."""

from __future__ import annotations

from eth_abi import encode

from lpbot.v4.codec import (
    T_INF_INITIALIZE,
    T_INF_SWAP,
    T_V4_INITIALIZE,
    T_V4_MODIFY_LIQUIDITY,
    T_V4_SWAP,
    V4_DEPLOYMENTS,
    V4InitializeEvent,
    V4ModifyLiquidityEvent,
    V4SwapEvent,
    dec_inf_get_slot0,
    dec_inf_get_tick_info,
    decode_v4_log,
    decode_v4_packed_slot0,
    decode_v4_packed_tick,
    normalize_currency,
    pool_id_infinity,
    pool_id_v4,
    v4_core_slots,
    v4_tick_bitmap_slot,
    v4_tick_info_slots,
)
from lpbot.v4.hooks import ZERO_ADDRESS


def _pad_addr(addr: str) -> str:
    return "0x" + addr[2:].lower().rjust(64, "0")


def test_verified_topics_and_deployments() -> None:
    # Cryptographically matches live BSC Infinity CL logs measured 2026-10-28 (phase2-research)
    assert T_INF_SWAP.startswith("0x04206ad2")
    assert T_V4_SWAP.startswith("0x40e9cecb")
    assert V4_DEPLOYMENTS["robinhood"]["pool_manager"] == "0x8366a39cc670b4001a1121b8f6a443a643e40951"
    assert V4_DEPLOYMENTS["bsc"]["pool_manager"] == "0xa0ffb9c1ce1fe56963b0321b32e7a0302114058b"


def test_v4_initialize_swap_modify_decode() -> None:
    c0 = "0x" + "11" * 20
    c1 = "0x" + "22" * 20
    pid = pool_id_v4(c0, c1, 500, 10, ZERO_ADDRESS)
    init_log = {
        "blockNumber": hex(1000),
        "logIndex": hex(2),
        "transactionHash": "0x" + "aa" * 32,
        "topics": [T_V4_INITIALIZE, pid, _pad_addr(c0), _pad_addr(c1)],
        "data": "0x" + encode(["uint24", "int24", "address", "uint160", "int24"], [500, 10, ZERO_ADDRESS, 1 << 96, -120]).hex(),
    }
    ev_init = decode_v4_log("uni_v4", init_log, ts=1700000000)
    assert isinstance(ev_init, V4InitializeEvent)
    assert ev_init.pool_id == pid and ev_init.fee == 500 and ev_init.tick_spacing == 10 and ev_init.tick == -120

    sender = "0x" + "33" * 20
    swap_log = {
        "blockNumber": hex(1001),
        "logIndex": hex(5),
        "transactionHash": "0x" + "bb" * 32,
        "topics": [T_V4_SWAP, pid, _pad_addr(sender)],
        "data": "0x" + encode(["int128", "int128", "uint160", "uint128", "int24", "uint24"], [-1000, 995, 1 << 96, 500000, -121, 500]).hex(),
    }
    ev_sw = decode_v4_log("uni_v4", swap_log)
    assert isinstance(ev_sw, V4SwapEvent)
    # Caller paid 1000 token0 (amount0=-1000) -> pool received +1000 token0
    assert ev_sw.amount0 == -1000 and ev_sw.pool_amount0 == 1000 and ev_sw.pool_amount1 == -995 and ev_sw.fee == 500

    mod_log = {
        "blockNumber": hex(1002),
        "logIndex": hex(1),
        "transactionHash": "0x" + "cc" * 32,
        "topics": [T_V4_MODIFY_LIQUIDITY, pid, _pad_addr(sender)],
        "data": "0x" + encode(["int24", "int24", "int256", "bytes32"], [-200, 200, -123456, b"\x00" * 32]).hex(),
    }
    ev_mod = decode_v4_log("uni_v4", mod_log)
    assert isinstance(ev_mod, V4ModifyLiquidityEvent)
    assert ev_mod.tick_lower == -200 and ev_mod.tick_upper == 200 and ev_mod.liquidity_delta == -123456


def test_infinity_initialize_and_swap_decode() -> None:
    c0, c1 = "0x" + "11" * 20, "0x" + "22" * 20
    pm = V4_DEPLOYMENTS["bsc"]["pool_manager"]
    params = (10 << 16).to_bytes(32, "big")
    pid = pool_id_infinity(c0, c1, ZERO_ADDRESS, pm, 500, params)
    init_log = {
        "blockNumber": hex(500),
        "logIndex": hex(0),
        "transactionHash": "0x" + "dd" * 32,
        "topics": [T_INF_INITIALIZE, pid, _pad_addr(c0), _pad_addr(c1)],
        "data": "0x" + encode(["address", "uint24", "bytes32", "uint160", "int24"], [ZERO_ADDRESS, 500, params, 1 << 96, 42]).hex(),
    }
    ev = decode_v4_log("pcs_infinity_cl", init_log)
    assert isinstance(ev, V4InitializeEvent) and ev.tick_spacing == 10 and ev.tick == 42

    swap_log = {
        "blockNumber": hex(501),
        "logIndex": hex(3),
        "transactionHash": "0x" + "ee" * 32,
        "topics": [T_INF_SWAP, pid, _pad_addr("0x" + "44" * 20)],
        "data": "0x" + encode(["int128", "int128", "uint160", "uint128", "int24", "uint24", "uint16"], [-5000, 4990, 1 << 96, 999999, 40, 2500, 0]).hex(),
    }
    sw = decode_v4_log("pcs_infinity_cl", swap_log)
    assert isinstance(sw, V4SwapEvent) and sw.fee == 2500 and sw.protocol_fee == 0 and sw.pool_amount0 == 5000


def test_v4_state_library_slots_and_packed_decoders() -> None:
    pid = "0x" + "12" * 32
    s0, fg0, fg1, liq = v4_core_slots(pid)
    assert int(fg0, 16) == int(s0, 16) + 1
    assert int(fg1, 16) == int(s0, 16) + 2
    assert int(liq, 16) == int(s0, 16) + 3
    t_liq, t_f0, t_f1 = v4_tick_info_slots(pid, -35400)
    assert int(t_f0, 16) == int(t_liq, 16) + 1 and int(t_f1, 16) == int(t_liq, 16) + 2
    assert v4_tick_bitmap_slot(pid, -10).startswith("0x") and len(v4_tick_bitmap_slot(pid, -10)) == 66

    # Negative tick packed into Slot0 word
    tick_neg = -34609
    sp_val = 14032891791250105721047354754
    packed = sp_val | ((tick_neg & 0xFFFFFF) << 160) | (0 << 184) | (500 << 208)
    sp, tick, pfee, lpfee = decode_v4_packed_slot0(hex(packed))
    assert (sp, tick, pfee, lpfee) == (sp_val, tick_neg, 0, 500)

    # Negative liquidityNet packed into tick word
    lg = 10**18
    ln = -5 * 10**17
    liq_word = lg | ((ln & ((1 << 128) - 1)) << 128)
    ti = decode_v4_packed_tick(hex(liq_word), hex(123), hex(456))
    assert ti.liquidity_gross == lg and ti.liquidity_net == ln and ti.initialized
    assert ti.fee_growth_outside0_x128 == 123 and ti.fee_growth_outside1_x128 == 456

    # Infinity view decoders
    inf_s0 = "0x" + encode(["uint160", "int24", "uint24", "uint24"], [sp_val, tick_neg, 0, 500]).hex()
    assert dec_inf_get_slot0(inf_s0) == (sp_val, tick_neg, 0, 500)
    inf_ti = "0x" + encode(["uint128", "int128", "uint256", "uint256"], [lg, ln, 11, 22]).hex()
    ti2 = dec_inf_get_tick_info(inf_ti)
    assert ti2.liquidity_gross == lg and ti2.liquidity_net == ln and ti2.fee_growth_outside0_x128 == 11

    # Native currency sentinel normalization
    weth = "0x0bd7d308f8e1639fab988df18a8011f41eacad73"
    assert normalize_currency(ZERO_ADDRESS, weth) == weth
    assert normalize_currency("0xABCDEF" + "0" * 34, weth) == ("0xabcdef" + "0" * 34)
