"""R2 keeps useful error categories through the offline BSC logs path without private text."""
from __future__ import annotations

import copy
import json
import socket
import traceback
from urllib.error import HTTPError, URLError

import pytest

from test_logs_fallback import BUSY, DNS_ERROR, HTTP_ERROR, PRIVATE_URL, cases  # noqa: F401 - shared fixture
from test_wp8_ops import Clock, alerts


def _error(reason):
    if reason == "dns":
        return URLError(socket.gaierror(socket.EAI_NONAME, DNS_ERROR))
    if reason == "http_403":
        return HTTPError(PRIVATE_URL, 403, HTTP_ERROR, None, None)
    if reason == "timeout":
        return URLError(TimeoutError(f"TIMEOUT_PRIVATE_TEST {PRIVATE_URL}"))
    return URLError(ConnectionResetError(f"CONN_PRIVATE_TEST {PRIVATE_URL}"))


def _real_rpc(monkeypatch):
    from lpbot.chain import rpc as rpc_module
    from lpbot.chain import secrets
    from lpbot.feeds import logs_fallback

    def forbidden(*args, **kwargs):
        raise AssertionError("offline test must not read Keychain or use shared RPC transport")

    monkeypatch.setattr(secrets, "get", forbidden)
    monkeypatch.setattr(rpc_module, "_post", forbidden)
    rpc = rpc_module.Rpc("bsc", use_hyperrpc=False)
    rpc._hyper = secrets.SecretUrl(PRIVATE_URL)
    return logs_fallback, rpc


def _assert_safe(error, reason):
    assert error.reason == reason
    assert str(error) == reason
    visible = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    for private in (PRIVATE_URL, "TEST_ONLY_TOKEN_7621", "PRIVATE_TEST"):
        assert private not in visible


@pytest.mark.parametrize("reason", ["dns", "http_403", "timeout", "conn"])
def test_transport_reason_survives_head_getlogs_begin_and_round_short_circuit(monkeypatch, reason):
    module, rpc = _real_rpc(monkeypatch)
    posts = []
    failure = {"method": "eth_blockNumber"}

    def post(url, payload, *, timeout, retries):
        posts.append((url, copy.deepcopy(payload)))
        assert timeout == 10 and retries == 1
        if payload["method"] == failure["method"]:
            raise _error(reason)
        return {"result": "0x64" if payload["method"] == "eth_blockNumber" else []}

    monkeypatch.setattr(module, "_post", post)
    source = module.make_logs_source(rpc, True, lambda: None)
    with pytest.raises(module.LogsUnavailable) as caught:
        source.head()
    _assert_safe(caught.value, reason)
    failure["method"] = "eth_getLogs"
    with pytest.raises(module.LogsUnavailable) as caught:
        source.get_logs(1, 1, BUSY)
    _assert_safe(caught.value, reason)

    selector = module.LogsFallback(rpc, Clock(0), lambda *args, **kwargs: None, prefer_hyper=True)
    failure["method"] = "eth_blockNumber"
    with pytest.raises(module.LogsUnavailable) as caught:
        selector.begin_poll(0, [BUSY])
    _assert_safe(caught.value, reason)
    failure["method"] = "eth_getLogs"
    round_ = selector.begin_poll(0, [BUSY])
    with pytest.raises(module.LogsUnavailable) as caught:
        round_.get_logs(1, 1, BUSY)
    _assert_safe(caught.value, reason)
    before = len(posts)
    failure["method"] = None  # even a recovered provider must not restart the failed round
    with pytest.raises(module.LogsUnavailable) as caught:
        round_.get_logs(2, 2, BUSY)
    _assert_safe(caught.value, reason)
    assert len(posts) == before


def test_structured_rpc_range_invalid_and_behind_categories_do_not_parse_private_text(monkeypatch):
    module, rpc = _real_rpc(monkeypatch)
    from lpbot.chain.rpc import RpcError

    response = {"error": {"code": -32601, "message": f"RPC_PRIVATE_TEST {PRIVATE_URL}"}}
    monkeypatch.setattr(module, "_post", lambda *args, **kwargs: response)
    source = module.make_logs_source(rpc, True, lambda: None)
    for request in (source.head, lambda: source.get_logs(1, 1, BUSY)):
        with pytest.raises(module.LogsUnavailable) as caught:
            request()
        _assert_safe(caught.value, "rpc_-32601")

    error = RpcError(f"DNS 403 timeout connection refused RPC_PRIVATE_TEST {PRIVATE_URL}")
    assert module.coarse_reason(error) == "invalid"
    error.code = -32000
    assert module.coarse_reason(error) == "rpc_-32000"
    for code in (True, 2 ** 31, -(2 ** 31) - 1):
        error.code = code
        assert module.coarse_reason(error) == "invalid"
    for unsafe in (PRIVATE_URL, "http_999", "http_99", "rpc_2147483648"):
        _assert_safe(module.LogsUnavailable(unsafe), "invalid")

    response = {"error": {"code": -32000, "message": f"query returned too many results RANGE_PRIVATE_TEST {PRIVATE_URL}"}}
    with pytest.raises(module.LogsUnavailable) as caught:
        source.get_logs(1, 1, BUSY)
    _assert_safe(caught.value, "range_limit")
    response = {"result": [{"blockNumber": PRIVATE_URL}]}
    with pytest.raises(module.LogsUnavailable) as caught:
        source.get_logs(1, 1, BUSY)
    _assert_safe(caught.value, "invalid")
    response = {"result": "0x64"}
    selector = module.LogsFallback(rpc, Clock(0), lambda *args, **kwargs: None, prefer_hyper=True)
    with pytest.raises(module.LogsUnavailable) as caught:
        selector.begin_poll(0, [BUSY], min_head=101)
    _assert_safe(caught.value, "behind")
    round_ = selector.begin_poll(0, [BUSY], min_head=100)
    with pytest.raises(module.LogsUnavailable) as caught:
        round_.get_logs(99, 101, BUSY)
    _assert_safe(caught.value, "behind")


def test_runner_dns_then_http_bursts_are_safe_and_single_head_fault_waits_three_probes(cases):
    case = cases("classified", burst_n=1, burst_window_s=1)
    case.public.log_error = DNS_ERROR
    case.poll(0)
    assert case.feed()["errors"]["last"].endswith(": dns")
    case.public.log_error = HTTP_ERROR
    case.poll(6)
    assert case.feed()["errors"]["last"].endswith(": http_403")
    bursts = [row for row in alerts(case.r.dir) if row["kind"] == "rpc_error_burst"]
    assert len(bursts) == 2
    assert bursts[0]["last"].endswith(": dns") and bursts[1]["last"].endswith(": http_403")
    case.r.write_status()
    visible = json.dumps({"status": case.r.status(), "state": case.r.state, "alerts": alerts(case.r.dir)})
    visible += (case.r.dir / "status.json").read_text() + (case.r.dir / "status.md").read_text()
    for private in (PRIVATE_URL, "TEST_ONLY_TOKEN_7621", "DNS_RESOLUTION_PRIVATE_TEST", "403_FORBIDDEN_PRIVATE_TEST"):
        assert private not in visible

    # A single independent dataseed head fault chooses availability immediately;
    # recovery still requires the normal three five-minute public probes.
    transient = cases("transient")
    transient.dataseed_error = DNS_ERROR
    transient.poll(0)
    assert [(row["to"], row["reason"]) for row in transient.switches()] == [("hyperrpc", "head_failed")]
    transient.dataseed_error = None
    for offset in (1, 299, 300, 600, 899):
        transient.poll(offset)
        assert transient.feed()["logs_source"] == "hyperrpc"
        assert len(transient.switches()) == 1
    transient.poll(900)
    assert transient.feed()["logs_source"] == "publicnode"
    assert len(transient.switches()) == 2 and transient.switches()[-1]["reason"] == "public_recovered"


def test_single_post_preserves_native_http_error_without_retry_or_network(monkeypatch):
    import time
    import urllib.request

    from lpbot.feeds import logs_fallback

    calls = []
    native = HTTPError(PRIVATE_URL, 403, HTTP_ERROR, None, None)

    def urlopen(request, *, timeout):
        calls.append((request, timeout))
        raise native

    def forbidden_sleep(*args):
        raise AssertionError("single-attempt log transport must not sleep or retry")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(time, "sleep", forbidden_sleep)
    payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}
    with pytest.raises(HTTPError) as caught:
        logs_fallback._post(PRIVATE_URL, payload, timeout=10, retries=1)
    assert caught.value is native
    assert len(calls) == 1 and calls[0][1] == 10
    request = calls[0][0]
    assert request.full_url == PRIVATE_URL and json.loads(request.data) == payload
