"""Minimal ABI layer for v3-family pools (Uniswap v3, PancakeSwap v3), QuoterV2, Multicall3, ERC20.

Selectors/topics are derived from signatures with keccak at import time (no hand-copied hex).
"""
from __future__ import annotations

from Crypto.Hash import keccak
from eth_abi import decode, encode

from lpbot.types import BurnEvent, MintEvent, PoolState, QuoteCase, SwapEvent, TickInfo


def keccak_hex(text: str | bytes) -> str:
    h = keccak.new(digest_bits=256)
    h.update(text.encode() if isinstance(text, str) else text)
    return "0x" + h.hexdigest()


def selector(sig: str) -> str:
    return keccak_hex(sig)[:10]


def topic(sig: str) -> str:
    return keccak_hex(sig)


# ----------------------------------------------------------------------------- pool events
SIG_SWAP_UNI = "Swap(address,address,int256,int256,uint160,uint128,int24)"
SIG_SWAP_PCS = "Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)"
SIG_MINT = "Mint(address,address,int24,int24,uint128,uint256,uint256)"
SIG_BURN = "Burn(address,int24,int24,uint128,uint256,uint256)"
SIG_COLLECT = "Collect(address,address,int24,int24,uint128,uint128)"
T_SWAP_UNI = topic(SIG_SWAP_UNI)
T_SWAP_PCS = topic(SIG_SWAP_PCS)
T_MINT = topic(SIG_MINT)
T_BURN = topic(SIG_BURN)
T_COLLECT = topic(SIG_COLLECT)
T_ERC20_TRANSFER = topic("Transfer(address,address,uint256)")

# ----------------------------------------------------------------------------- pool views
SEL = {name: selector(sig) for name, sig in {
    "slot0": "slot0()", "liquidity": "liquidity()", "fee": "fee()", "tickSpacing": "tickSpacing()",
    "token0": "token0()", "token1": "token1()", "factory": "factory()",
    "feeGrowthGlobal0X128": "feeGrowthGlobal0X128()", "feeGrowthGlobal1X128": "feeGrowthGlobal1X128()",
    "tickBitmap": "tickBitmap(int16)", "ticks": "ticks(int24)",
    "symbol": "symbol()", "decimals": "decimals()", "balanceOf": "balanceOf(address)",
    "quoteExactInputSingle": "quoteExactInputSingle((address,address,uint256,uint24,uint160))",
    "aggregate3": "aggregate3((address,bool,bytes)[])",
    "getBlockNumber": "getBlockNumber()", "getCurrentBlockTimestamp": "getCurrentBlockTimestamp()",
    "arbBlockNumber": "arbBlockNumber()",
}.items()}

MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"
ARBSYS = "0x0000000000000000000000000000000000000064"


def _h(b: bytes) -> str:
    return "0x" + b.hex()


def _b(h: str) -> bytes:
    return bytes.fromhex(h[2:] if h.startswith("0x") else h)


def enc_call(sel_name: str, types: list[str] | None = None, args: list | None = None) -> str:
    data = SEL[sel_name]
    if types:
        data += encode(types, args).hex()
    return data


def call_tick_bitmap(word: int) -> str:
    return enc_call("tickBitmap", ["int16"], [word])


def call_ticks(tick: int) -> str:
    return enc_call("ticks", ["int24"], [tick])


def call_quote(token_in: str, token_out: str, amount_in: int, fee: int, limit: int = 0) -> str:
    return enc_call("quoteExactInputSingle", ["(address,address,uint256,uint24,uint160)"],
                    [(token_in, token_out, amount_in, fee, limit)])


def dec_slot0(ret: str) -> tuple[int, int, int]:
    """-> (sqrtPriceX96, tick, feeProtocol). Works for uni (uint8) and pcs (uint32) feeProtocol."""
    v = decode(["uint160", "int24", "uint16", "uint16", "uint16", "uint256", "bool"], _b(ret))
    return v[0], v[1], v[5]


def dec_uint(ret: str) -> int:
    return decode(["uint256"], _b(ret))[0]


def dec_address(ret: str) -> str:
    return decode(["address"], _b(ret))[0].lower()


def dec_string(ret: str) -> str:
    raw = _b(ret)
    try:
        return decode(["string"], raw)[0]
    except Exception:  # noqa: BLE001 - bytes32 symbols
        return raw.rstrip(b"\x00").decode(errors="replace")


def dec_ticks(ret: str) -> TickInfo:
    v = decode(["uint128", "int128", "uint256", "uint256", "int56", "uint160", "uint32", "bool"], _b(ret))
    return TickInfo(liquidity_gross=v[0], liquidity_net=v[1], fee_growth_outside0_x128=v[2],
                    fee_growth_outside1_x128=v[3], initialized=v[7])


def dec_quote(ok: bool, ret: str, zero_for_one: bool, amount_in: int) -> QuoteCase:
    if not ok or len(_b(ret)) < 128:
        return QuoteCase(zero_for_one, amount_in, None, None, None)
    v = decode(["uint256", "uint160", "uint32", "uint256"], _b(ret))
    return QuoteCase(zero_for_one, amount_in, v[0], v[1], v[2])


# ----------------------------------------------------------------------------- multicall3
def enc_aggregate3(calls: list[tuple[str, bool, str]]) -> str:
    return enc_call("aggregate3", ["(address,bool,bytes)[]"], [[(t, f, _b(d)) for t, f, d in calls]])


def dec_aggregate3(ret: str) -> list[tuple[bool, str]]:
    (res,) = decode(["(bool,bytes)[]"], _b(ret))
    return [(ok, _h(data)) for ok, data in res]


# ----------------------------------------------------------------------------- log decoding
def _topic_int24(t: str) -> int:
    v = int(t, 16) & ((1 << 24) - 1)
    return v - (1 << 24) if v >= 1 << 23 else v


def _topic_addr(t: str) -> str:
    return "0x" + t[-40:].lower()


def decode_pool_log(log: dict, ts: int | None = None) -> SwapEvent | MintEvent | BurnEvent | None:
    """Decode a raw eth_getLogs entry from a v3-family pool. Returns None for other events."""
    t0 = log["topics"][0].lower()
    blk, li, tx = int(log["blockNumber"], 16), int(log["logIndex"], 16), log["transactionHash"].lower()
    data = _b(log["data"])
    if t0 == T_SWAP_UNI:
        a0, a1, sp, liq, tick = decode(["int256", "int256", "uint160", "uint128", "int24"], data)
        return SwapEvent(blk, li, tx, a0, a1, sp, liq, tick, ts)
    if t0 == T_SWAP_PCS:
        a0, a1, sp, liq, tick, pf0, pf1 = decode(["int256", "int256", "uint160", "uint128", "int24", "uint128", "uint128"], data)
        return SwapEvent(blk, li, tx, a0, a1, sp, liq, tick, ts, pf0, pf1)
    if t0 == T_MINT:
        _sender, amt, a0, a1 = decode(["address", "uint128", "uint256", "uint256"], data)
        return MintEvent(blk, li, tx, _topic_addr(log["topics"][1]), _topic_int24(log["topics"][2]),
                         _topic_int24(log["topics"][3]), amt, a0, a1, ts)
    if t0 == T_BURN:
        amt, a0, a1 = decode(["uint128", "uint256", "uint256"], data)
        return BurnEvent(blk, li, tx, _topic_addr(log["topics"][1]), _topic_int24(log["topics"][2]),
                         _topic_int24(log["topics"][3]), amt, a0, a1, ts)
    return None


def pool_state_from_calls(block: int, ts: int, slot0_ret: str, liq_ret: str, fg0_ret: str, fg1_ret: str) -> PoolState:
    sp, tick, fp = dec_slot0(slot0_ret)
    return PoolState(block, ts, sp, tick, dec_uint(liq_ret), dec_uint(fg0_ret), dec_uint(fg1_ret), fp)
