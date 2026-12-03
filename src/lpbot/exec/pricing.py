"""On-chain USD prices (per RAW token unit) for the send path's spend caps. Read-only (slot0 / decimals via eth_call).

stable -> 1 / 10**decimals; wrapped native -> the chain's usd_ref_pool (stable/native); any other token -> a known pool
(PoolMeta) pairing it with a stable or the wrapped native. Unknown tokens return None (the sender then refuses).
"""
from __future__ import annotations

from lpbot.chain import abi
from lpbot.types import PoolMeta

Q192 = 1 << 192


class OnchainUsd:
    def __init__(self, rpc, chains_cfg: dict, metas: list[PoolMeta]):
        self.rpc, self.cfg = rpc, chains_cfg
        self.metas = list(metas)
        self._dec: dict[str, int] = {}
        for m in self.metas:
            for t in (m.token0, m.token1):
                self._dec[t.address.lower()] = t.decimals

    def _decimals(self, token: str) -> int:
        t = token.lower()
        if t not in self._dec:
            self._dec[t] = abi.dec_uint(self.rpc.eth_call(t, abi.enc_call("decimals")))
        return self._dec[t]

    def _p1per0(self, pool: str) -> float:
        """Raw token1 per raw token0 at the pool's current price."""
        sp, _, _ = abi.dec_slot0(self.rpc.eth_call(pool, abi.enc_call("slot0")))
        return sp * sp / Q192

    def _meta_with(self, chain: str, token: str, other: set[str]) -> PoolMeta | None:
        for m in self.metas:
            if m.chain != chain:
                continue
            a, b = m.token0.address.lower(), m.token1.address.lower()
            if (a == token and b in other) or (b == token and a in other):
                return m
        return None

    def __call__(self, chain: str, token: str) -> float | None:
        c = self.cfg[chain]
        t = token.lower()
        stables = {s.lower() for s in c.get("stables", [])}
        wn = c["wrapped_native"].lower()
        if t in stables:
            return 1.0 / 10 ** self._decimals(t)
        if t == wn:
            ref = next((m for m in self.metas if m.chain == chain and m.address == c.get("usd_ref_pool", "").lower()),
                       None) or self._meta_with(chain, wn, stables)
            if ref is None:
                return None
            return self._via(ref, wn, 1.0 / 10 ** self._decimals(
                ref.token1.address if ref.token0.address.lower() == wn else ref.token0.address))
        m = self._meta_with(chain, t, stables) or self._meta_with(chain, t, {wn})
        if m is None:
            return None
        q = m.token1.address.lower() if m.token0.address.lower() == t else m.token0.address.lower()
        uq = self(chain, q)
        return None if uq is None else self._via(m, t, uq)

    def _via(self, m: PoolMeta, token: str, quote_usd_raw: float) -> float:
        p = self._p1per0(m.address)                           # token1 raw per token0 raw
        if m.token0.address.lower() == token:
            return p * quote_usd_raw                          # 1 raw token0 = p raw token1
        return quote_usd_raw / p
