"""ABI, PoolId, log decoding, and storage/view codecs for Uniswap v4 and PancakeSwap Infinity CL."""
from __future__ import annotations

from dataclasses import dataclass

from eth_abi import decode, encode

from lpbot.chain.abi import keccak_hex, selector, topic
from lpbot.types import TickInfo
from lpbot.v4.hooks import ZERO_ADDRESS, decode_infinity_parameters

# Verified on-chain deployments (verified on-chain).
V4_DEPLOYMENTS: dict[str, dict] = {
    "robinhood": {
        "protocol": "uni_v4",
        "pool_manager": "0x8366a39cc670b4001a1121b8f6a443a643e40951",
    },
    "bsc": {
        "protocol": "pcs_infinity_cl",
        "pool_manager": "0xa0ffb9c1ce1fe56963b0321b32e7a0302114058b",
        "vault": "0x238a358808379702088667322f80ac48bad5e6c4",
    },
}

# Event signatures (verified cryptographically against on-chain logs).
SIG_V4_INITIALIZE = "Initialize(bytes32,address,address,uint24,int24,address,uint160,int24)"
SIG_V4_SWAP = "Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)"
SIG_V4_MODIFY_LIQUIDITY = "ModifyLiquidity(bytes32,address,int24,int24,int256,bytes32)"

SIG_INF_INITIALIZE = "Initialize(bytes32,address,address,address,uint24,bytes32,uint160,int24)"
SIG_INF_SWAP = "Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24,uint16)"
SIG_INF_MODIFY_LIQUIDITY = SIG_V4_MODIFY_LIQUIDITY

T_V4_INITIALIZE = topic(SIG_V4_INITIALIZE)
T_V4_SWAP = topic(SIG_V4_SWAP)
T_V4_MODIFY_LIQUIDITY = topic(SIG_V4_MODIFY_LIQUIDITY)

T_INF_INITIALIZE = topic(SIG_INF_INITIALIZE)
T_INF_SWAP = topic(SIG_INF_SWAP)
T_INF_MODIFY_LIQUIDITY = T_V4_MODIFY_LIQUIDITY

# Uniswap v4 StateLibrary storage slot layout (PoolManager.pools mapping is at slot 6).
V4_POOLS_SLOT = 6
V4_FEE_GROWTH_GLOBAL0_OFFSET = 1
V4_FEE_GROWTH_GLOBAL1_OFFSET = 2
V4_LIQUIDITY_OFFSET = 3
V4_TICKS_OFFSET = 4
V4_TICK_BITMAP_OFFSET = 5

SEL_V4 = {
    "extsload_one": selector("extsload(bytes32)"),
    "extsload_many": selector("extsload(bytes32[])"),
    "inf_getSlot0": selector("getSlot0(bytes32)"),
    "inf_getLiquidity": selector("getLiquidity(bytes32)"),
    "inf_getFeeGrowthGlobals": selector("getFeeGrowthGlobals(bytes32)"),
    "inf_getPoolTickInfo": selector("getPoolTickInfo(bytes32,int24)"),
    "inf_getPoolBitmapInfo": selector("getPoolBitmapInfo(bytes32,int16)"),
    "inf_poolIdToPoolKey": selector("poolIdToPoolKey(bytes32)"),
}


def is_v4_dex(dex: str | None) -> bool:
    return dex in ("uni_v4", "pcs_infinity_cl")


def is_v4_pool_id(pool: str | None) -> bool:
    return isinstance(pool, str) and len(pool) == 66 and pool.startswith("0x")


def v4_swap_and_modify_topics(protocol: str) -> list[str]:
    if protocol == "uni_v4":
        return [T_V4_SWAP, T_V4_MODIFY_LIQUIDITY]
    if protocol == "pcs_infinity_cl":
        return [T_INF_SWAP, T_INF_MODIFY_LIQUIDITY]
    raise ValueError(f"unsupported v4 protocol: {protocol!r}")


def _b(hex_str: str) -> bytes:
    return bytes.fromhex(hex_str[2:] if hex_str.startswith("0x") else hex_str)


def _topic_addr(t: str) -> str:
    return "0x" + t[-40:].lower()


def _topic_bytes32(t: str) -> str:
    raw = t[2:] if t.startswith("0x") else t
    return "0x" + raw.lower().rjust(64, "0")


def normalize_currency(currency: str, wrapped_native: str) -> str:
    """Map v4/Infinity native currency sentinel (address(0)) to chain wrapped native for pricing."""
    c = currency.lower()
    return wrapped_native.lower() if c == ZERO_ADDRESS else c


def pool_id_v4(currency0: str, currency1: str, fee: int, tick_spacing: int, hooks: str) -> str:
    """Compute Uniswap v4 PoolId = keccak256(abi.encode(PoolKey))."""
    encoded = encode(
        ["address", "address", "uint24", "int24", "address"],
        [currency0, currency1, fee, tick_spacing, hooks],
    )
    return keccak_hex(encoded)


def pool_id_infinity(
    currency0: str,
    currency1: str,
    hooks: str,
    pool_manager: str,
    fee: int,
    parameters: str | bytes,
) -> str:
    """Compute PancakeSwap Infinity CL PoolId = keccak256(abi.encode(PoolKey))."""
    p_bytes = _b(parameters) if isinstance(parameters, str) else bytes(parameters)
    encoded = encode(
        ["address", "address", "address", "address", "uint24", "bytes32"],
        [currency0, currency1, hooks, pool_manager, fee, p_bytes],
    )
    return keccak_hex(encoded)


# ----------------------------------------------------------------------------- events
@dataclass(frozen=True)
class V4InitializeEvent:
    protocol: str
    pool_id: str
    currency0: str
    currency1: str
    fee: int
    tick_spacing: int
    hooks: str
    sqrt_price_x96: int
    tick: int
    block: int
    log_index: int
    tx: str
    parameters: str | None = None
    ts: int | None = None


@dataclass(frozen=True)
class V4SwapEvent:
    """Raw v4/Infinity Swap event.

    Note sign convention: v4/Infinity emit caller-perspective BalanceDelta
    (amount0 < 0 when swapper pays token0 into the pool, opposite of v3).
    `pool_amount0` / `pool_amount1` return v3 pool-perspective amounts.
    """
    protocol: str
    pool_id: str
    block: int
    log_index: int
    tx: str
    sender: str
    amount0: int
    amount1: int
    sqrt_price_x96: int
    liquidity: int
    tick: int
    fee: int
    protocol_fee: int = 0
    ts: int | None = None

    @property
    def pool_amount0(self) -> int:
        return -self.amount0

    @property
    def pool_amount1(self) -> int:
        return -self.amount1


@dataclass(frozen=True)
class V4ModifyLiquidityEvent:
    protocol: str
    pool_id: str
    block: int
    log_index: int
    tx: str
    sender: str
    tick_lower: int
    tick_upper: int
    liquidity_delta: int
    salt: str
    ts: int | None = None


def decode_v4_log(
    protocol: str,
    log: dict,
    ts: int | None = None,
) -> V4InitializeEvent | V4SwapEvent | V4ModifyLiquidityEvent | None:
    """Decode a raw eth_getLogs entry from Uniswap v4 PoolManager or Infinity CLPoolManager."""
    topics = log.get("topics") or []
    if len(topics) < 2:
        return None
    t0 = topics[0].lower()
    pool_id = _topic_bytes32(topics[1])
    blk = int(log["blockNumber"], 16) if isinstance(log["blockNumber"], str) else int(log["blockNumber"])
    li = int(log["logIndex"], 16) if isinstance(log["logIndex"], str) else int(log["logIndex"])
    tx = (log.get("transactionHash") or "").lower()
    data = _b(log["data"])

    if t0 == T_V4_MODIFY_LIQUIDITY:
        sender = _topic_addr(topics[2]) if len(topics) >= 3 else ZERO_ADDRESS
        tl, tu, delta, salt = decode(["int24", "int24", "int256", "bytes32"], data)
        return V4ModifyLiquidityEvent(protocol, pool_id, blk, li, tx, sender, tl, tu, delta, "0x" + salt.hex(), ts)

    if protocol == "uni_v4":
        if t0 == T_V4_INITIALIZE:
            c0, c1 = _topic_addr(topics[2]), _topic_addr(topics[3])
            fee, spacing, hooks, sp, tick = decode(["uint24", "int24", "address", "uint160", "int24"], data)
            return V4InitializeEvent(protocol, pool_id, c0, c1, fee, spacing, hooks.lower(), sp, tick, blk, li, tx, None, ts)
        if t0 == T_V4_SWAP:
            sender = _topic_addr(topics[2])
            a0, a1, sp, liq, tick, fee = decode(["int128", "int128", "uint160", "uint128", "int24", "uint24"], data)
            return V4SwapEvent(protocol, pool_id, blk, li, tx, sender, a0, a1, sp, liq, tick, fee, 0, ts)
        return None

    if protocol == "pcs_infinity_cl":
        if t0 == T_INF_INITIALIZE:
            c0, c1 = _topic_addr(topics[2]), _topic_addr(topics[3])
            hooks, fee, params, sp, tick = decode(["address", "uint24", "bytes32", "uint160", "int24"], data)
            params_hex = "0x" + params.hex()
            spacing, _ = decode_infinity_parameters(params_hex)
            return V4InitializeEvent(protocol, pool_id, c0, c1, fee, spacing, hooks.lower(), sp, tick, blk, li, tx, params_hex, ts)
        if t0 == T_INF_SWAP:
            sender = _topic_addr(topics[2])
            a0, a1, sp, liq, tick, fee, pfee = decode(
                ["int128", "int128", "uint160", "uint128", "int24", "uint24", "uint16"], data
            )
            return V4SwapEvent(protocol, pool_id, blk, li, tx, sender, a0, a1, sp, liq, tick, fee, pfee, ts)
        return None

    raise ValueError(f"unsupported v4 protocol: {protocol!r}")


# ----------------------------------------------------------------------------- v4 StateLibrary storage slots
def _slot_hex(slot_int: int) -> str:
    return "0x" + slot_int.to_bytes(32, "big").hex()


def v4_pool_state_slot(pool_id: str, pools_slot: int = V4_POOLS_SLOT) -> int:
    """StateLibrary._getPoolStateSlot(poolId) = keccak256(abi.encodePacked(poolId, POOLS_SLOT))."""
    raw = encode(["bytes32", "uint256"], [_b(pool_id), pools_slot])
    return int(keccak_hex(raw), 16)


def v4_core_slots(pool_id: str, pools_slot: int = V4_POOLS_SLOT) -> tuple[str, str, str, str]:
    """Return hex storage slots for (slot0, feeGrowthGlobal0X128, feeGrowthGlobal1X128, liquidity)."""
    base = v4_pool_state_slot(pool_id, pools_slot)
    return (
        _slot_hex(base),
        _slot_hex(base + V4_FEE_GROWTH_GLOBAL0_OFFSET),
        _slot_hex(base + V4_FEE_GROWTH_GLOBAL1_OFFSET),
        _slot_hex(base + V4_LIQUIDITY_OFFSET),
    )


def v4_tick_info_slots(pool_id: str, tick: int, pools_slot: int = V4_POOLS_SLOT) -> tuple[str, str, str]:
    """Return hex slots for tick (packed_liq, feeGrowthOutside0X128, feeGrowthOutside1X128)."""
    ticks_mapping = v4_pool_state_slot(pool_id, pools_slot) + V4_TICKS_OFFSET
    base = int(keccak_hex(encode(["int24", "uint256"], [tick, ticks_mapping])), 16)
    return _slot_hex(base), _slot_hex(base + 1), _slot_hex(base + 2)


def v4_tick_bitmap_slot(pool_id: str, word_pos: int, pools_slot: int = V4_POOLS_SLOT) -> str:
    bitmap_mapping = v4_pool_state_slot(pool_id, pools_slot) + V4_TICK_BITMAP_OFFSET
    return keccak_hex(encode(["int16", "uint256"], [word_pos, bitmap_mapping]))


def decode_v4_packed_slot0(word_hex: str) -> tuple[int, int, int, int]:
    """Decode Uniswap v4 Slot0 packed word -> (sqrtPriceX96, tick, protocolFee, lpFee)."""
    v = int(word_hex, 16)
    sp = v & ((1 << 160) - 1)
    raw_tick = (v >> 160) & ((1 << 24) - 1)
    tick = raw_tick - (1 << 24) if raw_tick >= (1 << 23) else raw_tick
    protocol_fee = (v >> 184) & ((1 << 24) - 1)
    lp_fee = (v >> 208) & ((1 << 24) - 1)
    return sp, tick, protocol_fee, lp_fee


def decode_v4_packed_tick(liq_word_hex: str, fgo0_hex: str, fgo1_hex: str) -> TickInfo:
    """Decode v4 tick slots -> TickInfo."""
    v = int(liq_word_hex, 16)
    liq_gross = v & ((1 << 128) - 1)
    raw_net = (v >> 128) & ((1 << 128) - 1)
    liq_net = raw_net - (1 << 128) if raw_net >= (1 << 127) else raw_net
    return TickInfo(
        liquidity_gross=liq_gross,
        liquidity_net=liq_net,
        fee_growth_outside0_x128=int(fgo0_hex, 16),
        fee_growth_outside1_x128=int(fgo1_hex, 16),
        initialized=liq_gross > 0,
    )


def enc_v4_extsload(slot_hex: str) -> str:
    return SEL_V4["extsload_one"] + encode(["bytes32"], [_b(slot_hex)]).hex()


def enc_v4_extsload_many(slots_hex: list[str]) -> str:
    return SEL_V4["extsload_many"] + encode(["bytes32[]"], [[_b(s) for s in slots_hex]]).hex()


def dec_v4_extsload_many(ret_hex: str) -> list[str]:
    (words,) = decode(["bytes32[]"], _b(ret_hex))
    return ["0x" + w.hex() for w in words]


# ----------------------------------------------------------------------------- Infinity CL view codecs
def enc_inf_get_slot0(pool_id: str) -> str:
    return SEL_V4["inf_getSlot0"] + encode(["bytes32"], [_b(pool_id)]).hex()


def dec_inf_get_slot0(ret_hex: str) -> tuple[int, int, int, int]:
    """-> (sqrtPriceX96, tick, protocolFee, lpFee)."""
    sp, tick, pfee, lpfee = decode(["uint160", "int24", "uint24", "uint24"], _b(ret_hex))
    return sp, tick, pfee, lpfee


def enc_inf_get_liquidity(pool_id: str) -> str:
    return SEL_V4["inf_getLiquidity"] + encode(["bytes32"], [_b(pool_id)]).hex()


def enc_inf_get_fee_growth(pool_id: str) -> str:
    return SEL_V4["inf_getFeeGrowthGlobals"] + encode(["bytes32"], [_b(pool_id)]).hex()


def dec_inf_get_fee_growth(ret_hex: str) -> tuple[int, int]:
    fg0, fg1 = decode(["uint256", "uint256"], _b(ret_hex))
    return fg0, fg1


def enc_inf_get_tick_info(pool_id: str, tick: int) -> str:
    return SEL_V4["inf_getPoolTickInfo"] + encode(["bytes32", "int24"], [_b(pool_id), tick]).hex()


def dec_inf_get_tick_info(ret_hex: str) -> TickInfo:
    lg, ln, fgo0, fgo1 = decode(["uint128", "int128", "uint256", "uint256"], _b(ret_hex))
    return TickInfo(liquidity_gross=lg, liquidity_net=ln, fee_growth_outside0_x128=fgo0,
                    fee_growth_outside1_x128=fgo1, initialized=lg > 0)


def enc_inf_get_bitmap(pool_id: str, word_pos: int) -> str:
    return SEL_V4["inf_getPoolBitmapInfo"] + encode(["bytes32", "int16"], [_b(pool_id), word_pos]).hex()


def enc_inf_pool_id_to_pool_key(pool_id: str) -> str:
    return SEL_V4["inf_poolIdToPoolKey"] + encode(["bytes32"], [_b(pool_id)]).hex()


def dec_inf_pool_id_to_pool_key(ret_hex: str) -> tuple[str, str, str, str, int, str]:
    """-> (currency0, currency1, hooks, poolManager, fee, parameters_hex)."""
    c0, c1, hk, pm, fee, params = decode(
        ["address", "address", "address", "address", "uint24", "bytes32"], _b(ret_hex)
    )
    return c0.lower(), c1.lower(), hk.lower(), pm.lower(), int(fee), "0x" + params.hex()
