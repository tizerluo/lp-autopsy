"""Atomic pool snapshots via Multicall3.aggregate3 (one eth_call = one block).

The first two sub-calls return (L2 block number, block timestamp) so every snapshot is self-describing even though
public RPCs are load-balanced and do not serve historical state.
"""
from __future__ import annotations

import math

from lpbot.chain import abi
from lpbot.chain.rpc import CHAINS, Rpc
from lpbot.types import FullSnapshot, PoolMeta, PoolState, QuoteCase, TokenMeta

MIN_TICK, MAX_TICK = -887272, 887272


def _head_calls(chain: str) -> list[tuple[str, bool, str]]:
    blk = (abi.ARBSYS, False, abi.SEL["arbBlockNumber"]) if CHAINS[chain].l2_block_via_arbsys \
        else (abi.MULTICALL3, False, abi.SEL["getBlockNumber"])
    return [blk, (abi.MULTICALL3, False, abi.SEL["getCurrentBlockTimestamp"])]


def _state_calls(pool: str) -> list[tuple[str, bool, str]]:
    return [(pool, False, abi.SEL["slot0"]), (pool, False, abi.SEL["liquidity"]),
            (pool, False, abi.SEL["feeGrowthGlobal0X128"]), (pool, False, abi.SEL["feeGrowthGlobal1X128"])]


def aggregate(rpc: Rpc, calls: list[tuple[str, bool, str]]) -> tuple[int, int, list[tuple[bool, str]]]:
    res = abi.dec_aggregate3(rpc.eth_call(abi.MULTICALL3, abi.enc_aggregate3(_head_calls(rpc.chain) + calls)))
    return abi.dec_uint(res[0][1]), abi.dec_uint(res[1][1]), res[2:]


def pool_meta(rpc: Rpc, dex: str, pool: str) -> PoolMeta:
    names = ["token0", "token1", "fee", "tickSpacing", "slot0"]
    _, _, r = aggregate(rpc, [(pool, False, abi.SEL[n]) for n in names])
    t0, t1 = abi.dec_address(r[0][1]), abi.dec_address(r[1][1])
    _, _, tr = aggregate(rpc, [(t, True, abi.SEL[n]) for t in (t0, t1) for n in ("symbol", "decimals")])
    toks = [TokenMeta(t, abi.dec_string(tr[2 * i][1]) if tr[2 * i][0] else "?",
                      abi.dec_uint(tr[2 * i + 1][1])) for i, t in enumerate((t0, t1))]
    return PoolMeta(rpc.chain, pool.lower(), dex, toks[0], toks[1], abi.dec_uint(r[2][1]),
                    abi.dec_uint(r[3][1]), abi.dec_slot0(r[4][1])[2])


def checkpoint(rpc: Rpc, pools: list[str]) -> list[PoolState]:
    """Cheap state of several pools of one chain at one block."""
    calls = [c for p in pools for c in _state_calls(p)]
    blk, ts, r = aggregate(rpc, calls)
    return [abi.pool_state_from_calls(blk, ts, *[x[1] for x in r[4 * i:4 * i + 4]]) for i in range(len(pools))]


def bitmap_words(tick: int, spacing: int, down_ticks: int = 9200, up_ticks: int = 9200) -> list[int]:
    """Word indexes covering [tick - down_ticks, tick + up_ticks] (default ~ -60% .. +150% price)."""
    lo = max(MIN_TICK, tick - down_ticks) // spacing >> 8
    hi = min(MAX_TICK, tick + up_ticks) // spacing >> 8
    return list(range(lo, hi + 1))


def initialized_ticks(bitmap: dict[int, int], spacing: int) -> list[int]:
    out = []
    for w, bits in bitmap.items():
        b = 0
        while bits:
            if bits & 1:
                out.append(((w << 8) + b) * spacing)
            bits >>= 1
            b += 1
    return sorted(out)


def quote_sizes(meta: PoolMeta, state: PoolState, moves=(1e-4, 1e-3, 1e-2, 5e-2, 2e-1)) -> list[tuple[bool, int]]:
    """Input amounts that would move price by ~`moves` at constant active L (so larger ones cross ticks)."""
    s = state.sqrt_price_x96 / 2 ** 96
    L = max(state.liquidity, 1)
    out = []
    for m in moves:
        s_dn, s_up = s * math.sqrt(1 - m), s * math.sqrt(1 + m)
        out.append((True, max(1, int(L * (1 / s_dn - 1 / s)))))     # token0 in, price down
        out.append((False, max(1, int(L * (s_up - s)))))            # token1 in, price up
    return out


def full_snapshot(rpc: Rpc, meta: PoolMeta, quoter: str | None = None, retries: int = 5) -> FullSnapshot:
    """Bitmap + every initialized tick + state (+ optional QuoterV2 cases), all at ONE block.

    Two round trips: (1) find words, (2) re-read words + ticks + state + quotes atomically, verify words unchanged.
    """
    pool = meta.address
    for _ in range(retries):
        _, _, r = aggregate(rpc, [(pool, False, abi.SEL["slot0"])])
        tick = abi.dec_slot0(r[0][1])[1]
        words = bitmap_words(tick, meta.tick_spacing)
        _, _, r = aggregate(rpc, [(pool, False, abi.call_tick_bitmap(w)) for w in words])
        bm1 = {w: abi.dec_uint(x[1]) for w, x in zip(words, r)}
        ticks = initialized_ticks(bm1, meta.tick_spacing)
        calls = _state_calls(pool) + [(pool, False, abi.call_tick_bitmap(w)) for w in words] \
            + [(pool, False, abi.call_ticks(t)) for t in ticks]
        qs: list[tuple[bool, int]] = []
        if quoter:
            st_guess = PoolState(0, 0, abi.dec_slot0(aggregate(rpc, [(pool, False, abi.SEL["slot0"])])[2][0][1])[0],
                                 tick, abi.dec_uint(aggregate(rpc, [(pool, False, abi.SEL["liquidity"])])[2][0][1]), 0, 0, 0)
            qs = quote_sizes(meta, st_guess)
            for zf1, amt in qs:
                ti, to = (meta.token0.address, meta.token1.address) if zf1 else (meta.token1.address, meta.token0.address)
                calls.append((quoter, True, abi.call_quote(ti, to, amt, meta.fee)))
        blk, ts, r = aggregate(rpc, calls)
        state = abi.pool_state_from_calls(blk, ts, *[x[1] for x in r[:4]])
        k = 4
        bm2 = {w: abi.dec_uint(r[k + i][1]) for i, w in enumerate(words)}
        k += len(words)
        if bm2 != bm1:
            continue   # liquidity map changed between the round trips -> retry
        tinfo = {t: abi.dec_ticks(r[k + i][1]) for i, t in enumerate(ticks)}
        k += len(ticks)
        quotes = tuple(abi.dec_quote(r[k + i][0], r[k + i][1], zf1, amt) for i, (zf1, amt) in enumerate(qs))
        return FullSnapshot(state, bm2, tinfo, quotes)
    raise RuntimeError(f"full_snapshot: bitmap kept changing for {pool}")


def coverage_snapshot(rpc: Rpc, meta: PoolMeta, words: list[int], retries: int = 5) -> tuple[PoolState, dict, dict]:
    """Extra bitmap words + their initialized ticks + state, all at ONE block (same two-round-trip check as
    `full_snapshot`): what the replayer merges when the price nears the edge of its covered words (M4a C18)."""
    pool = meta.address
    for _ in range(retries):
        _, _, r = aggregate(rpc, [(pool, False, abi.call_tick_bitmap(w)) for w in words])
        bm1 = {w: abi.dec_uint(x[1]) for w, x in zip(words, r)}
        ticks = initialized_ticks(bm1, meta.tick_spacing)
        blk, ts, r = aggregate(rpc, _state_calls(pool) + [(pool, False, abi.call_tick_bitmap(w)) for w in words]
                               + [(pool, False, abi.call_ticks(t)) for t in ticks])
        state = abi.pool_state_from_calls(blk, ts, *[x[1] for x in r[:4]])
        bm2 = {w: abi.dec_uint(r[4 + i][1]) for i, w in enumerate(words)}
        if bm2 != bm1:
            continue
        k = 4 + len(words)
        return state, bm2, {t: abi.dec_ticks(r[k + i][1]) for i, t in enumerate(ticks)}
    raise RuntimeError(f"coverage_snapshot: bitmap kept changing for {pool}")
