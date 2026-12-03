"""USD pricing from stored pool states + hourly pool-price series.

Floats are fine here (USD accounting / statistics); chain values stay ints until the last step.
"""
from __future__ import annotations

import math

from lpbot.feeds.store import Store
from lpbot.types import PoolMeta, PoolState

HOUR = 3600
_LN2_96 = 96 * math.log(2)


class PricingError(LookupError):
    """No price path (or no stored state) for a token."""


def log_price(sqrt_price_x96: int) -> float:
    """ln P with P = (sqrtPriceX96 / 2**96)**2 in raw token1/token0 units."""
    return 2.0 * (math.log(sqrt_price_x96) - _LN2_96)


def raw_price(sqrt_price_x96: int) -> float:
    return (sqrt_price_x96 / 2 ** 96) ** 2


class UsdPricer:
    """usd(chain, token, ts): stables = 1.0; wrapped native via chains.yaml `usd_ref_pool`; any other token via a
    pool in `metas` pairing it with a stable (preferred) or with the wrapped native. Uses the latest stored state at
    or before `ts` (falls back to the earliest state after `ts` if the pool has none before)."""

    def __init__(self, store: Store, chains_cfg: dict, metas: dict[str, PoolMeta]):
        self.store, self.cfg, self.metas = store, chains_cfg, metas

    # -- helpers
    def _stables(self, chain: str) -> set[str]:
        return {s.lower() for s in self.cfg[chain].get("stables", [])}

    def _native(self, chain: str) -> str:
        return self.cfg[chain]["wrapped_native"].lower()

    def _meta(self, chain: str, pool: str) -> PoolMeta:
        m = self.metas.get(f"{chain}:{pool.lower()}")
        if m is None:
            raise PricingError(f"no PoolMeta for {chain}:{pool}")
        return m

    def _state(self, meta: PoolMeta, ts: int) -> PoolState | None:
        return self.store.state_at(meta.chain, meta.address, ts, fallback_after=True)

    @staticmethod
    def _px_in_other(meta: PoolMeta, st: PoolState, token: str) -> float:
        """Price of `token` (one whole token) in whole units of the pool's other token, decimals-adjusted."""
        p01 = raw_price(st.sqrt_price_x96) * 10.0 ** (meta.token0.decimals - meta.token1.decimals)   # token0 in token1
        return p01 if token == meta.token0.address else 1.0 / p01

    def pool_price(self, chain: str, pool: str, ts: int, token: str) -> float:
        """Price of `token` in units of the other token of `pool` (decimals-adjusted) at `ts`."""
        meta = self._meta(chain, pool)
        st = self._state(meta, ts)
        if st is None:
            raise PricingError(f"no stored state for {chain}:{pool}")
        return self._px_in_other(meta, st, token.lower())

    # -- API
    def usd(self, chain: str, token: str, ts: int) -> float:
        token = token.lower()
        if token in self._stables(chain):
            return 1.0
        native = self._native(chain)
        if token == native:
            ref = self.cfg[chain].get("usd_ref_pool")
            if ref:
                m = self._meta(chain, ref)
                other = m.token1.address if token == m.token0.address else m.token0.address
                if token in (m.token0.address, m.token1.address) and other in self._stables(chain):
                    return self.pool_price(chain, ref, ts, token)
            raise PricingError(f"{chain}: wrapped native {token} has no usable usd_ref_pool")
        stables = self._stables(chain)
        cands: list[tuple[int, PoolMeta]] = []
        for m in self.metas.values():
            if m.chain != chain or token not in (m.token0.address, m.token1.address):
                continue
            other = m.token1.address if token == m.token0.address else m.token0.address
            if other in stables:
                cands.append((0, m))
            elif other == native:
                cands.append((1, m))
        errs = []
        for _, m in sorted(cands, key=lambda c: c[0]):
            st = self._state(m, ts)
            if st is None:
                errs.append(f"{m.address}: no state")
                continue
            other = m.token1.address if token == m.token0.address else m.token0.address
            px = self._px_in_other(m, st, token)
            return px * (1.0 if other in stables else self.usd(chain, native, ts))
        raise PricingError(f"{chain}: no price path for token {token} ({'; '.join(errs) or 'no pool pairs it with a stable or the wrapped native'})")


def hourly_log_prices(store: Store, chain: str, pool: str, t0: int, t1: int) -> list[tuple[int, float]]:
    """[(hour_start_ts, ln P)] for every hour start h with floor(t0) <= h <= floor(t1).

    P = (sqrtPriceX96/2**96)**2 (raw token1/token0). Per hour the LAST observation (swap sqrtPrice or stored state,
    by block order) wins; hours without observations carry the previous value forward. The carry-in value is the last
    observation before t0 within a small look-back; hours before the first known observation are omitted.
    """
    h0, h1 = t0 // HOUR * HOUR, t1 // HOUR * HOUR
    margin = 600   # blocks of slack around the interpolated range
    lo = store.block_at_ts(chain, h0 - HOUR) - margin
    hi = store.block_at_ts(chain, h1 + HOUR) + margin
    obs: list[tuple[int, int, int, int]] = []        # (block, kind, ts, sqrtP)  kind 0 = swap, 1 = state (end of block)
    for ev in store.events(chain, pool, lo, hi, kinds=("swap",)):
        obs.append((ev.block, 0, ev.ts, ev.sqrt_price_x96))
    for st in store.states(chain, pool, h0 - HOUR, h1 + HOUR - 1):
        obs.append((st.block, 1, st.ts, st.sqrt_price_x96))
    obs.sort()
    last: dict[int, float] = {}
    carry: float | None = None
    for _, _, ts, sp in obs:
        if sp <= 0:
            continue
        h = ts // HOUR * HOUR
        if h < h0:
            carry = log_price(sp)
        elif h <= h1:
            last[h] = log_price(sp)
    out, cur = [], carry
    for h in range(h0, h1 + 1, HOUR):
        cur = last.get(h, cur)
        if cur is not None:
            out.append((h, cur))
    return out
