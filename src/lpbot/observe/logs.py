"""Per-chain address-list polling with explicit, recoverable data gaps. No shared runner changes."""
from collections import defaultdict

from lpbot.feeds.logs_fallback import make_logs_source
from lpbot.v4.codec import _topic_bytes32, v4_swap_and_modify_topics


def validate(rows, pools, first, last):
    if not isinstance(rows, list):
        raise ValueError("invalid log response")
    seen = {}
    for row in rows:
        if (not isinstance(row, dict) or row.get("address", "").lower() not in pools
                or not first <= int(row.get("blockNumber", "-0x1"), 16) <= last):
            raise ValueError("invalid log scope")
        key = row["address"].lower(), int(row["blockNumber"], 16), int(row["logIndex"], 16)
        if key in seen and seen[key] != row:
            raise ValueError("conflicting duplicate log")
        seen[key] = row
    return list(seen.values())


def validate_v4(rows, pool_manager, pool_ids, first, last):
    if not isinstance(rows, list):
        raise ValueError("invalid v4 log response")
    pm = pool_manager.lower()
    seen = {}
    for row in rows:
        topics = row.get("topics") if isinstance(row, dict) else None
        if (not isinstance(row, dict) or row.get("address", "").lower() != pm
                or not isinstance(topics, list) or len(topics) < 2
                or _topic_bytes32(topics[1]) not in pool_ids
                or not first <= int(row.get("blockNumber", "-0x1"), 16) <= last):
            raise ValueError("invalid v4 log scope")
        pid = _topic_bytes32(topics[1])
        key = pid, int(row["blockNumber"], 16), int(row["logIndex"], 16)
        if key in seen and seen[key] != row:
            raise ValueError("conflicting duplicate v4 log")
        seen[key] = row
    return list(seen.values())


class BatchLogs:
    def __init__(self, store, rpc, chain, cfg, *, gap, filled, error, paid_post, last_paid):
        self.store, self.rpc, self.chain, self.cfg = store, rpc, chain, cfg
        self.gap, self.filled, self.error = gap, filled, error
        self.paid_post, self.last_paid = paid_post, last_paid
        self.reorgs = 0
        self.last_failed = {}

    def _fetch(self, first, last, pools, hyper, source=None):
        if hyper:
            def counted():
                self.paid_post(self.chain, pools, first, last)
            source = make_logs_source(self.rpc, True, counted)
            if source is self.rpc:
                counted()  # The fake head models a physical archive POST too.
            if source.head() < last:
                raise ValueError("archive source behind requested range")
            if source is self.rpc:  # Offline fakes retain the explicit hyper flag and single-post model.
                counted()
                rows = self.rpc.get_logs(first, last, pools, hyper=True)
            else:
                rows = source.get_logs(first, last, pools)
        else:
            # This exact transport and its head are pinned for the entire public round, including fallback.
            assert source is not None
            rows = (self.rpc.get_logs(first,last,pools,hyper=False) if source is self.rpc
                    else source.get_logs(first,last,pools))
        return validate(rows, set(pools), first, last)

    def _responses(self, first, last, pools, hyper, source=None):
        """One address-list call. Only a failed whole call is retried per pool."""
        try:
            rows = self._fetch(first, last, pools, hyper, source)
            return {pool: [r for r in rows if r["address"].lower() == pool] for pool in pools}
        except Exception as error:
            self.error(self.chain, "archive_batch" if hyper else "logs_batch", error)
        result = {}
        if len(pools) == 1:
            return result
        for pool in pools:
            try:
                result[pool] = self._fetch(first, last, [pool], hyper, source)
            except Exception as error:
                self.error(f"{self.chain}:{pool}", "archive" if hyper else "logs", error)
        return result

    def _apply(self, pool, rows, first, head):
        rows = [row for row in rows if not row.get("removed") and first <= int(row["blockNumber"], 16) <= head]
        hashes = {(int(r["blockNumber"],16),int(r["logIndex"],16)):r["blockHash"].lower() for r in rows}
        previous = {(block,index):block_hash for block,index,block_hash
                    in self.store.log_keys(self.chain,pool,first,head)}
        cursor = self.store.cursor(self.chain,pool)
        bad = [block for (block,index),block_hash in previous.items() if hashes.get((block,index)) != block_hash]
        # A formerly empty block can gain this pool's first log. It revises already-confirmed history too.
        bad += [block for (block,index),block_hash in hashes.items()
                if block <= cursor and previous.get((block,index)) != block_hash]
        if bad:
            self.store.delete_logs_from(self.chain,pool,min(bad))
            self.reorgs += 1
        self.store.insert_logs(self.chain,pool,rows)
        self.store.set_cursor(self.chain,pool,head)

    def _archive(self, ranges, now):
        groups = defaultdict(list)
        for pool, first, last in ranges:
            key = f"{self.chain}:{pool}"
            if self.cfg["hyper_backfill_enabled"] and now-self.last_paid.get(key,-1e30) >= self.cfg["hyper_backfill_retry_seconds"]:
                groups[first,last].append(pool)
        done = set()
        for (first,last), pools in groups.items():
            for pool,rows in self._responses(first,last,pools,True).items():
                self.store.insert_logs(self.chain,pool,[r for r in rows if not r.get("removed")])
                self.store.set_cursor(self.chain,pool,last)
                done.add(pool)
        return done

    def poll(self, required_head, pools, now):
        source = make_logs_source(self.rpc, False, lambda: None)
        try:
            source_head = source.head()
            if type(source_head) is not int or source_head < 0:
                raise ValueError("invalid public log source head")
        except Exception as error:
            self.error(self.chain,"logs_head",error)
            for pool in pools:
                self.gap(f"{self.chain}:{pool}",self.store.cursor(self.chain,pool)+1,required_head,"public_logs_head_unavailable")
            return
        head = min(required_head,source_head)
        complete = source_head >= required_head
        if not complete:
            self.error(self.chain,"logs_source_behind",ValueError("public log source behind primary head"))
            for pool in pools:
                self.gap(f"{self.chain}:{pool}",head+1,required_head,"logs_source_behind")
        retention = self.cfg["public_history_blocks"].get(self.chain)
        floor = max(0,source_head-retention+1) if retention is not None else 0
        ready, old = [], []
        for pool in pools:
            cursor = self.store.cursor(self.chain,pool)
            if cursor is None:
                raise ValueError("observation logs require a genesis cursor")
            if head < cursor:
                self.error(f"{self.chain}:{pool}","logs_source_behind",ValueError("source behind cursor"))
                self.gap(f"{self.chain}:{pool}",head+1,max(cursor,required_head),"logs_source_behind")
                continue
            if cursor+1 < floor:
                if cursor < head:
                    last = min(head,floor-1)
                    self.gap(f"{self.chain}:{pool}",cursor+1,last,"outside_public_history")
                    old.append((pool,cursor+1,last))
            else:
                if now-self.last_failed.get(pool,-1e30) >= self.cfg["state_seconds"]:
                    ready.append(pool)
        for pool in sorted(self._archive(old,now)):
            if floor <= head:
                ready.append(pool)
            elif complete:
                self.filled(f"{self.chain}:{pool}",head)  # The entire requested range needed archive; no public tail exists.
        if not ready:
            return
        starts = {pool:max(floor,0,self.store.cursor(self.chain,pool)-63) for pool in ready}
        first = min(starts.values())
        responses = self._responses(first,head,sorted(ready),False,source)
        failed = []
        for pool in ready:
            key = f"{self.chain}:{pool}"
            if pool not in responses:
                self.last_failed[pool] = now
                start = self.store.cursor(self.chain,pool)+1
                self.gap(key,start,head,"public_logs_unavailable")
                if start <= head:
                    failed.append((pool,start,head))
                continue
            self._apply(pool,responses[pool],starts[pool],head)
            self.last_failed.pop(pool,None)
            if complete:
                self.filled(key,head)
        # An unadvertised BSC/public failure also has a strictly unread range; optional recovery never advances on error.
        for pool in self._archive(failed,now):
            self.last_failed.pop(pool,None)
            if complete:
                self.filled(f"{self.chain}:{pool}",head)

    def _fetch_v4(self, first, last, pool_ids, hyper, protocol, pool_manager, source=None):
        topics = [v4_swap_and_modify_topics(protocol), list(pool_ids)]
        if hyper:
            def counted():
                self.paid_post(self.chain, pool_ids, first, last)
            source = make_logs_source(self.rpc, True, counted)
            if source is self.rpc:
                counted()
            if source.head() < last:
                raise ValueError("archive source behind requested range")
            if source is self.rpc:
                counted()
                rows = self.rpc.get_logs(first, last, pool_manager, topics=topics, hyper=True)
            else:
                rows = source.get_logs(first, last, pool_manager, topics=topics)
        else:
            assert source is not None
            rows = (self.rpc.get_logs(first, last, pool_manager, topics=topics, hyper=False) if source is self.rpc
                    else source.get_logs(first, last, pool_manager, topics=topics))
        return validate_v4(rows, pool_manager, set(pool_ids), first, last)

    def _responses_v4(self, first, last, pool_ids, hyper, protocol, pool_manager, source=None):
        try:
            rows = self._fetch_v4(first, last, pool_ids, hyper, protocol, pool_manager, source)
            return {pid: [r for r in rows if _topic_bytes32(r["topics"][1]) == pid] for pid in pool_ids}
        except Exception as error:
            self.error(self.chain, "archive_v4_batch" if hyper else "logs_v4_batch", error)
        result = {}
        if len(pool_ids) == 1:
            return result
        for pid in pool_ids:
            try:
                result[pid] = self._fetch_v4(first, last, [pid], hyper, protocol, pool_manager, source)
            except Exception as error:
                self.error(f"{self.chain}:{pid}", "archive_v4" if hyper else "logs_v4", error)
        return result

    def _archive_v4(self, ranges, now, protocol, pool_manager):
        groups = defaultdict(list)
        for pid, first, last in ranges:
            key = f"{self.chain}:{pid}"
            if self.cfg["hyper_backfill_enabled"] and now - self.last_paid.get(key, -1e30) >= self.cfg["hyper_backfill_retry_seconds"]:
                groups[first, last].append(pid)
        done = set()
        for (first, last), pids in groups.items():
            for pid, rows in self._responses_v4(first, last, pids, True, protocol, pool_manager).items():
                self.store.insert_logs(self.chain, pid, [r for r in rows if not r.get("removed")])
                self.store.set_cursor(self.chain, pid, last)
                done.add(pid)
        return done

    def poll_v4(self, required_head, pool_ids, now, *, protocol, pool_manager):
        if not pool_ids:
            return
        source = make_logs_source(self.rpc, False, lambda: None)
        try:
            source_head = source.head()
            if type(source_head) is not int or source_head < 0:
                raise ValueError("invalid public log source head")
        except Exception as error:
            self.error(self.chain, "logs_v4_head", error)
            for pid in pool_ids:
                self.gap(f"{self.chain}:{pid}", self.store.cursor(self.chain, pid) + 1, required_head, "public_logs_head_unavailable")
            return
        head = min(required_head, source_head)
        complete = source_head >= required_head
        if not complete:
            self.error(self.chain, "logs_source_behind", ValueError("public log source behind primary head"))
            for pid in pool_ids:
                self.gap(f"{self.chain}:{pid}", head + 1, required_head, "logs_source_behind")
        retention = self.cfg["public_history_blocks"].get(self.chain)
        floor = max(0, source_head - retention + 1) if retention is not None else 0
        ready, old = [], []
        for pid in pool_ids:
            cursor = self.store.cursor(self.chain, pid)
            if cursor is None:
                raise ValueError("observation logs require a genesis cursor")
            if head < cursor:
                self.error(f"{self.chain}:{pid}", "logs_source_behind", ValueError("source behind cursor"))
                self.gap(f"{self.chain}:{pid}", head + 1, max(cursor, required_head), "logs_source_behind")
                continue
            if cursor + 1 < floor:
                if cursor < head:
                    last = min(head, floor - 1)
                    self.gap(f"{self.chain}:{pid}", cursor + 1, last, "outside_public_history")
                    old.append((pid, cursor + 1, last))
            else:
                if now - self.last_failed.get(pid, -1e30) >= self.cfg["state_seconds"]:
                    ready.append(pid)
        for pid in sorted(self._archive_v4(old, now, protocol, pool_manager)):
            if floor <= head:
                ready.append(pid)
            elif complete:
                self.filled(f"{self.chain}:{pid}", head)
        if not ready:
            return
        starts = {pid: max(floor, 0, self.store.cursor(self.chain, pid) - 63) for pid in ready}
        first = min(starts.values())
        responses = self._responses_v4(first, head, sorted(ready), False, protocol, pool_manager, source)
        failed = []
        for pid in ready:
            key = f"{self.chain}:{pid}"
            if pid not in responses:
                self.last_failed[pid] = now
                start = self.store.cursor(self.chain, pid) + 1
                self.gap(key, start, head, "public_logs_unavailable")
                if start <= head:
                    failed.append((pid, start, head))
                continue
            self._apply(pid, responses[pid], starts[pid], head)
            self.last_failed.pop(pid, None)
            if complete:
                self.filled(key, head)
        for pid in self._archive_v4(failed, now, protocol, pool_manager):
            self.last_failed.pop(pid, None)
            if complete:
                self.filled(f"{self.chain}:{pid}", head)
