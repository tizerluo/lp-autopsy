"""ERC20 storage-slot discovery for read-only state-override simulations (WP5 sell-tax sim, WP7 preflight).

Finds where `balanceOf(holder)` / `allowance(owner, spender)` live by writing a marker value through an eth_call state
override and checking the getter. Never sends anything.
Layouts tried: Solidity mapping at slot n (keccak(key . n)), Vyper (keccak(n . key)), OpenZeppelin v5 ERC-7201 namespaced
ERC20 storage (base 0x52c6...ce00: balances at base, allowances at base+1).
"""
from __future__ import annotations

from dataclasses import dataclass

from eth_abi import encode

from lpbot.chain import abi

OZ7201_ERC20 = 0x52C63247E1F47DB19D5CE0460030C497F067CA4CEBF71BA98EEADABE20BACE00
MARKER = 0x1234567890ABCDEF1234567890ABCDEF
SEL_ALLOWANCE = abi.selector("allowance(address,address)")


@dataclass(frozen=True)
class SlotLayout:
    kind: str        # "solidity" | "vyper"
    base: int        # mapping slot number (or namespaced base)


def _key(layout: SlotLayout, key: str, base: int | None = None) -> int:
    b = layout.base if base is None else base
    if layout.kind == "solidity":
        raw = encode(["address", "uint256"], [key, b])
    else:
        raw = encode(["uint256", "address"], [b, key])
    return int(abi.keccak_hex(raw), 16)


def _key_raw(kind: str, key_bytes32: int, base: int) -> int:
    raw = encode(["uint256", "uint256"], [key_bytes32, base]) if kind == "solidity" \
        else encode(["uint256", "uint256"], [base, key_bytes32])
    return int(abi.keccak_hex(raw), 16)


def balance_slot(layout: SlotLayout, holder: str) -> int:
    return _key(layout, holder)


def allowance_slot(layout: SlotLayout, owner: str, spender: str, allowance_base: int) -> int:
    inner = _key(SlotLayout(layout.kind, allowance_base), owner)
    return _key_raw(layout.kind, int(spender, 16), inner)


def _hex32(v: int) -> str:
    return "0x" + v.to_bytes(32, "big").hex()


def override(token: str, slots: dict[int, int]) -> dict:
    return {token: {"stateDiff": {_hex32(k): _hex32(v) for k, v in slots.items()}}}


def candidates(max_slot: int = 60):
    for n in range(max_slot):
        yield SlotLayout("solidity", n)
    yield SlotLayout("solidity", OZ7201_ERC20)
    for n in range(max_slot):
        yield SlotLayout("vyper", n)


def find_balance_layout(rpc, token: str, holder: str = "0x00000000000000000000000000000000000b0b0b") -> SlotLayout | None:
    data = abi.enc_call("balanceOf", ["address"], [holder])
    for lay in candidates():
        try:
            ret = rpc.eth_call(token, data, overrides=override(token, {balance_slot(lay, holder): MARKER}))
        except Exception:  # noqa: BLE001
            continue
        if abi.dec_uint(ret) == MARKER:
            return lay
    return None


def find_allowance_base(rpc, token: str, layout: SlotLayout, owner: str = "0x00000000000000000000000000000000000b0b0b",
                        spender: str = "0x00000000000000000000000000000000000c0c0c") -> int | None:
    data = SEL_ALLOWANCE + encode(["address", "address"], [owner, spender]).hex()
    bases = [layout.base + 1] if layout.base == OZ7201_ERC20 else list(range(60))
    for b in bases:
        try:
            ret = rpc.eth_call(token, data, overrides=override(token, {allowance_slot(layout, owner, spender, b): MARKER}))
        except Exception:  # noqa: BLE001
            continue
        if abi.dec_uint(ret) == MARKER:
            return b
    return None
