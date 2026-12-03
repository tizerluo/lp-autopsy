"""SQLite store (WAL) for raw logs, pool states, cursors and the tables later WPs fill (decisions, ledger, ...).

Big integers (sqrtPriceX96, liquidity, feeGrowth*) are stored as decimal TEXT and converted back to Python ints.
Raw logs are stored verbatim as JSON (`data_json`) so decoding always goes through `abi.decode_pool_log`.
"""
from __future__ import annotations

import bisect
import json
import sqlite3
import threading
from pathlib import Path

from lpbot.chain import abi
from lpbot.types import PoolEvent, PoolState

SCHEMA = """
CREATE TABLE IF NOT EXISTS logs(
  chain TEXT NOT NULL, pool TEXT NOT NULL, block INTEGER NOT NULL, log_index INTEGER NOT NULL,
  block_hash TEXT NOT NULL, tx TEXT NOT NULL, topic0 TEXT NOT NULL, data_json TEXT NOT NULL,
  PRIMARY KEY(chain, pool, block, log_index));
CREATE TABLE IF NOT EXISTS states(
  chain TEXT NOT NULL, pool TEXT NOT NULL, block INTEGER NOT NULL, ts INTEGER NOT NULL,
  sqrt_price_x96 TEXT NOT NULL, tick INTEGER NOT NULL, liquidity TEXT NOT NULL,
  fg0 TEXT NOT NULL, fg1 TEXT NOT NULL, fee_protocol INTEGER NOT NULL,
  PRIMARY KEY(chain, pool, block));
CREATE INDEX IF NOT EXISTS states_chain_block ON states(chain, block);
CREATE INDEX IF NOT EXISTS states_pool_ts ON states(chain, pool, ts);
CREATE TABLE IF NOT EXISTS cursors(
  chain TEXT NOT NULL, pool TEXT NOT NULL, last_block INTEGER NOT NULL, PRIMARY KEY(chain, pool));
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, slot TEXT, pool TEXT, arm TEXT, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, slot TEXT, pool TEXT, arm TEXT, scale TEXT, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, slot TEXT, pool TEXT, arm TEXT, scale TEXT,
  kind TEXT, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kill_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, slot TEXT, trigger TEXT, level TEXT, json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS weekly(week_start TEXT PRIMARY KEY, json TEXT NOT NULL);
"""

_KIND_TOPICS = {
    "swap": (abi.T_SWAP_UNI, abi.T_SWAP_PCS),
    "mint": (abi.T_MINT,),
    "burn": (abi.T_BURN,),
}
# Fallback seconds-per-block used only to extrapolate when fewer than two distinct state blocks are stored.
_DEFAULT_BLOCK_TIME = {"bsc": 0.45, "robinhood": 0.25}


def _hex_int(x: str | int) -> int:
    return x if isinstance(x, int) else int(x, 16)


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.lock = threading.RLock()
        self.db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self._bt: dict[str, tuple[int, list[int], list[int]]] = {}   # chain -> (data_version, blocks, ts)

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------------ logs
    def insert_logs(self, chain: str, pool: str, raw_logs: list[dict]) -> int:
        """Idempotent insert of raw eth_getLogs entries; returns the number of NEW rows (dedupe on PK)."""
        pool = pool.lower()
        rows = []
        for lg in raw_logs:
            if lg.get("removed"):
                continue
            rows.append((chain, pool, _hex_int(lg["blockNumber"]), _hex_int(lg["logIndex"]),
                         lg["blockHash"].lower(), lg["transactionHash"].lower(), lg["topics"][0].lower(),
                         json.dumps(lg, separators=(",", ":"))))
        with self.lock:
            before = self.db.total_changes
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR IGNORE INTO logs VALUES(?,?,?,?,?,?,?,?)", rows)
            self.db.execute("COMMIT")
            return self.db.total_changes - before

    def log_keys(self, chain: str, pool: str, from_block: int, to_block: int | None = None) -> list[tuple[int, int, str]]:
        """Stored (block, log_index, block_hash) with block >= from_block (and <= to_block if given)."""
        q = "SELECT block, log_index, block_hash FROM logs WHERE chain=? AND pool=? AND block>=?"
        args: list = [chain, pool.lower(), from_block]
        if to_block is not None:
            q += " AND block<=?"
            args.append(to_block)
        with self.lock:
            return [(r[0], r[1], r[2]) for r in self.db.execute(q + " ORDER BY block, log_index", args)]

    def raw_logs(self, chain: str, pool: str, from_block: int | None = None, to_block: int | None = None) -> list[dict]:
        with self.lock:
            return [json.loads(r[0]) for r in self._log_rows(chain, pool, from_block, to_block, None)]

    def delete_logs_from(self, chain: str, pool: str, block: int) -> int:
        """Reorg handling: drop every stored log with block >= `block`. Returns rows deleted."""
        with self.lock:
            cur = self.db.execute("DELETE FROM logs WHERE chain=? AND pool=? AND block>=?", (chain, pool.lower(), block))
            return cur.rowcount

    def count_logs(self, chain: str, pool: str) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM logs WHERE chain=? AND pool=?", (chain, pool.lower())).fetchone()[0]

    def _log_rows(self, chain, pool, from_block, to_block, kinds):
        q = "SELECT data_json FROM logs WHERE chain=? AND pool=?"
        args: list = [chain, pool.lower()]
        if from_block is not None:
            q += " AND block>=?"
            args.append(from_block)
        if to_block is not None:
            q += " AND block<=?"
            args.append(to_block)
        if kinds is not None:
            topics = [t for k in kinds for t in _KIND_TOPICS[k]]
            q += f" AND topic0 IN ({','.join('?' * len(topics))})"
            args += topics
        return self.db.execute(q + " ORDER BY block, log_index", args).fetchall()

    def events(self, chain: str, pool: str, from_block: int | None = None, to_block: int | None = None,
               kinds: tuple[str, ...] | None = None) -> list[PoolEvent]:
        """Decoded Swap/Mint/Burn events ordered by (block, log_index), `ts` filled via block_ts.

        `kinds` optionally restricts to a subset of ("swap", "mint", "burn"). Other pool logs (Collect...) are skipped.
        """
        from dataclasses import replace
        with self.lock:
            rows = self._log_rows(chain, pool, from_block, to_block, kinds)
        out: list[PoolEvent] = []
        have_ts = self._ts_table(chain)[1] != []
        for (data_json,) in rows:
            ev = abi.decode_pool_log(json.loads(data_json))
            if ev is None:
                continue
            out.append(replace(ev, ts=self.block_ts(chain, ev.block)) if have_ts else ev)
        return out

    # ------------------------------------------------------------------ states
    def insert_state(self, chain: str, pool: str, st: PoolState) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO states VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (chain, pool.lower(), st.block, st.ts, str(st.sqrt_price_x96), st.tick, str(st.liquidity),
                             str(st.fee_growth_global0_x128), str(st.fee_growth_global1_x128), st.fee_protocol))
            self._bt.pop(chain, None)

    @staticmethod
    def _state(r) -> PoolState:
        return PoolState(r["block"], r["ts"], int(r["sqrt_price_x96"]), r["tick"], int(r["liquidity"]),
                         int(r["fg0"]), int(r["fg1"]), r["fee_protocol"])

    def states(self, chain: str, pool: str, t0: int | None = None, t1: int | None = None) -> list[PoolState]:
        """States of a pool with t0 <= ts <= t1 (open-ended if None), ordered by block."""
        q = "SELECT * FROM states WHERE chain=? AND pool=?"
        args: list = [chain, pool.lower()]
        if t0 is not None:
            q += " AND ts>=?"
            args.append(t0)
        if t1 is not None:
            q += " AND ts<=?"
            args.append(t1)
        with self.lock:
            return [self._state(r) for r in self.db.execute(q + " ORDER BY block", args)]

    def state_at(self, chain: str, pool: str, ts: int, *, fallback_after: bool = False) -> PoolState | None:
        """Latest stored state with state.ts <= ts; if none and `fallback_after`, the earliest one after ts."""
        with self.lock:
            r = self.db.execute("SELECT * FROM states WHERE chain=? AND pool=? AND ts<=? ORDER BY ts DESC, block DESC LIMIT 1",
                                (chain, pool.lower(), ts)).fetchone()
            if r is None and fallback_after:
                r = self.db.execute("SELECT * FROM states WHERE chain=? AND pool=? AND ts>? ORDER BY ts, block LIMIT 1",
                                    (chain, pool.lower(), ts)).fetchone()
        return self._state(r) if r else None

    # ------------------------------------------------------------------ block <-> time
    def _ts_table(self, chain: str) -> tuple[int, list[int], list[int]]:
        with self.lock:
            ver = self.db.execute("PRAGMA data_version").fetchone()[0]
            cached = self._bt.get(chain)
            if cached is None or cached[0] != ver:
                rows = self.db.execute("SELECT block, MIN(ts) FROM states WHERE chain=? GROUP BY block ORDER BY block",
                                       (chain,)).fetchall()
                cached = (ver, [r[0] for r in rows], [r[1] for r in rows])
                self._bt[chain] = cached
            return cached

    def block_ts(self, chain: str, block: int) -> int:
        """Unix ts of `block`: exact if any stored state sits on it, else linear interpolation between the nearest
        stored state blocks, else extrapolation with the chain's typical block time (from stored states)."""
        _, bs, ts = self._ts_table(chain)
        if not bs:
            raise LookupError(f"block_ts: no stored states for chain {chain!r}")
        i = bisect.bisect_left(bs, block)
        if i < len(bs) and bs[i] == block:
            return ts[i]
        if 0 < i < len(bs):
            b0, b1, t0, t1 = bs[i - 1], bs[i], ts[i - 1], ts[i]
            return round(t0 + (t1 - t0) * (block - b0) / (b1 - b0))
        spb = self._sec_per_block(chain, bs, ts)
        return round(ts[0] - (bs[0] - block) * spb) if i == 0 else round(ts[-1] + (block - bs[-1]) * spb)

    @staticmethod
    def _sec_per_block(chain, bs, ts) -> float:
        if len(bs) >= 2 and ts[-1] > ts[0]:
            return (ts[-1] - ts[0]) / (bs[-1] - bs[0])
        return _DEFAULT_BLOCK_TIME.get(chain, 1.0)

    def block_at_ts(self, chain: str, ts: int) -> int:
        """Approximate inverse of block_ts (same interpolation/extrapolation rules); returns an int block."""
        _, bs, tss = self._ts_table(chain)
        if not bs:
            raise LookupError(f"block_at_ts: no stored states for chain {chain!r}")
        i = bisect.bisect_left(tss, ts)
        if i < len(bs) and tss[i] == ts:
            return bs[i]
        if 0 < i < len(bs):
            b0, b1, t0, t1 = bs[i - 1], bs[i], tss[i - 1], tss[i]
            return round(b0 + (b1 - b0) * (ts - t0) / (t1 - t0)) if t1 > t0 else b0
        spb = self._sec_per_block(chain, bs, tss)
        return round(bs[0] - (tss[0] - ts) / spb) if i == 0 else round(bs[-1] + (ts - tss[-1]) / spb)

    def block_bound_after_ts(self, chain: str, ts: int) -> int | None:
        """Smallest stored state block whose ts > `ts` (None if none): block_ts interpolates between stored states, so
        every block above this bound has block_ts > ts. Lets readers bound log scans (the rebuild was quadratic)."""
        _, bs, tss = self._ts_table(chain)
        i = bisect.bisect_right(tss, ts)
        return bs[i] if i < len(bs) else None

    # ------------------------------------------------------------------ cursors
    def cursor(self, chain: str, pool: str) -> int | None:
        with self.lock:
            r = self.db.execute("SELECT last_block FROM cursors WHERE chain=? AND pool=?", (chain, pool.lower())).fetchone()
        return r[0] if r else None

    def set_cursor(self, chain: str, pool: str, last_block: int) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO cursors VALUES(?,?,?)", (chain, pool.lower(), last_block))
