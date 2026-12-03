"""Minimal secp256k1 signing of legacy (EIP-155) transactions: RLP + keccak + libsecp256k1 (coincurve).

Legacy type-0 transactions are accepted by both supported chains (BSC, Robinhood/Arbitrum Orbit). Verified against the
EIP-155 specification example (tests/test_exec_send.py) and end-to-end by an anvil fork (tests/test_exec_fork.py).
Key material only lives in the `PrivateKey` object handed in; nothing here logs, prints or stores it.
"""
from __future__ import annotations

from dataclasses import dataclass

from coincurve import PrivateKey
from eth_hash.auto import keccak

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
CHAIN_IDS = {"bsc": 56, "robinhood": 4663}


# ----------------------------------------------------------------------------- RLP
def _int_bytes(x: int) -> bytes:
    if x < 0:
        raise ValueError("RLP: negative integer")
    return x.to_bytes((x.bit_length() + 7) // 8, "big") if x else b""


def _len_prefix(n: int, offset: int) -> bytes:
    if n < 56:
        return bytes([offset + n])
    b = _int_bytes(n)
    return bytes([offset + 55 + len(b)]) + b


def rlp(item) -> bytes:
    """RLP of bytes / non-negative int / list (nested)."""
    if isinstance(item, int):
        item = _int_bytes(item)
    if isinstance(item, (bytes, bytearray)):
        b = bytes(item)
        if len(b) == 1 and b[0] < 0x80:
            return b
        return _len_prefix(len(b), 0x80) + b
    if isinstance(item, (list, tuple)):
        body = b"".join(rlp(x) for x in item)
        return _len_prefix(len(body), 0xC0) + body
    raise TypeError(f"RLP: unsupported type {type(item).__name__}")


# ----------------------------------------------------------------------------- keys
def address_of(key: PrivateKey) -> str:
    pub = key.public_key.format(compressed=False)[1:]
    return "0x" + keccak(pub)[-20:].hex()


def new_key() -> PrivateKey:
    """Fresh key from the OS CSPRNG (coincurve uses os.urandom), rejected-sampled into [1, n)."""
    import secrets
    while True:
        raw = secrets.token_bytes(32)
        k = int.from_bytes(raw, "big")
        if 0 < k < SECP256K1_N:
            return PrivateKey(raw)


def _addr_bytes(a: str | None) -> bytes:
    if not a:
        return b""
    h = a[2:] if a.startswith("0x") else a
    b = bytes.fromhex(h)
    if len(b) != 20:
        raise ValueError(f"bad address {a}")
    return b


def _data_bytes(d: str | bytes) -> bytes:
    if isinstance(d, bytes):
        return d
    return bytes.fromhex(d[2:] if d.startswith("0x") else d)


@dataclass(frozen=True)
class SignedTx:
    raw: str            # 0x-hex RLP, ready to broadcast (exec.sender)
    hash: str           # 0x-hex keccak of raw
    sender: str


def sign_legacy(key: PrivateKey, *, nonce: int, gas_price: int, gas: int, to: str | None, value: int,
                data: str | bytes, chain_id: int) -> SignedTx:
    """EIP-155 legacy transaction signature (low-s, as produced by libsecp256k1)."""
    fields = [nonce, gas_price, gas, _addr_bytes(to), value, _data_bytes(data)]
    sighash = keccak(rlp(fields + [chain_id, 0, 0]))
    sig = key.sign_recoverable(sighash, hasher=None)          # r(32) | s(32) | recid(1)
    r, s, rec = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big"), sig[64]
    raw = rlp(fields + [chain_id * 2 + 35 + rec, r, s])
    return SignedTx("0x" + raw.hex(), "0x" + keccak(raw).hex(), address_of(key))
