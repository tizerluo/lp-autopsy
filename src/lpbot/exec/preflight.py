"""eth_call PREFLIGHT of a TxPlan (read-only; nothing is signed or sent).

Each call is simulated with `eth_call` from `wallet` against the same block. LIMITATION: eth_call calls are independent,
so a later step does NOT see the state changes of an earlier one (e.g. the mint after a swap does not see the swapped
tokens, a transferFrom does not see an earlier approve). To simulate a later step with the balances / allowances it would
really have, pass state overrides: one dict for all calls, or a list with one dict (or None) per call. `funded_overrides`
builds such overrides for ERC20 balances and allowances using the storage-slot discovery in lpbot.chain.storage_slots.

Decoded outputs: mint -> (tokenId, liquidity, amount0, amount1); decreaseLiquidity / collect -> (amount0, amount1);
exactInputSingle -> amountOut. These are checked against `plan.expected` (see txbuild): swap amount_out_min and
deviation from the quote (default 50 bp, architecture spec 5.3), mint liquidity_min, decrease minimums.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor

from eth_abi import encode as abi_encode

from lpbot.chain import abi, storage_slots
from lpbot.chain.rpc import Rpc, RpcError
from lpbot.exec import encode
from lpbot.types import PreflightResult, TxPlan

BPS = 10_000
DEFAULT_MAX_DEVIATION_BPS = 50
_LAYOUTS: dict[tuple[str, str], tuple[storage_slots.SlotLayout, int | None]] = {}


# ----------------------------------------------------------------------------- overrides
def merge_overrides(*ovs: dict | None) -> dict:
    """Merge state-override dicts ({addr: {"stateDiff": {...}}}); later entries win on the same slot."""
    out: dict = {}
    for ov in ovs:
        for addr, body in (ov or {}).items():
            cur = out.setdefault(addr, {})
            for k, v in body.items():
                if isinstance(v, dict):
                    cur.setdefault(k, {}).update(v)
                else:
                    cur[k] = v
    return out


def _first_hit(fn, items: list, workers: int = 8):
    """First item (in list order) for which fn(item) is truthy; probes run in parallel batches."""
    with ThreadPoolExecutor(workers) as ex:
        for i in range(0, len(items), workers):
            batch = items[i:i + workers]
            for item, ok in zip(batch, ex.map(fn, batch)):
                if ok:
                    return item
    return None


def _find_balance_layout(rpc: Rpc, token: str, holder: str = "0x00000000000000000000000000000000000b0b0b"):
    """Parallel version of storage_slots.find_balance_layout (same candidates, same order, eth_call only)."""
    data = abi.enc_call("balanceOf", ["address"], [holder])

    def probe(lay) -> bool:
        try:
            ret = rpc.eth_call(token, data, overrides=storage_slots.override(
                token, {storage_slots.balance_slot(lay, holder): storage_slots.MARKER}))
            return abi.dec_uint(ret) == storage_slots.MARKER
        except Exception:  # noqa: BLE001
            return False
    return _first_hit(probe, list(storage_slots.candidates()))


def _find_allowance_base(rpc: Rpc, token: str, layout, owner: str = "0x00000000000000000000000000000000000b0b0b",
                         spender: str = "0x00000000000000000000000000000000000c0c0c") -> int | None:
    data = storage_slots.SEL_ALLOWANCE + abi_encode(["address", "address"], [owner, spender]).hex()
    bases = [layout.base + 1] if layout.base == storage_slots.OZ7201_ERC20 else list(range(60))

    def probe(b: int) -> bool:
        try:
            ret = rpc.eth_call(token, data, overrides=storage_slots.override(
                token, {storage_slots.allowance_slot(layout, owner, spender, b): storage_slots.MARKER}))
            return abi.dec_uint(ret) == storage_slots.MARKER
        except Exception:  # noqa: BLE001
            return False
    return _first_hit(probe, bases)


def funded_overrides(rpc: Rpc, token_amounts: dict[str, int], wallet: str, spenders: Iterable[str]) -> dict:
    """State overrides giving `wallet` the balances in `token_amounts` and the same allowance for each spender.

    Raises ValueError for a token whose balance/allowance slots cannot be found (non-standard layout).
    """
    wallet = wallet.lower()
    spenders = [s.lower() for s in spenders]
    out: dict = {}
    for token, amount in token_amounts.items():
        token = token.lower()
        key = (rpc.chain, token)
        if key not in _LAYOUTS:
            lay = _find_balance_layout(rpc, token)
            if lay is None:
                raise ValueError(f"cannot find the balance slot layout of token {token}")
            _LAYOUTS[key] = (lay, _find_allowance_base(rpc, token, lay))
        lay, abase = _LAYOUTS[key]
        slots = {storage_slots.balance_slot(lay, wallet): amount}
        if spenders:
            if abase is None:
                raise ValueError(f"cannot find the allowance slot of token {token}")
            for sp in spenders:
                slots[storage_slots.allowance_slot(lay, wallet, sp, abase)] = amount
        out = merge_overrides(out, storage_slots.override(token, slots))
    return out


# ----------------------------------------------------------------------------- revert parsing
def revert_reason(err: str) -> str:
    """Best-effort human reason from an RpcError text (Error(string) / Panic decoded, else the node message)."""
    msg = re.search(r"""['"]message['"]:\s*(?:'([^']*)'|"([^"]*)")""", err)
    text = (msg.group(1) or msg.group(2)) if msg else err
    text = re.sub(r":\s*0x[0-9a-fA-F]{8,}\s*$", "", text)      # some nodes append the raw revert data
    data = re.search(r"""['"]data['"]:\s*['"](0x[0-9a-fA-F]*)['"]""", err)
    if data and len(data.group(1)) >= 10:
        raw = bytes.fromhex(data.group(1)[2:])
        try:
            if raw[:4].hex() == "08c379a0":
                from eth_abi import decode
                text += f" [Error: {decode(['string'], raw[4:])[0]}]"
            elif raw[:4].hex() == "4e487b71":
                text += f" [Panic 0x{int.from_bytes(raw[4:36], 'big'):x}]"
            else:
                text += f" [custom error {data.group(1)[:10]}]"
        except Exception:  # noqa: BLE001
            pass
    return text


# ----------------------------------------------------------------------------- preflight
def _decode_output(kind: str, ret: str) -> dict | None:
    try:
        if kind == "mint":
            t, liq, a0, a1 = encode.dec_mint_return(ret)
            return {"token_id": t, "liquidity": liq, "amount0": a0, "amount1": a1}
        if kind in ("decrease", "collect"):
            a0, a1 = encode.dec_pair_return(ret)
            return {"amount0": a0, "amount1": a1}
        if kind == "swap":
            return {"amount_out": encode.dec_swap_return(ret)}
        if kind == "approve":
            return {"ok": encode.dec_bool_return(ret)}
    except Exception as e:  # noqa: BLE001
        return {"decode_error": repr(e)}
    return None


def preflight(rpc: Rpc, plan: TxPlan, wallet: str, overrides: dict | Sequence[dict | None] | None = None,
              block: str | int = "latest") -> PreflightResult:
    """Simulate every call of `plan` with eth_call from `wallet`; ok only if all succeed and expectations hold.

    `overrides`: one state-override dict for all calls, or a sequence (len == len(plan.calls)) of per-call dicts.
    `gas_estimate` is None (eth_estimateGas is outside the read-only method list).
    """
    wallet = wallet.lower()
    n = len(plan.calls)
    if isinstance(overrides, Sequence) and not isinstance(overrides, dict):
        if len(overrides) != n:
            raise ValueError("per-call overrides must have one entry per call")
        per_call = list(overrides)
    else:
        per_call = [overrides] * n
    head = rpc.head() if block == "latest" else (block if isinstance(block, int) else int(block, 16))
    steps: list[dict] = []
    reasons: list[str] = []
    for i, (c, ov) in enumerate(zip(plan.calls, per_call)):
        kind = encode.kind_of(c.data) or "unknown"
        step: dict = {"idx": i, "kind": kind, "to": c.to.lower(), "ok": False}
        try:
            ret = rpc.eth_call(c.to, c.data, block, from_=wallet, value=c.value, overrides=ov or None)
            step.update(ok=True, ret=ret, decoded=_decode_output(kind, ret))
        except RpcError as e:
            why = revert_reason(str(e))
            step["error"] = why
            reasons.append(f"call {i} ({kind}) reverted: {why}")
        steps.append(step)

    outputs: dict = {"steps": steps}
    for s in steps:
        if s["ok"] and s.get("decoded"):
            outputs.setdefault(s["kind"], s["decoded"])     # first occurrence per kind
    reasons += _check_expected(plan.expected, steps)
    reasons += _check_mint_price(rpc, plan.expected, steps, block)
    reasons += _check_price_band(rpc, plan.expected, steps, block, "decrease")
    ok = all(s["ok"] for s in steps) and not reasons
    return PreflightResult(ok=ok, block=head, gas_estimate=None, outputs=outputs, reasons=tuple(reasons))


def _check_mint_price(rpc: Rpc, exp: dict, steps: list[dict], block: str | int) -> list[str]:
    """Explicit price guard (C52 review P2): a plan that mints at a known build price carries the tolerance band
    (`mint.sqrt_price_min / max`); the pool price at the simulated block must lie inside it. The mint's amount minimums
    only bound the price on a side whose band end is inside the range; this bounds both sides, strictly, at the last
    read before the mint is broadcast."""
    return _check_price_band(rpc, exp, steps, block, "mint")


def _check_price_band(rpc: Rpc, exp: dict, steps: list[dict], block: str | int, kind: str) -> list[str]:
    """The price guard of `_check_mint_price` for the step `kind` ("mint", or "decrease" for a band exit, C82)."""
    m = exp.get(kind) or {}
    if "sqrt_price_min" not in m or not any(s["kind"] == kind for s in steps):
        return []
    pool = str(exp.get("pool", "")).split(":")[-1]
    try:
        sp, _, _ = abi.dec_slot0(rpc.eth_call(pool, abi.enc_call("slot0"), block))
    except Exception as e:  # noqa: BLE001 - no price, no send
        return [f"{kind} price guard: cannot read slot0 of {pool}: {e}"[:200]]
    if not m["sqrt_price_min"] <= sp <= m["sqrt_price_max"]:
        drift = (sp * sp / (m["sqrt_price_build"] ** 2) - 1) * 1e4
        return [f"{kind} price guard: pool price moved {drift:+.1f} bp from the build price, outside the tolerance band"]
    return []


def _check_expected(exp: dict, steps: list[dict]) -> list[str]:
    out: list[str] = []
    max_dev = exp.get("max_deviation_bps", DEFAULT_MAX_DEVIATION_BPS)
    for s in steps:
        d = s.get("decoded") if s["ok"] else None
        if not d or "decode_error" in d:
            if s["ok"] and d:
                out.append(f"call {s['idx']} ({s['kind']}): cannot decode output {d['decode_error']}")
            continue
        if s["kind"] == "swap" and exp.get("swap"):
            sw = exp["swap"]
            if d["amount_out"] < sw["amount_out_min"]:
                out.append(f"swap out {d['amount_out']} < amount_out_min {sw['amount_out_min']}")
            q = sw.get("quote_out")
            if q and abs(d["amount_out"] - q) * BPS > max_dev * q:
                out.append(f"swap out {d['amount_out']} deviates > {max_dev}bp from quote {q}")
        elif s["kind"] == "mint" and exp.get("mint"):
            m = exp["mint"]
            if d["liquidity"] < m.get("liquidity_min", 0):
                out.append(f"mint liquidity {d['liquidity']} < liquidity_min {m['liquidity_min']}")
            if d["liquidity"] <= 0:
                out.append("mint produced zero liquidity")
            if d["amount0"] < m.get("amount0_min", 0) or d["amount1"] < m.get("amount1_min", 0):
                out.append(f"mint amounts ({d['amount0']}, {d['amount1']}) below minimums")
        elif s["kind"] == "decrease" and exp.get("decrease"):
            m = exp["decrease"]
            if d["amount0"] < m["amount0_min"] or d["amount1"] < m["amount1_min"]:
                out.append(f"decrease amounts ({d['amount0']}, {d['amount1']}) below minimums")
    return out

