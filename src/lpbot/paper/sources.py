"""Event sources for the paper engine (architecture spec §2, §7): recorded fixtures (offline) and the WP3 Store (live).

`EventSource` protocol
  pools() -> list[str]                          "chain:address" keys the source can serve
  meta(pool_key) -> PoolMeta
  initial_snapshot(pool_key) -> FullSnapshot    the replay starts here (events with block <= snapshot block are skipped)
  events_until(pool_key, ts, after=None)        events (Swap/Mint/Burn/Flash, `.ts` filled) with ts <= `ts`, ordered by
                                                (block, log_index); `after=(block, log_index)` skips what the caller has
                                                already applied (so repeated calls are incremental)
  usd(chain, token, ts) -> float                USD per whole token at `ts` (causal: uses data at or before `ts`)

USD rules (both sources): stables = 1; the wrapped native via the chain's `usd_ref_pool`; any other token via a pool pairing
it with a stable (preferred) or with the wrapped native, times the paired token's USD.
"""
from __future__ import annotations

import bisect
from dataclasses import replace
from typing import Iterator, Protocol

from lpbot import config, fixtures_io
from lpbot.accounting import decode_events
from lpbot.feeds.pricing import PricingError, UsdPricer, raw_price
from lpbot.types import FullSnapshot, PoolMeta, SwapEvent
from lpbot.v4.codec import V4InitializeEvent, decode_v4_log, is_v4_dex


class EventSource(Protocol):
    def pools(self) -> list[str]: ...
    def meta(self, pool_key: str) -> PoolMeta: ...
    def initial_snapshot(self, pool_key: str) -> FullSnapshot: ...
    def events_until(self, pool_key: str, ts: int, after: tuple[int, int] | None = None) -> Iterator: ...
    def usd(self, chain: str, token: str, ts: int) -> float: ...


def split_key(pool_key: str) -> tuple[str, str]:
    chain, addr = pool_key.split(":", 1)
    return chain, addr.lower()


# ----------------------------------------------------------------------------- fixtures
class _BlockClock:
    """Monotone piecewise-linear block -> ts map from (block, ts) pairs; linear extrapolation with the nearest slope."""

    def __init__(self, pairs: list[tuple[int, int]], default_spb: float = 1.0):
        by_block: dict[int, int] = {}
        for b, t in pairs:
            by_block[b] = min(t, by_block.get(b, t))
        bs = sorted(by_block)
        ts: list[int] = []
        for b in bs:                                   # enforce monotone ts (guards against clock jitter)
            ts.append(max(by_block[b], ts[-1]) if ts else by_block[b])
        self.bs, self.ts = bs, ts
        self.spb = default_spb
        if len(bs) >= 2 and ts[-1] > ts[0]:
            self.spb = (ts[-1] - ts[0]) / (bs[-1] - bs[0])

    def __call__(self, block: int) -> int:
        bs, ts = self.bs, self.ts
        if not bs:
            raise LookupError("no (block, ts) pairs")
        i = bisect.bisect_left(bs, block)
        if i < len(bs) and bs[i] == block:
            return ts[i]
        if 0 < i < len(bs):
            b0, b1, t0, t1 = bs[i - 1], bs[i], ts[i - 1], ts[i]
            return round(t0 + (t1 - t0) * (block - b0) / (b1 - b0))
        if i == 0:
            slope = (ts[1] - ts[0]) / (bs[1] - bs[0]) if len(bs) >= 2 and ts[1] > ts[0] else self.spb
            return round(ts[0] - (bs[0] - block) * slope)
        slope = (ts[-1] - ts[-2]) / (bs[-1] - bs[-2]) if len(bs) >= 2 and ts[-1] > ts[-2] else self.spb
        return round(ts[-1] + (block - bs[-1]) * slope)


class _PriceSeries:
    """Step function sqrtPriceX96(ts) built from checkpoints/snapshots/swap events of one pool (causal lookups)."""

    def __init__(self, points: list[tuple[int, int]]):
        pts = sorted(points, key=lambda p: p[0])
        self.ts = [p[0] for p in pts]
        self.sp = [p[1] for p in pts]

    def at(self, ts: int) -> int:
        i = bisect.bisect_right(self.ts, ts) - 1
        return self.sp[max(i, 0)]


def _px_in_other(meta: PoolMeta, sqrt_price_x96: int, token: str) -> float:
    """Price of `token` in whole units of the pool's other token (decimals-adjusted)."""
    p01 = raw_price(sqrt_price_x96) * 10.0 ** (meta.token0.decimals - meta.token1.decimals)
    return p01 if token == meta.token0.address else 1.0 / p01


class _UsdByPools:
    """Shared USD logic over `price(pool_key, ts) -> sqrtPriceX96` lookups."""

    def __init__(self, metas: dict[str, PoolMeta], chains_cfg: dict, price):
        self.metas, self.cfg, self._price = metas, chains_cfg, price

    def usd(self, chain: str, token: str, ts: int) -> float:
        token = token.lower()
        c = self.cfg[chain]
        stables = {s.lower() for s in c.get("stables", [])}
        if token in stables:
            return 1.0
        native = c["wrapped_native"].lower()
        if token == native:
            ref = c.get("usd_ref_pool")
            if ref:
                key = f"{chain}:{ref.lower()}"
                m = self.metas.get(key)
                if m is not None:
                    other = m.token1.address if token == m.token0.address else m.token0.address
                    if token in (m.token0.address, m.token1.address) and other in stables:
                        return _px_in_other(m, self._price(key, ts), token)
            raise PricingError(f"{chain}: wrapped native has no usable usd_ref_pool")
        cands: list[tuple[int, str, PoolMeta]] = []
        for key, m in self.metas.items():
            if m.chain != chain or token not in (m.token0.address, m.token1.address):
                continue
            other = m.token1.address if token == m.token0.address else m.token0.address
            if other in stables:
                cands.append((0, key, m))
            elif other == native:
                cands.append((1, key, m))
        for _, key, m in sorted(cands, key=lambda c: c[0]):
            other = m.token1.address if token == m.token0.address else m.token0.address
            px = _px_in_other(m, self._price(key, ts), token)
            return px * (1.0 if other in stables else self.usd(chain, native, ts))
        raise PricingError(f"{chain}: no price path for token {token}")


class FixtureSource:
    """EventSource over a recorded run (`fixtures/live/<run>/`). Event ts = block->ts interpolated from the run's
    checkpoint/snapshot (block, ts) pairs (monotone linear, extrapolated with the nearest slope). Only the FIRST full
    snapshot of each pool is the replay start; later snapshots are ignored (they are verification data)."""

    def __init__(self, run_path, chains_cfg: dict | None = None):
        self.run = run_path
        self.cfg = chains_cfg if chains_cfg is not None else config.load("chains")
        self._metas = fixtures_io.metas(run_path)
        self._snaps: dict[str, FullSnapshot] = {}
        pairs: dict[str, list[tuple[int, int]]] = {}
        for key, m in self._metas.items():
            snaps = fixtures_io.full_snapshots(run_path, m.chain, m.address)
            if not snaps:
                continue
            self._snaps[key] = snaps[0]
            cps = fixtures_io.checkpoints(run_path, m.chain, m.address)
            for st in [s.state for s in snaps] + cps:
                pairs.setdefault(m.chain, []).append((st.block, st.ts))
        self._clock = {ch: _BlockClock(p) for ch, p in pairs.items()}
        self._events: dict[str, list] = {}
        self._ev_ts: dict[str, list[int]] = {}
        self._ev_keys: dict[str, list[tuple[int, int]]] = {}
        px: dict[str, list[tuple[int, int]]] = {}
        for key, snap in self._snaps.items():
            m = self._metas[key]
            clock = self._clock[m.chain]
            evs = []
            for ev in decode_events(fixtures_io.raw_logs(run_path, m.chain, m.address)):
                if ev.block > snap.state.block:
                    evs.append(replace(ev, ts=clock(ev.block)))
            self._events[key] = evs
            self._ev_ts[key] = [e.ts for e in evs]
            self._ev_keys[key] = [(e.block, e.log_index) for e in evs]
            pts = [(snap.state.ts, snap.state.sqrt_price_x96)]
            pts += [(c.ts, c.sqrt_price_x96) for c in fixtures_io.checkpoints(run_path, m.chain, m.address)]
            pts += [(e.ts, e.sqrt_price_x96) for e in evs if isinstance(e, SwapEvent)]
            px[key] = pts
        # tie-break equal ts: swaps are appended after checkpoints, and sorting is stable -> swap price wins (latest)
        self._px = {k: _PriceSeries(v) for k, v in px.items()}
        self._usd = _UsdByPools(self._metas, self.cfg, lambda key, ts: self._px[key].at(ts))

    # ------------------------------------------------------------------ protocol
    def pools(self) -> list[str]:
        return list(self._snaps)

    def meta(self, pool_key: str) -> PoolMeta:
        return self._metas[pool_key]

    def initial_snapshot(self, pool_key: str) -> FullSnapshot:
        return self._snaps[pool_key]

    def events_until(self, pool_key: str, ts: int, after: tuple[int, int] | None = None) -> Iterator:
        evs, tss = self._events[pool_key], self._ev_ts[pool_key]
        end = bisect.bisect_right(tss, ts)
        start = 0
        if after is not None:                        # events are sorted by (block, log_index)
            start = bisect.bisect_right(self._ev_keys[pool_key], after)
        return iter(evs[start:end])

    def usd(self, chain: str, token: str, ts: int) -> float:
        return self._usd.usd(chain, token, ts)

    # ------------------------------------------------------------------ extras
    def span(self) -> tuple[int, int]:
        """(earliest snapshot ts, latest checkpoint/event ts) over all pools."""
        lo = min(s.state.ts for s in self._snaps.values())
        hi = max(max(p.ts) for p in self._px.values())
        return lo, hi


# ----------------------------------------------------------------------------- store (live)
class StoreSource:
    """EventSource over the WP3 `Store` (live runner; WP8 wires `snapshot_provider`).

    snapshot_provider(pool_key) -> FullSnapshot of the pool at the replay start block (cached after the first call).
    Events come from the stored raw logs (so Flash is included), ts from `Store.block_ts`; USD from `UsdPricer`.
    """

    def __init__(self, store, snapshot_provider, chains_cfg: dict, metas: dict[str, PoolMeta]):
        self.store, self._provider, self.cfg, self._metas = store, snapshot_provider, chains_cfg, metas
        self._snaps: dict[str, FullSnapshot] = {}
        self._pricer = UsdPricer(store, chains_cfg, metas)

    def pools(self) -> list[str]:
        return list(self._metas)

    def meta(self, pool_key: str) -> PoolMeta:
        return self._metas[pool_key]

    def initial_snapshot(self, pool_key: str) -> FullSnapshot:
        if pool_key not in self._snaps:
            self._snaps[pool_key] = self._provider(pool_key)
        return self._snaps[pool_key]

    def events_until(self, pool_key: str, ts: int, after: tuple[int, int] | None = None) -> Iterator:
        chain, pool = split_key(pool_key)
        meta = self._metas[pool_key]
        snap_block = self.initial_snapshot(pool_key).state.block
        from_block = max(snap_block + 1, after[0] if after else 0)
        to_block = self.store.block_bound_after_ts(chain, ts) if hasattr(self.store, "block_bound_after_ts") else None
        raw = self.store.raw_logs(chain, pool, from_block, to_block)
        if is_v4_dex(meta.dex):
            decoded = [ev for lg in raw if (ev := decode_v4_log(meta.dex, lg)) is not None and not isinstance(ev, V4InitializeEvent)]
        else:
            decoded = decode_events(raw)
        for ev in decoded:
            if ev.block <= snap_block or (after is not None and (ev.block, ev.log_index) <= after):
                continue
            ev = replace(ev, ts=self.store.block_ts(chain, ev.block))
            if ev.ts > ts:
                break
            yield ev

    def usd(self, chain: str, token: str, ts: int) -> float:
        return self._pricer.usd(chain, token, ts)
