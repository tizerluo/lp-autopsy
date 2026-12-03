"""Paper-runner-only BSC log sources. A round pins its source and the head that source actually reports.

No writes to the chain. Shared chain.Rpc, the live follower, checkpoints and deterministic replay are unchanged.
"""
from __future__ import annotations

import json
import re
import socket
import threading
import urllib.error
import urllib.request

from lpbot.chain.rpc import Rpc, RpcError, UA

FAIL_ROUNDS = 3
FAIL_S = 120
PROBE_S = 300
RECOVER_PROBES = 3
REQUEST_TIMEOUT_S = 10
LOG_PAGE_BLOCKS = 5000  # observed working publicnode page size; not a consensus or provider-wide hard limit
# Measured 2026-12-02: bsc-rpc.publicnode.com pruned replicas silently return HTTP 200 [] past ~12k blocks.
PUBLIC_HISTORY_BLOCKS = 5000
_REASON = re.compile(r"(?:dns|http_[1-5][0-9]{2}|timeout|conn|rpc_-?[0-9]{1,10}|range_limit|invalid|behind|history_window)")


class LogsUnavailable(RuntimeError):
    """Only a fixed reason category crosses the source boundary; never raw RPC/HTTP error text."""

    def __init__(self, reason):
        self.reason = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else "invalid"
        if self.reason.startswith("rpc_"):
            self.reason = _rpc_reason(int(self.reason[4:]))
        super().__init__(self.reason)


class _RangeLimit(LogsUnavailable):
    pass


def _rpc_reason(code):
    return f"rpc_{code}" if type(code) is int and -(2 ** 31) <= code < 2 ** 31 else "invalid"


def coarse_reason(error):
    """Project structured exception types/status only. Never infer a category by parsing arbitrary error text."""
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, LogsUnavailable):
            return error.reason
        if isinstance(error, urllib.error.HTTPError):
            code = error.code
            return f"http_{code}" if type(code) is int and 100 <= code <= 599 else "invalid"
        if isinstance(error, socket.gaierror):
            return "dns"
        if isinstance(error, TimeoutError):
            return "timeout"
        if isinstance(error, urllib.error.URLError):
            if isinstance(error.reason, BaseException):
                error = error.reason
                continue
            return "conn"
        if isinstance(error, (ConnectionError, OSError)):
            return "conn"
        if isinstance(error, RpcError) and hasattr(error, "code"):
            return _rpc_reason(error.code)
        if isinstance(error.__cause__, BaseException):
            error = error.__cause__
            continue
        return "invalid"
    return "invalid"


def _post(url, payload, *, timeout, retries):
    """One POST, preserving native exceptions until _request projects them. No shared Rpc behavior changes."""
    if retries != 1:
        raise ValueError("log transport requires a single attempt")
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"content-type": "application/json", "user-agent": UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


class _LogsRpc:
    def __init__(self, rpc: Rpc, hyper: bool, counted):
        self.rpc, self.hyper, self.counted = rpc, hyper, counted
        self.chain = rpc.chain

    def _request(self, method, params):
        try:
            url = self.rpc.hyper_url.reveal() if self.hyper else (self.rpc.cfg.logs_rpc or self.rpc.cfg.public_rpc)
            if self.hyper:
                self.counted()  # attempted physical POST, including an ambiguous/failed attempt; never refunded
            result = _post(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                           timeout=REQUEST_TIMEOUT_S, retries=1)
        except Exception as error:
            raise LogsUnavailable(coarse_reason(error)) from None
        if not isinstance(result, dict):
            raise LogsUnavailable("invalid")
        error = result.get("error")
        if error is not None:
            message = str(error.get("message", "")).lower() if isinstance(error, dict) else ""
            if method == "eth_getLogs" and "rate" not in message and any(
                    part in message for part in ("block range", "too many results", "query returned", "response size")):
                raise _RangeLimit("range_limit")
            raise LogsUnavailable(_rpc_reason(error.get("code") if isinstance(error, dict) else None))
        if "result" not in result:
            raise LogsUnavailable("invalid")
        return result["result"]

    def head(self):
        try:
            value = self._request("eth_blockNumber", [])
            if not isinstance(value, str):
                raise ValueError
            head = int(value, 16)
            if head < 0:
                raise ValueError
            return head
        except Exception as error:
            raise LogsUnavailable(coarse_reason(error)) from None

    def get_logs(self, frm, to, address, topics=None):
        out, cursor, span = [], frm, min(LOG_PAGE_BLOCKS, to - frm + 1)
        while cursor <= to:
            hi = min(to, cursor + span - 1)
            flt = {"fromBlock": hex(cursor), "toBlock": hex(hi), "address": address}
            if topics is not None:
                flt["topics"] = topics
            try:
                rows = self._request("eth_getLogs", [flt])
            except _RangeLimit:
                if span <= 1:
                    raise LogsUnavailable("range_limit") from None
                span = max(1, span // 2)
                continue
            try:
                valid = isinstance(rows, list) and all(isinstance(row, dict) and cursor <= int(
                    row.get("blockNumber", "-0x1"), 16) <= hi for row in rows)
            except (TypeError, ValueError):
                valid = False
            if not valid:
                raise LogsUnavailable("invalid")
            out.extend(rows)
            cursor = hi + 1
        return out


def make_logs_source(rpc, hyper, counted):
    """Real Rpc gets a dedicated read transport; existing in-memory poller fakes retain their protocol."""
    return _LogsRpc(rpc, hyper, counted) if isinstance(rpc, Rpc) else rpc


class _Round:
    def __init__(self, rpc, source, head, *, public_history_blocks: int | None = None):
        self.rpc, self.source, self._head = rpc, source, head
        self._public_history_blocks = public_history_blocks
        self._failed, self._lock = False, threading.Lock()
        self.reason = None

    @property
    def failed(self):
        with self._lock:
            return self._failed

    def fail(self, reason=None):
        with self._lock:
            if not self._failed:
                self.reason = LogsUnavailable(reason).reason
            self._failed = True

    def head(self):
        return self._head

    def get_logs(self, frm, to, address):
        if self.failed:
            raise LogsUnavailable(self.reason)
        if frm > to or to > self._head:
            self.fail("behind")
            raise LogsUnavailable(self.reason)
        if (self.source == "publicnode" and self._public_history_blocks is not None
                and self._head - frm + 1 > self._public_history_blocks):
            self.fail("history_window")
            raise LogsUnavailable(self.reason)
        try:
            return self.rpc.get_logs(frm, to, address)
        except Exception as error:
            self.fail(coarse_reason(error))
            raise LogsUnavailable(self.reason) from None


class LogsFallback:
    """One circuit breaker per BSC polling round, shared across pool workers (not one failure per pool)."""
    def __init__(self, rpc, clock, emit, *, source_factory=make_logs_source, prefer_hyper=False,
                 public_history_blocks: int | None = PUBLIC_HISTORY_BLOCKS):
        self.clock, self.emit, self.direct_hyper = clock, emit, prefer_hyper
        self.public_history_blocks = public_history_blocks
        self._lock = threading.Lock()
        self.hyper_calls = 0
        self.public = source_factory(rpc, False, self._hyper_call)
        self.hyper = source_factory(rpc, True, self._hyper_call)
        self.source = "hyperrpc" if prefer_hyper else "publicnode"
        self.since = int(clock())
        self.failures, self.failed_since, self.probe_ok = 0, None, 0
        self.next_probe = clock() + PROBE_S

    def _hyper_call(self):
        with self._lock:
            self.hyper_calls += 1

    def status(self):
        with self._lock:
            return {"logs_source": self.source, "logs_source_since": self.since, "hyper_calls": self.hyper_calls}

    def _switch(self, source, reason, now):
        if source == self.source:
            return
        previous = self.source
        with self._lock:
            self.source, self.since = source, int(now)
        self.failures, self.failed_since, self.probe_ok = 0, None, 0
        self.next_probe = now + PROBE_S
        self.emit("logs_source_switch", **{"chain": "bsc", "from": previous, "to": source, "reason": reason})

    def _failed_primary_round(self, now):
        self.failures += 1
        if self.failed_since is None:
            self.failed_since = now
        if self.failures >= FAIL_ROUNDS:
            self._switch("hyperrpc", "primary_errors", now)
        elif now - self.failed_since >= FAIL_S:
            self._switch("hyperrpc", "primary_timeout", now)

    def _outside_public_history(self, head: int, min_from_block: int | None) -> bool:
        return (self.public_history_blocks is not None and min_from_block is not None
                and head - min_from_block + 1 > self.public_history_blocks)

    def begin_poll(self, now, pools, min_head=0, *, head_failed=False, min_from_block: int | None = None):
        if head_failed:
            self._switch("hyperrpc", "head_failed", now)
        if self.source == "publicnode" and self.failed_since is not None and now - self.failed_since >= FAIL_S:
            self._switch("hyperrpc", "primary_timeout", now)
        probed_head = None
        if self.source == "hyperrpc" and not self.direct_hyper and now >= self.next_probe:
            self.next_probe = now + PROBE_S
            try:
                if head_failed or not pools:
                    raise LogsUnavailable("invalid")
                probed_head = self.public.head()
                if probed_head < min_head:
                    raise LogsUnavailable("behind")
                if self._outside_public_history(probed_head, min_from_block):
                    raise LogsUnavailable("history_window")
                self.public.get_logs(probed_head, probed_head, pools[0])
                self.probe_ok += 1
            except Exception:
                self.probe_ok, probed_head = 0, None
            if self.probe_ok >= RECOVER_PROBES:
                self._switch("publicnode", "public_recovered", now)
        selected = self.public if self.source == "publicnode" else self.hyper
        try:
            head = probed_head if self.source == "publicnode" and probed_head is not None else selected.head()
            if head < min_head:
                raise LogsUnavailable("behind")
            if self.source == "publicnode" and self._outside_public_history(head, min_from_block):
                self._switch("hyperrpc", "history_window", now)
                head = self.hyper.head()
                if head < min_head:
                    raise LogsUnavailable("behind")
                return _Round(self.hyper, self.source, head)
        except Exception as error:
            reason = coarse_reason(error)
            if self.source == "publicnode":
                self._failed_primary_round(now)
                if self.source == "hyperrpc":
                    try:
                        head = self.hyper.head()
                        if head < min_head:
                            raise LogsUnavailable("behind")
                        return _Round(self.hyper, self.source, head)
                    except Exception as fallback_error:
                        reason = coarse_reason(fallback_error)
            raise LogsUnavailable(reason) from None
        return _Round(selected, self.source, head, public_history_blocks=self.public_history_blocks)

    def finish_poll(self, round_, now):
        if round_.source == "publicnode":
            if round_.failed:
                if round_.reason == "history_window":
                    self._switch("hyperrpc", "history_window", now)
                else:
                    self._failed_primary_round(now)
            else:
                self.failures, self.failed_since = 0, None
