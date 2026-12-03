"""Atomic Multicall3 snapshots, checkpoints, and metadata for Uniswap v4 & PancakeSwap Infinity CL."""
from __future__ import annotations

from lpbot.chain import abi, snapshot
from lpbot.types import FullSnapshot, PoolMeta, PoolState, TickInfo, TokenMeta
from lpbot.v4 import codec
from lpbot.v4.hooks import ZERO_ADDRESS, decode_infinity_parameters, is_dynamic_fee, is_safe_v4_pool

_V4_EXTSLOAD_CHUNK = 240
_FALLBACK_DYNAMIC_META_FEE = 3000


def _deployment(chain: str, protocol: str, pool_manager: str | None = None) -> str:
    if pool_manager:
        return pool_manager.lower()
    dep = codec.V4_DEPLOYMENTS.get(chain)
    if dep is None or dep["protocol"] != protocol:
        raise ValueError(f"no v4 deployment for chain={chain!r} protocol={protocol!r}")
    return dep["pool_manager"].lower()


def _core_state_calls(protocol: str, pm: str, pool_id: str) -> list[tuple[str, bool, str]]:
    if protocol == "uni_v4":
        return [(pm, False, codec.enc_v4_extsload_many(list(codec.v4_core_slots(pool_id))))]
    if protocol == "pcs_infinity_cl":
        return [
            (pm, False, codec.enc_inf_get_slot0(pool_id)),
            (pm, False, codec.enc_inf_get_liquidity(pool_id)),
            (pm, False, codec.enc_inf_get_fee_growth(pool_id)),
        ]
    raise ValueError(f"unsupported v4 protocol: {protocol!r}")


def _decode_core_state(
    protocol: str, blk: int, ts: int, results: list[tuple[bool, str]]
) -> tuple[PoolState, int]:
    """Decode core state calls -> (PoolState, slot0_lp_fee)."""
    if protocol == "uni_v4":
        words = codec.dec_v4_extsload_many(results[0][1])
        sp, tick, pfee, lpfee = codec.decode_v4_packed_slot0(words[0])
        fg0, fg1, liq = int(words[1], 16), int(words[2], 16), int(words[3], 16)
        return PoolState(blk, ts, sp, tick, liq, fg0, fg1, pfee), lpfee
    if protocol == "pcs_infinity_cl":
        sp, tick, pfee, lpfee = codec.dec_inf_get_slot0(results[0][1])
        liq = abi.dec_uint(results[1][1])
        fg0, fg1 = codec.dec_inf_get_fee_growth(results[2][1])
        return PoolState(blk, ts, sp, tick, liq, fg0, fg1, pfee), lpfee
    raise ValueError(f"unsupported v4 protocol: {protocol!r}")


def v4_checkpoint_with_lpfee(
    rpc,
    chain: str,
    protocol: str,
    pool_ids: list[str],
    *,
    pool_manager: str | None = None,
) -> list[tuple[PoolState, int]]:
    """Cheap atomic state of several v4/Infinity pools on one chain at ONE block."""
    if not pool_ids:
        return []
    pm = _deployment(chain, protocol, pool_manager)
    stride = 1 if protocol == "uni_v4" else 3
    calls: list[tuple[str, bool, str]] = []
    for pid in pool_ids:
        calls.extend(_core_state_calls(protocol, pm, pid))
    blk, ts, res = snapshot.aggregate(rpc, calls)
    return [
        _decode_core_state(protocol, blk, ts, res[i * stride:(i + 1) * stride])
        for i in range(len(pool_ids))
    ]


def v4_checkpoint(
    rpc,
    chain: str,
    protocol: str,
    pool_ids: list[str],
    *,
    pool_manager: str | None = None,
) -> list[PoolState]:
    return [st for st, _ in v4_checkpoint_with_lpfee(rpc, chain, protocol, pool_ids, pool_manager=pool_manager)]


def v4_pool_meta(
    rpc,
    chain: str,
    protocol: str,
    pool_id: str,
    init_entry: dict | None,
    wrapped_native: str,
    *,
    pool_manager: str | None = None,
) -> PoolMeta:
    """Build verified PoolMeta for a safe Uniswap v4 / PancakeSwap Infinity CL pool.

    Native currency (address(0)) is normalized to `wrapped_native` so UsdPricer and
    PaperEngine._quote_idx work without modifying v3 pricing paths.
    """
    pm = _deployment(chain, protocol, pool_manager)
    pid = pool_id.lower()
    if protocol == "pcs_infinity_cl":
        # Always verify PoolKey directly from CLPoolManager on-chain when available.
        ret = rpc.eth_call(pm, codec.enc_inf_pool_id_to_pool_key(pid))
        c0, c1, hooks_addr, key_pm, fee, params_hex = codec.dec_inf_pool_id_to_pool_key(ret)
        if key_pm != pm:
            raise ValueError(f"infinity pool key manager mismatch: {key_pm} != {pm}")
        spacing, _ = decode_infinity_parameters(params_hex)
        observed_fee = (init_entry or {}).get("observed_fee")
    else:
        if not isinstance(init_entry, dict):
            raise ValueError("uni_v4 pool_meta requires init_entry from Initialize event")
        c0 = str(init_entry["currency0"]).lower()
        c1 = str(init_entry["currency1"]).lower()
        hooks_addr = str(init_entry["hooks"]).lower()
        fee = int(init_entry["fee"])
        spacing = int(init_entry["tick_spacing"])
        params_hex = init_entry.get("parameters")
        observed_fee = init_entry.get("observed_fee")
        if codec.pool_id_v4(c0, c1, fee, spacing, hooks_addr) != pid:
            raise ValueError("uni_v4 init_entry does not hash to pool_id")

    ok, reason = is_safe_v4_pool(protocol, fee, hooks_addr, params_hex, allow_dynamic_fee=True)
    if not ok:
        raise ValueError(f"unsafe v4/Infinity pool rejected: {reason}")
    if spacing <= 0 or spacing > 887272:
        raise ValueError(f"invalid v4 tick_spacing: {spacing}")

    t0 = codec.normalize_currency(c0, wrapped_native)
    t1 = codec.normalize_currency(c1, wrapped_native)
    if t0 == t1:
        raise ValueError("degenerate v4 pool with identical normalized tokens")

    # Read token metadata + live slot0 in one Multicall3.
    tok_calls = [
        (t, True, abi.SEL[n]) for t in (t0, t1) for n in ("symbol", "decimals")
    ]
    core_calls = _core_state_calls(protocol, pm, pid)
    blk, ts, res = snapshot.aggregate(rpc, tok_calls + core_calls)
    toks: list[TokenMeta] = []
    for i, (raw_c, norm_t) in enumerate(((c0, t0), (c1, t1))):
        ok_s, rs = res[2 * i]
        ok_d, rd = res[2 * i + 1]
        if raw_c == ZERO_ADDRESS:
            sym = "BNB" if chain == "bsc" else "ETH"
            dec = 18
        else:
            sym = abi.dec_string(rs)[:32] if ok_s else "?"
            dec = abi.dec_uint(rd) if ok_d else 18
        toks.append(TokenMeta(norm_t, sym, dec))

    st, lpfee = _decode_core_state(protocol, blk, ts, res[4:])
    if is_dynamic_fee(fee):
        if 0 < lpfee < 1_000_000:
            meta_fee = lpfee
        elif isinstance(observed_fee, int) and 0 < observed_fee < 1_000_000:
            meta_fee = observed_fee
        else:
            meta_fee = _FALLBACK_DYNAMIC_META_FEE
    else:
        meta_fee = fee

    return PoolMeta(chain, pid, protocol, toks[0], toks[1], meta_fee, spacing, st.fee_protocol)


def _read_bitmap(rpc, protocol: str, pm: str, pid: str, words: list[int]) -> dict[int, int]:
    if not words:
        return {}
    if protocol == "uni_v4":
        slots = [codec.v4_tick_bitmap_slot(pid, w) for w in words]
        calls = [
            (pm, False, codec.enc_v4_extsload_many(slots[i:i + _V4_EXTSLOAD_CHUNK]))
            for i in range(0, len(slots), _V4_EXTSLOAD_CHUNK)
        ]
        _, _, res = snapshot.aggregate(rpc, calls)
        vals: list[str] = []
        for _, raw in res:
            vals.extend(codec.dec_v4_extsload_many(raw))
        return {w: int(v, 16) for w, v in zip(words, vals)}
    calls = [(pm, False, codec.enc_inf_get_bitmap(pid, w)) for w in words]
    _, _, res = snapshot.aggregate(rpc, calls)
    return {w: abi.dec_uint(r[1]) for w, r in zip(words, res)}


def _atomic_read(
    rpc, protocol: str, pm: str, pid: str, words: list[int], ticks: list[int]
) -> tuple[PoolState, dict[int, int], dict[int, TickInfo]]:
    """Read core state + bitmap words + initialized ticks in ONE Multicall3.aggregate3 call."""
    if protocol == "uni_v4":
        core_slots = list(codec.v4_core_slots(pid))
        bm_slots = [codec.v4_tick_bitmap_slot(pid, w) for w in words]
        tick_slots: list[str] = []
        for tk in ticks:
            tick_slots.extend(codec.v4_tick_info_slots(pid, tk))
        all_slots = core_slots + bm_slots + tick_slots
        calls = [
            (pm, False, codec.enc_v4_extsload_many(all_slots[i:i + _V4_EXTSLOAD_CHUNK]))
            for i in range(0, len(all_slots), _V4_EXTSLOAD_CHUNK)
        ]
        blk, ts, res = snapshot.aggregate(rpc, calls)
        vals: list[str] = []
        for _, raw in res:
            vals.extend(codec.dec_v4_extsload_many(raw))
        sp, tick, pfee, _ = codec.decode_v4_packed_slot0(vals[0])
        state = PoolState(blk, ts, sp, tick, int(vals[3], 16), int(vals[1], 16), int(vals[2], 16), pfee)
        k = 4
        bm = {w: int(vals[k + i], 16) for i, w in enumerate(words)}
        k += len(words)
        tinfo = {
            tk: codec.decode_v4_packed_tick(vals[k + 3 * i], vals[k + 3 * i + 1], vals[k + 3 * i + 2])
            for i, tk in enumerate(ticks)
        }
        return state, bm, tinfo

    if protocol == "pcs_infinity_cl":
        calls = (
            _core_state_calls(protocol, pm, pid)
            + [(pm, False, codec.enc_inf_get_bitmap(pid, w)) for w in words]
            + [(pm, False, codec.enc_inf_get_tick_info(pid, tk)) for tk in ticks]
        )
        blk, ts, res = snapshot.aggregate(rpc, calls)
        state, _ = _decode_core_state(protocol, blk, ts, res[:3])
        k = 3
        bm = {w: abi.dec_uint(res[k + i][1]) for i, w in enumerate(words)}
        k += len(words)
        tinfo = {tk: codec.dec_inf_get_tick_info(res[k + i][1]) for i, tk in enumerate(ticks)}
        return state, bm, tinfo

    raise ValueError(f"unsupported v4 protocol: {protocol!r}")


def v4_full_snapshot(
    rpc,
    meta: PoolMeta,
    *,
    pool_manager: str | None = None,
    retries: int = 5,
) -> FullSnapshot:
    """Two-round-trip atomic snapshot (bitmap + initialized ticks + state) for v4/Infinity CL."""
    pm = _deployment(meta.chain, meta.dex, pool_manager)
    pid = meta.address.lower()
    for _ in range(retries):
        st0 = v4_checkpoint(rpc, meta.chain, meta.dex, [pid], pool_manager=pm)[0]
        words = snapshot.bitmap_words(st0.tick, meta.tick_spacing)
        bm1 = _read_bitmap(rpc, meta.dex, pm, pid, words)
        ticks = snapshot.initialized_ticks(bm1, meta.tick_spacing)
        state, bm2, tinfo = _atomic_read(rpc, meta.dex, pm, pid, words, ticks)
        if bm2 != bm1:
            continue
        return FullSnapshot(state, bm2, tinfo)
    raise RuntimeError(f"v4_full_snapshot: bitmap kept changing for {pid}")


def v4_coverage_snapshot(
    rpc,
    meta: PoolMeta,
    words: list[int],
    *,
    pool_manager: str | None = None,
    retries: int = 5,
) -> tuple[PoolState, dict[int, int], dict[int, TickInfo]]:
    """Atomic coverage expansion for v4/Infinity CL pools."""
    pm = _deployment(meta.chain, meta.dex, pool_manager)
    pid = meta.address.lower()
    for _ in range(retries):
        bm1 = _read_bitmap(rpc, meta.dex, pm, pid, words)
        ticks = snapshot.initialized_ticks(bm1, meta.tick_spacing)
        state, bm2, tinfo = _atomic_read(rpc, meta.dex, pm, pid, words, ticks)
        if bm2 != bm1:
            continue
        return state, bm2, tinfo
    raise RuntimeError(f"v4_coverage_snapshot: bitmap kept changing for {pid}")
