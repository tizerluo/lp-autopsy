"""Pollers: raw event logs (with reorg repair) and periodic pool-state checkpoints.

`rpc` is any object exposing `head()`, `get_logs(frm, to, address)`, `eth_call(to, data, block)` and `.chain`
(the real `lpbot.chain.rpc.Rpc` or a test fake). Read-only.
"""
from __future__ import annotations

from lpbot.chain import snapshot
from lpbot.feeds.store import Store
from lpbot.types import PoolState


def _key(lg: dict) -> tuple[int, int]:
    return int(lg["blockNumber"], 16), int(lg["logIndex"], 16)


class EventPoller:
    """Idempotent, gap-free log ingestion. Each step re-scans (cursor - reorg_depth + 1 .. head):

    - stored logs whose block hash differs from the chain's, or that disappeared, mark a reorg: everything stored
      from the earliest such block on is deleted and the fresh logs re-inserted;
    - the cursor then advances to the head used for the scan.
    A reorg deeper than `reorg_depth` is not detected.
    """

    def __init__(self, rpc, store: Store, chain: str, pools: list[str], reorg_depth: int = 64,
                 max_span: int | None = None, initial_lookback: int = 0):
        self.rpc, self.store, self.chain = rpc, store, chain
        self.pools = [p.lower() for p in pools]
        self.reorg_depth, self.max_span, self.initial_lookback = reorg_depth, max_span, initial_lookback
        self.reorgs: list[tuple[str, int]] = []      # (pool, first changed block) history, for ops/tests

    def _fetch(self, pool: str, frm: int, to: int) -> list[dict]:
        span = self.max_span or (to - frm + 1)
        out: list[dict] = []
        for lo in range(frm, to + 1, span):
            out.extend(self.rpc.get_logs(lo, min(to, lo + span - 1), pool))
        return [lg for lg in out if not lg.get("removed") and lg["address"].lower() == pool]

    def step_pool(self, pool: str, head: int) -> int:
        pool = pool.lower()
        cur = self.store.cursor(self.chain, pool)
        start = max(0, head - self.initial_lookback) if cur is None else max(0, cur - self.reorg_depth + 1)
        if start > head:                      # head went backwards behind the whole window: rescan from head
            start = max(0, head - self.reorg_depth + 1)
        fresh = self._fetch(pool, start, head)
        new_hash = {_key(lg): lg["blockHash"].lower() for lg in fresh}
        bad = [b for b, i, h in self.store.log_keys(self.chain, pool, start) if new_hash.get((b, i)) != h]
        if bad:
            self.store.delete_logs_from(self.chain, pool, min(bad))
            self.reorgs.append((pool, min(bad)))
        n = self.store.insert_logs(self.chain, pool, fresh)
        self.store.set_cursor(self.chain, pool, head)
        return n

    def step(self) -> int:
        """One poll over all pools; returns the number of NEW stored log rows (re-inserted reorg rows count)."""
        head = self.rpc.head()
        return sum(self.step_pool(p, head) for p in self.pools)


class StatePoller:
    """Stores slot0/liquidity/feeGrowthGlobal checkpoints (one Multicall3 eth_call = one block for all pools)."""

    def __init__(self, rpc, store: Store, chain: str, pools: list[str]):
        self.rpc, self.store, self.chain = rpc, store, chain
        self.pools = [p.lower() for p in pools]

    def step(self) -> list[PoolState]:
        states = snapshot.checkpoint(self.rpc, self.pools)
        for p, st in zip(self.pools, states):
            self.store.insert_state(self.chain, p, st)
        return states
