"""Online, read-only gates (eth_call / eth_getStorageAt / eth_getCode only). Every function takes an `rpc` object
(lpbot.chain.rpc.Rpc or a test fake exposing eth_call(...) and call(method, params))."""
from __future__ import annotations

from eth_abi import decode, encode

from lpbot.chain import abi, storage_slots
from lpbot.types import GateResult, GateStatus, PoolMeta

SLOT_IMPL = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"      # EIP-1967 implementation
SLOT_ADMIN = "0xb53127684a568b3173ae13b9f8a6016e243e63b6e8ee1178d6a717850b5d6103"     # EIP-1967 admin
SLOT_BEACON = "0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50"    # EIP-1967 beacon
SEL_PAUSED = abi.selector("paused()")
SEL_IMPLEMENTATION = abi.selector("implementation()")
SEL_TRANSFER = abi.selector("transfer(address,uint256)")
ZERO_ADDR = "0x" + "00" * 20


class GateError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- exit quote
def exit_quote_cost_bps(rpc, chains_cfg: dict, meta: PoolMeta, amount_in_raw: int, zero_for_one: bool) -> float:
    """Round-trip-free exit cost of selling `amount_in_raw` of the input token: 1 - out/(in*mid), in bp.

    mid comes from the pool's slot0 (fee-free spot), out from QuoterV2.quoteExactInputSingle, so the swap fee and
    the price impact are both inside the cost. Both are read in ONE Multicall3.aggregate3 eth_call, i.e. at the same
    block (review P1-1, C28: two separate 'latest' reads let a price move between them land in the cost). Raises
    GateError if the quoter reverts (no route / no liquidity) or the pool read fails.
    """
    if amount_in_raw <= 0:
        raise GateError("amount_in_raw must be positive")
    quoter = chains_cfg[meta.chain]["quoter_v2"]
    t_in, t_out = (meta.token0.address, meta.token1.address) if zero_for_one else (meta.token1.address, meta.token0.address)
    calls = [(meta.address, False, abi.SEL["slot0"]), (quoter, True, abi.call_quote(t_in, t_out, amount_in_raw, meta.fee))]
    try:
        (ok_p, r_p), (ok_q, r_q) = abi.dec_aggregate3(rpc.eth_call(abi.MULTICALL3, abi.enc_aggregate3(calls)))
    except Exception as e:  # noqa: BLE001 - slot0 failed (allowFailure False) or the RPC call itself failed
        raise GateError(f"exit quote multicall failed: {e}") from e
    if not ok_p or not ok_q or len(r_q) < 2 + 64:
        raise GateError("quoter reverted")
    sqrt_p = abi.dec_slot0(r_p)[0]
    amount_out = decode(["uint256", "uint160", "uint32", "uint256"], bytes.fromhex(r_q[2:]))[0]
    q192 = 1 << 192
    expected = amount_in_raw * sqrt_p * sqrt_p / q192 if zero_for_one else amount_in_raw * q192 / (sqrt_p * sqrt_p)
    if expected <= 0:
        raise GateError("degenerate mid price")
    return (1.0 - amount_out / expected) * 1e4


def price_impact_bps(cost_bps: float, fee_pips: int) -> float:
    """Depth-only part of an exit_quote_cost_bps quote: v3 takes the fee off the input before the curve, so
    out = in x mid x (1 - fee) x (1 - impact) and impact = 1 - (1 - cost) / (1 - fee), in bp."""
    f = fee_pips / 1e6
    return (1.0 - (1.0 - cost_bps / 1e4) / (1.0 - f)) * 1e4


# ----------------------------------------------------------------------------- token status
def _addr_from_word(word: str) -> str | None:
    v = int(word, 16) & ((1 << 160) - 1)
    return None if v == 0 else "0x" + v.to_bytes(20, "big").hex()


def _storage(rpc, addr: str, slot: str) -> str:
    return rpc.call("eth_getStorageAt", [addr, slot, "latest"])


def _code_hash(rpc, addr: str) -> tuple[str | None, int]:
    code = rpc.call("eth_getCode", [addr, "latest"])
    raw = bytes.fromhex(code[2:]) if code else b""
    return (abi.keccak_hex(raw) if raw else None), len(raw)


def token_status(rpc, token: str, baseline: dict | None = None) -> dict:
    """Read-only token contract status.

    Returns {"paused": bool|None (None = no paused()), "impl", "admin", "beacon" (EIP-1967, None if unset), "beacon_impl" (beacon.implementation()),
    "is_proxy", "code_hash", "code_size", "impl_code_hash", "baseline": {impl, admin, code_hash, impl_code_hash}
    (store this as the future baseline), "implementation_changed": bool|None (None = no baseline given),
    "changes": [names that differ]}.
    """
    token = token.lower()
    try:
        paused = bool(decode(["bool"], bytes.fromhex(rpc.eth_call(token, SEL_PAUSED)[2:]))[0])
    except Exception:  # noqa: BLE001 - no paused() / reverts
        paused = None
    impl = _addr_from_word(_storage(rpc, token, SLOT_IMPL))
    admin = _addr_from_word(_storage(rpc, token, SLOT_ADMIN))
    beacon = _addr_from_word(_storage(rpc, token, SLOT_BEACON))
    code_hash, code_size = _code_hash(rpc, token)
    beacon_impl = None
    if beacon:   # beacon proxy: the live implementation is beacon.implementation()
        try:
            beacon_impl = abi.dec_address(rpc.eth_call(beacon, SEL_IMPLEMENTATION))
        except Exception:  # noqa: BLE001
            beacon_impl = None
    live_impl = impl or beacon_impl
    impl_hash = _code_hash(rpc, live_impl)[0] if live_impl else None
    snap = {"impl": impl, "admin": admin, "beacon": beacon, "beacon_impl": beacon_impl, "code_hash": code_hash,
            "impl_code_hash": impl_hash}
    out = {"paused": paused, "impl": impl, "admin": admin, "beacon": beacon, "beacon_impl": beacon_impl,
           "is_proxy": bool(impl or beacon), "code_hash": code_hash, "code_size": code_size,
           "impl_code_hash": impl_hash, "baseline": snap,
           "implementation_changed": None, "changes": []}
    if baseline is not None:
        changes = [k for k in ("impl", "admin", "beacon", "beacon_impl", "code_hash", "impl_code_hash")
                   if k in baseline and baseline[k] != snap[k]]
        out["changes"] = changes
        out["implementation_changed"] = bool(changes)
    return out


# ----------------------------------------------------------------------------- sell tax
def _find_layout(rpc, token: str, holder: str) -> storage_slots.SlotLayout | None:
    """One eth_call: plant a distinct marker at every candidate balance slot of `holder`, read which one the token sees."""
    cands = list(storage_slots.candidates())
    slots = {storage_slots.balance_slot(c, holder): storage_slots.MARKER + i for i, c in enumerate(cands)}
    try:
        ret = rpc.eth_call(token, abi.enc_call("balanceOf", ["address"], [holder]),
                           overrides=storage_slots.override(token, slots))
        got = abi.dec_uint(ret) - storage_slots.MARKER
    except Exception:  # noqa: BLE001
        return None
    return cands[got] if 0 <= got < len(cands) else None


def sell_tax_estimate(rpc, token: str, pool: str, amount_raw: int) -> tuple[float | None, str]:
    """Read-only transfer-into-pool tax: (tax fraction, "ok") or (None, reason).

    Multicall3 is given `amount_raw` of `token` through a balance storage override, then one eth_call runs
    Multicall3.aggregate3 [balanceOf(mc), balanceOf(pool), transfer(pool, amount) (allowFailure), balanceOf(pool)];
    tax = 1 - (after - before) / amount. A v3 pool does not account a raw transfer as a swap, so this measures only
    the token's transfer/sell-path taxation into the pool address.
    """
    token, pool, mc = token.lower(), pool.lower(), abi.MULTICALL3
    if amount_raw <= 0:
        return None, "amount_raw must be positive"
    layout = _find_layout(rpc, token, mc)
    if layout is None:
        return None, "balance storage layout not found"
    ov = storage_slots.override(token, {storage_slots.balance_slot(layout, mc): amount_raw})
    bal = lambda a: abi.enc_call("balanceOf", ["address"], [a])  # noqa: E731
    calls = [(token, False, bal(mc)), (token, False, bal(pool)),
             (token, True, SEL_TRANSFER + encode(["address", "uint256"], [pool, amount_raw]).hex()),
             (token, False, bal(pool))]
    try:
        res = abi.dec_aggregate3(rpc.eth_call(mc, abi.enc_aggregate3(calls), overrides=ov))
    except Exception as e:  # noqa: BLE001
        return None, f"simulation failed: {e}"
    if abi.dec_uint(res[0][1]) != amount_raw:
        return None, "balance override not effective (non-standard balance accounting)"
    if not res[2][0]:
        return None, "transfer into pool reverted"
    got = abi.dec_uint(res[3][1]) - abi.dec_uint(res[1][1])
    if got > amount_raw:
        return None, "pool received more than sent (rebasing / non-standard token)"
    if got < 0:
        return None, "pool balance decreased"
    return 1.0 - got / amount_raw, "ok"


# ----------------------------------------------------------------------------- GateResult adapters
def exit_cost_gate(cost_bps: float, risk_cfg: dict, at_mint: bool = True) -> GateResult:
    thr = risk_cfg["caps"]["max_exit_cost_bps_at_mint"] if at_mint else risk_cfg["kill"]["exit_quote_bps_no_remint"]
    st = GateStatus.PASS if cost_bps <= thr else GateStatus.FAIL
    return GateResult("exit_quote_cost_bps", st, f"{cost_bps:.1f}bp vs limit {thr}", cost_bps)


def sell_tax_gate(tax: float | None, reason: str, risk_cfg: dict) -> GateResult:
    if tax is None:
        return GateResult("sell_tax", GateStatus.REVIEW, reason, None)
    thr = risk_cfg["kill"]["sell_tax_max"]
    return GateResult("sell_tax", GateStatus.PASS if tax <= thr else GateStatus.FAIL, f"{tax:.2%} vs max {thr:.2%}", tax)


def token_status_gate(status: dict) -> GateResult:
    if status.get("paused"):
        return GateResult("token_status", GateStatus.FAIL, "token paused")
    if status.get("implementation_changed"):
        return GateResult("token_status", GateStatus.FAIL, f"changed vs baseline: {status['changes']}")
    if status.get("is_proxy"):
        return GateResult("token_status", GateStatus.REVIEW, "upgradeable proxy (issuer-controlled)")
    return GateResult("token_status", GateStatus.PASS)


# ----------------------------------------------------------------------------- pool balances (TVL)
def pool_balances(rpc, meta: PoolMeta) -> tuple[int, int]:
    """Raw token0/token1 balances held by the pool (read-only eth_call balanceOf). TVL = b0*u0 + b1*u1."""
    call = abi.enc_call("balanceOf", ["address"], [meta.address])
    return abi.dec_uint(rpc.eth_call(meta.token0.address, call)), abi.dec_uint(rpc.eth_call(meta.token1.address, call))
