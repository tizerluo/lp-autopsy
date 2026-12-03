"""BSC log-source failover through the real paper runner, with independent offline RPCs.

The factory is patched with raising=False so these tests also collect on the pre-fix
runner: its dataseed head / publicnode logs path then fails the behavioral assertions.
"""
from __future__ import annotations

import copy
import json
import socket
from urllib.error import HTTPError, URLError

import pytest

from lpbot.chain.rpc import RpcError
from lpbot.ops import runner as runner_module
from test_wp8_ops import BASE, STEP_TIMES, Clock, FakeRpc, alerts, drive, make_runner


BUSY = "0x47bc06722295ac316a569eef87ac32faa455f441"
PRIVATE_URL = "https://bsc.rpc.hypersync.xyz/TEST_ONLY_TOKEN_7621"
DNS_ERROR = f"DNS_RESOLUTION_PRIVATE_TEST {PRIVATE_URL}"
HTTP_ERROR = f"403_FORBIDDEN_PRIVATE_TEST {PRIVATE_URL}"


class LogsSource:
    """One provider's own head and logs; out-of-head queries deliberately lie with []."""

    def __init__(self, raw, clock):
        self.chain, self.clock = raw.chain, clock
        self.cps, self.pools = raw.cps, raw.pools
        self.logs = copy.deepcopy(raw.logs)
        self.fixed_head = None
        self.head_error = None
        self.log_error = None
        self.counted = None
        self.attempts = []
        self.head_calls = []
        self.queries = []

    def available_head(self):
        if self.fixed_head is not None:
            return self.fixed_head
        cps = self.cps[self.pools[0]]
        ready = [c.block for c in cps if c.ts <= self.clock()]
        return ready[-1] if ready else cps[0].block

    def _attempt(self, method, error):
        self.attempts.append((self.clock(), method))
        if self.counted is not None:
            self.counted()
        message = error(self.clock()) if callable(error) else error
        if message == DNS_ERROR:
            raise URLError(socket.gaierror(socket.EAI_NONAME, message))
        if message == HTTP_ERROR:
            raise HTTPError(PRIVATE_URL, 403, message, None, None)
        if message:
            raise RpcError(message)

    def head(self):
        self.head_calls.append((self.clock(), self.available_head()))
        self._attempt("head", self.head_error)
        return self.available_head()

    def get_logs(self, frm, to, address, **_):
        self.queries.append((self.clock(), frm, to, address.lower(), self.available_head()))
        self._attempt("get_logs", self.log_error)
        if to > self.available_head():
            return []
        return [copy.deepcopy(lg) for lg in self.logs[address.lower()]
                if frm <= int(lg["blockNumber"], 16) <= to]


class Case:
    origin = BASE + 1301

    def __init__(self, run, directory, **kwargs):
        self.clock = Clock(BASE + 1290)
        self.rpcs = {chain: FakeRpc(run, chain, self.clock) for chain in ("bsc", "robinhood")}
        self.public = LogsSource(self.rpcs["bsc"], self.clock)
        self.hyper = LogsSource(self.rpcs["bsc"], self.clock)
        self.dataseed_error = None
        self.dataseed_heads = []
        raw_head = self.rpcs["bsc"].head

        def dataseed_head():
            self.dataseed_heads.append(self.clock())
            if self.dataseed_error:
                raise RpcError(self.dataseed_error)
            return raw_head()

        self.rpcs["bsc"].head = dataseed_head
        # Reproduce the old transport path as well: baseline logs still hit the
        # failing public provider even though it ignores make_logs_source.
        active = self.hyper if kwargs.get("use_hyperrpc") else self.public
        self.rpcs["bsc"].get_logs = active.get_logs
        self.r = make_runner(run, directory, self.clock, rpcs=self.rpcs, **kwargs)

    @property
    def pools(self):
        return [key.split(":", 1)[1] for key in self.r._live_keys() if key.startswith("bsc:")]

    def poll(self, offset):
        self.clock.t = self.origin + offset
        self.r._poll_chain("bsc", self.clock())

    def step(self, offset):
        self.clock.t = self.origin + offset
        return self.r.step()

    def cursors(self):
        return {pool: self.r.store.cursor("bsc", pool) for pool in self.pools}

    def rows(self):
        with self.r.store.lock:
            return [tuple(row) for row in self.r.store.db.execute(
                "SELECT chain,pool,block,log_index,block_hash,data_json FROM logs "
                "ORDER BY chain,pool,block,log_index")]

    def feed(self):
        return self.r.status()["feeds"]["bsc"]

    def switches(self):
        return [row for row in alerts(self.r.dir) if row["kind"] == "logs_source_switch"]

    def activate_hyper(self):
        self.public.log_error = DNS_ERROR
        for offset in (0, 6, 18, 42):
            self.poll(offset)
        assert self.feed()["logs_source"] == "hyperrpc"
        assert self.hyper.queries


@pytest.fixture
def cases(smoke_run, tmp_path, monkeypatch):
    created = []
    by_rpc = {}

    def factory(rpc, hyper, counted_callback):
        case = by_rpc.get(id(rpc))
        if case is None or rpc.chain != "bsc":
            return rpc
        source = case.hyper if hyper else case.public
        source.counted = counted_callback if hyper else None
        return source

    monkeypatch.setattr(runner_module, "make_logs_source", factory, raising=False)

    def create(name="case", **kwargs):
        case = Case(smoke_run, tmp_path / name, **kwargs)
        created.append(case)
        by_rpc[id(case.rpcs["bsc"])] = case
        case.r.init()
        return case

    yield create
    for case in created:
        case.r.close()


def test_e30_dns_then_403_for_24h_keeps_logs_and_engine_moving(cases):
    case = cases("outage", burst_n=1)
    healthy = cases("healthy")
    initial_cursor = min(case.cursors().values())
    case.public.log_error = lambda t: DNS_ERROR if t < case.origin + 120 else HTTP_ERROR
    offsets = (0, 6, 18, 42, 60, 300, 900, 1800, 86400)
    for offset in offsets:
        result = case.step(offset)
        healthy.step(offset)
        if offset == 60:
            assert case.feed()["logs_source"] == "hyperrpc"
            assert min(case.cursors().values()) > initial_cursor
            assert result["engine_now"] is not None

    switches = case.switches()
    assert len(switches) == 1
    assert switches[0]["ts"] - case.origin <= 60
    assert (switches[0]["from"], switches[0]["to"], switches[0]["reason"]) == (
        "publicnode", "hyperrpc", "primary_errors")
    assert case.rows() and case.rows() == healthy.rows()
    assert case.cursors() == healthy.cursors()
    assert case.r._safe_target() == healthy.r._safe_target()
    assert case.r.engine.now > case.r.state["start_ts"]
    assert case.feed()["hyper_calls"] == len(case.hyper.attempts) > 0
    # One head is pinned for every fetch of this source in a polling round.
    heads = dict(case.hyper.head_calls)
    assert all(to == heads[t] <= available for t, _, to, _, available in case.hyper.queries)
    visible = json.dumps({"feed": case.feed(), "alerts": alerts(case.r.dir)})
    for private in (PRIVATE_URL, "TEST_ONLY_TOKEN_7621", "DNS_RESOLUTION_PRIVATE_TEST", "403_FORBIDDEN_PRIVATE_TEST"):
        assert private not in visible
    allowed = {"ts", "iso", "kind", "chain", "from", "to", "reason"}
    assert all(set(row) <= allowed and row["chain"] == "bsc" for row in switches)


def test_eleven_pools_fail_once_per_round_and_stop_after_source_failure(cases):
    case = cases()
    seed = min(case.cursors().values())
    for index in range(11 - len(case.pools)):
        pool = f"0x{index + 1:040x}"
        case.r.pool_keys.append(f"bsc:{pool}")
        case.public.logs[pool] = case.hyper.logs[pool] = []
        case.r.store.set_cursor("bsc", pool, seed)
    assert len(case.pools) == 11
    case.r._next_state["bsc"] = float("inf")
    case.public.log_error = DNS_ERROR
    for number, offset in enumerate((0, 6, 18), 1):
        before = len(case.public.queries)
        case.poll(offset)
        assert len(case.public.queries) - before == 1
        if number < 3:
            assert not case.switches() and not case.hyper.attempts
    assert len(case.switches()) == 1
    assert case.switches()[0]["reason"] == "primary_errors"
    case.poll(42)
    assert case.feed()["logs_source"] == "hyperrpc"
    assert set(case.cursors().values()) == {case.hyper.available_head()}


def test_public_failure_timeout_switches_before_three_failed_rounds(cases):
    case = cases()
    initial = case.cursors()
    case.public.log_error = DNS_ERROR
    case.poll(0)
    case.poll(121)
    assert len(case.public.queries) == 1  # known outage exceeded its deadline before this round
    assert [row["reason"] for row in case.switches()] == ["primary_timeout"]
    assert case.feed()["logs_source"] == "hyperrpc"
    assert case.hyper.queries and all(q[0] == case.origin + 121 for q in case.hyper.queries)
    assert set(case.cursors().values()) == {case.hyper.available_head()}
    assert all(cursor > initial[pool] for pool, cursor in case.cursors().items())


def test_recovery_needs_caught_up_head_and_three_consecutive_probes(cases):
    case = cases()
    case.activate_hyper()
    switched_at = case.switches()[0]["ts"] - case.origin
    # A nominally healthy but lagging public endpoint cannot earn recovery credit.
    case.poll(switched_at + 100)
    head = max(case.cursors().values())
    case.public.log_error = None
    case.public.fixed_head = head - 1
    for offset in (300, 600, 900):
        case.poll(switched_at + offset)
    assert case.feed()["logs_source"] == "hyperrpc" and len(case.switches()) == 1
    # Pin both heads here so successful probes really cover every existing cursor.
    head = max(case.cursors().values())
    case.public.fixed_head = case.hyper.fixed_head = head
    case.poll(switched_at + 1200)  # success 1
    case.public.log_error = HTTP_ERROR
    case.poll(switched_at + 1500)  # failure resets K
    case.public.log_error = None
    for offset in (1800, 2100):
        case.poll(switched_at + offset)
        assert case.feed()["logs_source"] == "hyperrpc"
        before = len(case.public.attempts)
        for delta in (1, 2, 3):
            case.poll(switched_at + offset + delta)
        assert len(case.public.attempts) == before  # no retry storm between probes
    case.poll(switched_at + 2400)
    assert case.feed()["logs_source"] == "publicnode"
    assert [(row["from"], row["to"], row["reason"]) for row in case.switches()] == [
        ("publicnode", "hyperrpc", "primary_errors"),
        ("hyperrpc", "publicnode", "public_recovered"),
    ]
    # Every recovery log request is a one-block probe on the first live pool.
    probe_queries = [q for q in case.public.queries
                     if case.origin + 42 < q[0] < case.origin + switched_at + 2400]
    assert probe_queries
    assert all(frm == to and pool == case.pools[0] for _, frm, to, pool, _ in probe_queries)


def test_hyper_failure_keeps_cursor_rows_and_existing_backoff(cases):
    case = cases()
    case.activate_hyper()
    bsc_rows = lambda: [row for row in case.rows() if row[0] == "bsc"]
    before_cursor, before_rows = case.cursors(), bsc_rows()
    case.hyper.fixed_head = max(before_cursor.values()) + 100
    case.hyper.log_error = HTTP_ERROR
    case.poll(60)
    assert case.cursors() == before_cursor and bsc_rows() == before_rows
    assert case.r._backoff_k["bsc"] > 0
    due = case.r._next_poll["bsc"]
    before_attempts = len(case.hyper.attempts)
    case.clock.t = due - 0.01
    assert "bsc" not in case.r._poll(case.clock())
    assert len(case.hyper.attempts) == before_attempts
    case.clock.t = due
    assert "bsc" in case.r._poll(case.clock())
    assert case.cursors() == before_cursor and bsc_rows() == before_rows
    assert case.r._next_poll["bsc"] > due
    assert case.feed()["hyper_calls"] == len(case.hyper.attempts)


@pytest.mark.parametrize("explicit_hyper", [False, True])
def test_provider_head_caps_empty_future_queries_and_never_rewinds_other_cursors(cases, explicit_hyper):
    case = cases(use_hyperrpc=explicit_hyper)
    source = case.hyper if explicit_hyper else case.public
    initial = max(case.cursors().values())
    source.fixed_head = initial + 20
    case.rpcs["bsc"].head = lambda: initial + 100
    # Real log structure, with a synthetic recent block inside the source's head.
    log = copy.deepcopy(source.logs[BUSY][0])
    log["blockNumber"], log["logIndex"] = hex(initial + 10), "0x0"
    source.logs[BUSY].append(log)
    case.poll(0)
    assert case.feed()["logs_source"] == ("hyperrpc" if explicit_hyper else "publicnode")
    assert set(case.cursors().values()) == {initial + 20}
    assert any(b == initial + 10 for b, _, _ in case.r.store.log_keys("bsc", BUSY, 0))
    assert source.queries and all(to <= available for _, _, to, _, available in source.queries)
    # A different pool may already have a higher cursor. Reject the whole round
    # before fetching or deleting logs, rather than rewinding the other pools.
    other = next(pool for pool in case.pools if pool != BUSY)
    case.r.store.set_cursor("bsc", other, initial + 21)
    cursors, rows, queries = case.cursors(), case.rows(), len(source.queries)
    case.poll(6)
    assert case.cursors() == cursors and case.rows() == rows
    assert len(source.queries) == queries
    assert case.r._backoff_k["bsc"] > 0
    if explicit_hyper:
        assert not case.public.attempts and not case.switches()
        assert case.feed()["hyper_calls"] == len(case.hyper.attempts)


def test_dataseed_head_failure_immediately_uses_hyper_head_but_states_keep_original_rpc(cases):
    case = cases()
    initial = min(case.cursors().values())
    case.dataseed_error = DNS_ERROR
    state_calls = case.rpcs["bsc"].calls
    case.poll(300)
    assert case.feed()["logs_source"] == "hyperrpc"
    assert [row["reason"] for row in case.switches()] == ["head_failed"]
    assert set(case.cursors().values()) == {case.hyper.available_head()}
    assert min(case.cursors().values()) > initial
    assert case.rpcs["bsc"].calls > state_calls  # eth_call stayed on the dataseed fake
    assert case.hyper.queries and case.hyper.head_calls
    # Public recovery is blocked while the independent chain-head path is down.
    for offset in (600, 900, 1200):
        case.poll(offset)
    assert case.feed()["logs_source"] == "hyperrpc" and len(case.switches()) == 1
    visible = json.dumps({"feed": case.feed(), "alerts": alerts(case.r.dir)})
    assert PRIVATE_URL not in visible and "DNS_RESOLUTION_PRIVATE_TEST" not in visible


def test_switching_sources_preserves_reorg_rescan_and_removes_disappeared_logs(cases):
    case = cases()
    case.r._ev_pollers["bsc"].reorg_depth = 1000
    case.poll(300)
    assert case.feed()["logs_source"] == "publicnode"
    old = case.r.store.log_keys("bsc", BUSY, 0)
    assert old
    tail = sorted(case.hyper.logs[BUSY], key=lambda lg: (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)))[-3:]
    for log in tail:
        log["blockHash"] = "0x" + format(int(log["blockHash"], 16) ^ 0xABCDEF, "064x")
    case.hyper.logs[BUSY].remove(tail[0])
    case.public.log_error = DNS_ERROR
    for offset in (306, 318, 342, 366):
        case.poll(offset)
    assert case.feed()["logs_source"] == "hyperrpc"
    fresh = case.r.store.log_keys("bsc", BUSY, 0)
    truth = sorted((int(lg["blockNumber"], 16), int(lg["logIndex"], 16), lg["blockHash"].lower())
                   for lg in case.hyper.logs[BUSY] if int(lg["blockNumber"], 16) <= case.hyper.available_head())
    assert fresh == truth and fresh != old
    assert case.r._ev_pollers["bsc"].reorgs
    case.poll(390)
    assert case.r.store.log_keys("bsc", BUSY, 0) == fresh


def test_healthy_fixture_artifacts_and_offline_rebuild_are_unchanged(cases, smoke_run, tmp_path):
    case = cases("wrapped")
    drive(case.r, case.clock, STEP_TIMES)
    assert case.feed()["logs_source"] == "publicnode" and case.feed()["hyper_calls"] == 0
    assert case.feed()["logs_source_since"] is not None
    fingerprint = copy.deepcopy(case.r.engine.fingerprint())
    attempts = len(case.public.attempts) + len(case.hyper.attempts)
    assert case.r.build_engine().fingerprint() == fingerprint
    assert len(case.public.attempts) + len(case.hyper.attempts) == attempts
    # Existing plain FakeRpc path remains the reference for deterministic output.
    clock = Clock(BASE + 1290)
    plain = make_runner(smoke_run, tmp_path / "plain", clock)
    try:
        plain.init()
        drive(plain, clock, STEP_TIMES)
        assert plain.engine.fingerprint() == fingerprint
        for name in ("journal.jsonl", "live_target.json"):
            assert (case.r.dir / name).read_bytes() == (plain.dir / name).read_bytes()
        assert plain.status()["feeds"]["robinhood"] == case.r.status()["feeds"]["robinhood"]
    finally:
        plain.close()


def test_real_logs_transport_wires_provider_endpoints_bounded_posts_and_attempt_counter(monkeypatch):
    # Function-local import keeps the pre-fix branch collectable; it has no new
    # transport module and must fail this test at execution rather than collection.
    import traceback

    from lpbot.chain import rpc as rpc_module
    from lpbot.chain import secrets as secret_module
    from lpbot.feeds import logs_fallback

    def forbidden(*args, **kwargs):
        raise AssertionError("offline test must not read Keychain or use the shared RPC transport")

    monkeypatch.setattr(secret_module, "get", forbidden)
    monkeypatch.setattr(rpc_module, "_post", forbidden)
    rpc = rpc_module.Rpc("bsc", use_hyperrpc=False)
    rpc._hyper = secret_module.SecretUrl(PRIVATE_URL)
    posts, counted = [], []
    transport_down = False

    def mock_post(url, payload, *, timeout, retries):
        posts.append((url, copy.deepcopy(payload), timeout, retries))
        if transport_down:
            raise RpcError(f"WIRE_PRIVATE_POST_ERROR {url}")
        if payload["method"] == "eth_blockNumber":
            return {"result": "0x20"}
        assert payload["method"] == "eth_getLogs"
        query = payload["params"][0]
        assert query["address"] == BUSY
        lo, hi = int(query["fromBlock"], 16), int(query["toBlock"], 16)
        if hi - lo + 1 > 2:
            return {"error": {"message": f"query returned too many results WIRE_PRIVATE_RANGE {url}"}}
        return {"result": [{"blockNumber": hex(block), "address": BUSY, "logIndex": "0x0"}
                           for block in range(lo, hi + 1)]}

    monkeypatch.setattr(logs_fallback, "_post", mock_post)
    public = logs_fallback.make_logs_source(rpc, False, lambda: counted.append(1))
    hyper = logs_fallback.make_logs_source(rpc, True, lambda: counted.append(1))
    assert public.head() == 32
    assert public.get_logs(10, 10, BUSY)[0]["blockNumber"] == "0xa"
    assert rpc.cfg.logs_rpc != rpc.cfg.public_rpc
    assert [url for url, _, _, _ in posts] == [rpc.cfg.logs_rpc, rpc.cfg.logs_rpc]
    assert not counted

    assert hyper.head() == 32
    assert len(counted) == 1
    before_pages = len(posts)
    rows = hyper.get_logs(1, 8, BUSY)
    assert [int(row["blockNumber"], 16) for row in rows] == list(range(1, 9))
    ranges = [(int(payload["params"][0]["fromBlock"], 16), int(payload["params"][0]["toBlock"], 16))
              for _, payload, _, _ in posts[before_pages:]]
    assert ranges == [(1, 8), (1, 4), (1, 2), (3, 4), (5, 6), (7, 8)]
    assert len(counted) == 1 + len(ranges) == 7

    transport_down = True
    for request in (hyper.head, lambda: hyper.get_logs(1, 1, BUSY)):
        before = len(counted)
        with pytest.raises(logs_fallback.LogsUnavailable) as caught:
            request()
        assert len(counted) == before + 1
        visible = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
        assert PRIVATE_URL not in visible and "WIRE_PRIVATE_POST_ERROR" not in visible
        assert caught.value.__cause__ is None and caught.value.__suppress_context__

    hyper_posts = [post for post in posts if post[0] == PRIVATE_URL]
    assert len(counted) == len(hyper_posts) == 9
    assert {payload["method"] for _, payload, _, _ in hyper_posts} == {"eth_blockNumber", "eth_getLogs"}
    assert all(timeout == 10 and retries == 1 for _, _, timeout, retries in posts)
    assert all(url in (rpc.cfg.logs_rpc, PRIVATE_URL) for url, _, _, _ in posts)


def test_deep_catchup_switches_to_hyper_before_querying_publicnode_and_recovers_once_caught_up(cases):
    case = cases("catchup")
    initial = max(case.cursors().values())
    deep_head = initial + 20_000
    case.public.fixed_head = deep_head
    case.hyper.fixed_head = deep_head
    case.rpcs["bsc"].head = lambda: deep_head
    # Synthetic missing event inside the silent-pruning zone of publicnode (15k blocks behind head).
    log = copy.deepcopy(case.hyper.logs[BUSY][0])
    log["blockNumber"], log["logIndex"] = hex(initial + 5000), "0x0"
    case.hyper.logs[BUSY].append(log)
    # Publicnode would silently return [] if queried (and must never even be queried for logs).
    case.public.logs[BUSY] = []

    case.poll(0)
    assert case.feed()["logs_source"] == "hyperrpc"
    assert [(row["from"], row["to"], row["reason"]) for row in case.switches()] == [
        ("publicnode", "hyperrpc", "history_window"),
    ]
    assert not case.public.queries
    assert set(case.cursors().values()) == {deep_head}
    assert any(b == initial + 5000 for b, _, _ in case.r.store.log_keys("bsc", BUSY, 0))

    # If a pool is still outside the public retention window, recovery probes cannot switch back prematurely.
    case.r.store.set_cursor("bsc", BUSY, initial)
    case.hyper.log_error = HTTP_ERROR
    for offset in (300, 600, 900):
        case.poll(offset)
    assert case.feed()["logs_source"] == "hyperrpc"
    assert not case.public.queries

    # Once caught up again, three normal probes recover back to publicnode.
    case.hyper.log_error = None
    case.poll(960)
    assert set(case.cursors().values()) == {deep_head}
    for offset in (1200, 1500, 1800):
        case.poll(offset)
    assert case.feed()["logs_source"] == "publicnode"
    assert [(row["from"], row["to"], row["reason"]) for row in case.switches()] == [
        ("publicnode", "hyperrpc", "history_window"),
        ("hyperrpc", "publicnode", "public_recovered"),
    ]


def test_round_guard_blocks_stale_publicnode_query_even_without_preflight(cases):
    from lpbot.feeds import logs_fallback

    case = cases("round_guard")
    selector = logs_fallback.LogsFallback(
        case.rpcs["bsc"], case.clock, case.r._alert,
        source_factory=lambda rpc, hyper, counted: case.hyper if hyper else case.public,
        public_history_blocks=100,
    )
    case.public.fixed_head = 5000
    round_ = selector.begin_poll(0, [BUSY], min_head=0)
    assert round_.source == "publicnode"
    with pytest.raises(logs_fallback.LogsUnavailable) as caught:
        round_.get_logs(4900, 5000, BUSY)  # 101 blocks > 100
    assert caught.value.reason == "history_window"
    assert not case.public.queries
    selector.finish_poll(round_, 0)
    assert selector.source == "hyperrpc"
    assert [(row["from"], row["to"], row["reason"]) for row in case.switches()] == [
        ("publicnode", "hyperrpc", "history_window"),
    ]
