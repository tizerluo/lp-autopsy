import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from lpbot.dashboard.loaders import Paths
from lpbot.dashboard.server import API_ROUTES, ASSETS, CSP, create_server, parser


def security_headers(headers):
    assert headers["Content-Security-Policy"] == CSP
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("route", API_ROUTES)
def test_each_api_json_envelope_and_shape(http_request, route):
    status, headers, body = http_request(route)
    assert status == 200
    security_headers(headers)
    assert headers["Content-Type"].startswith("application/json")
    assert int(headers["Content-Length"]) == len(body)
    data = json.loads(body)
    # UI-T8: each message also comes as a tree (error_t / warnings_t) for the browser to render in either language.
    assert set(data) == {"available", "data", "error", "warnings", "error_t", "warnings_t"}
    assert data["available"] is True and data["error"] is None and data["error_t"] is None
    assert isinstance(data["warnings"], list) and len(data["warnings_t"]) == len(data["warnings"])
    expected = {"/api/overview": {"paper", "live", "reconciliation", "paper_daily"},
                "/api/slots": {"items", "data_iso", "age_seconds", "stale"},
                "/api/pools": {"items", "arms", "scales", "default_arm", "default_scale", "source"},
                "/api/alerts": {"items", "window_hours"}, "/api/decisions": {"items", "updated"},
                "/api/tournament": {"ready", "message", "message_t", "results"},
                "/api/controls": {"halted", "release_halt", "held_slots", "held_pools", "restricted_pools",
                                  "timed_stops", "drawdown_alert", "live_slot_risk", "owner_items"},
                "/api/health": {"overall", "engine", "chains", "live"},
                "/api/observe": {"since", "freshness", "episodes", "summary", "active", "retired", "stopped", "max_days",
                                 "read_errors", "failed_scans"},
                "/api/oos": {"schema", "title", "as_of", "source", "window", "summary", "decision", "adopted_since", "rows",
                             "hodl_note", "daily", "gains", "limitations"}}
    assert set(data["data"]) == expected[route]


@pytest.mark.parametrize("route", ASSETS)
def test_static_assets_and_security(http_request, route):
    status, headers, body = http_request(route)
    assert status == 200 and body
    assert headers["Content-Type"] == ASSETS[route][1]
    security_headers(headers)


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "CONNECT", "CUSTOM"])
@pytest.mark.parametrize("route", ["/", "/api/overview", "/not-found"])
def test_all_other_methods_405(http_request, method, route):
    status, headers, body = http_request(route, method, body=b"ignored body")
    assert status == 405
    assert headers["Allow"] == "GET, HEAD"
    security_headers(headers)
    assert json.loads(body)["error"] == "仅支持 GET 和 HEAD"


@pytest.mark.parametrize("route", [
    "/unknown", "/api/unknown", "/static/", "/fixtures/status.json", "/data/decisions.json", "/TASK.md",
    "/server.py", "/static/../server.py", "/static/%2e%2e/server.py", "/static/%2E%2E%2Fserver.py",
    "/static/..%2fserver.py", "/static/%252e%252e/server.py", "/static/..\\server.py", "/static/%2fetc/passwd",
    "/static/app.js/../server.py", "/static/%61pp.js", "/%2e%2e/server.py", "/static/app.js%00", "/api/overview/",
])
def test_unknown_paths_and_traversal_never_served(http_request, route):
    status, headers, body = http_request(route)
    assert status == 404
    security_headers(headers)
    assert json.loads(body)["error"] == "页面不存在"


@pytest.mark.parametrize("route", [*API_ROUTES, *ASSETS, "/not-found", "/static/../server.py"])
def test_head_returns_get_headers_without_body(http_request, route):
    get_status, get_headers, get_body = http_request(route)
    status, headers, body = http_request(route, "HEAD")
    assert status == get_status
    assert not body
    assert headers["Content-Length"] == str(len(get_body))
    assert headers["Content-Type"] == get_headers["Content-Type"]
    security_headers(headers)


def test_query_parameters_do_not_become_file_paths(http_request):
    status, _, body = http_request("/api/pools?path=/etc/passwd&arm=../../server.py")
    assert status == 200 and json.loads(body)["available"]
    assert http_request("/static/../server.py?path=app.js")[0] == 404


@pytest.mark.parametrize("field,route", [("status", "/api/slots"), ("live_status", "/api/overview"),
                                        ("alerts", "/api/alerts"), ("decisions", "/api/decisions")])
def test_api_handles_missing_file_and_keeps_serving(paths, http_request, field, route):
    getattr(paths, field).unlink()
    status, headers, body = http_request(route)
    assert status == 200
    security_headers(headers)
    data = json.loads(body)
    target = data["data"]["live"] if route == "/api/overview" else data
    assert target["available"] is False
    assert "数据不可用" in target["error"]
    assert http_request("/api/tournament")[0] == 200


def test_malformed_api_file_is_reported_and_next_request_recovers(paths, http_request):
    original = paths.status.read_bytes()
    paths.status.write_text("{incomplete")
    assert not json.loads(http_request("/api/overview")[2])["data"]["paper"]["available"]
    paths.status.write_bytes(original)
    assert json.loads(http_request("/api/overview")[2])["data"]["paper"]["available"]


def test_overview_http_excludes_raw_wallet_and_book(http_request):
    data = http_request("/api/overview")[2].decode()
    for key in ("book", "loose", "basket", "quote", "budget_usd", "tx_hashes", "token_id"):
        assert f'"{key}"' not in data


def test_server_is_bound_only_to_ipv4_loopback(paths, monkeypatch):
    def unbound_server(address, handler):
        return ThreadingHTTPServer(address, handler, bind_and_activate=False)
    monkeypatch.setattr("lpbot.dashboard.server.ThreadingHTTPServer", unbound_server)
    with create_server(paths, port=0) as server:
        assert server.server_address[0] == "127.0.0.1"


def test_real_loopback_socket_smoke(paths):
    try:
        server = create_server(paths, port=0)
    except PermissionError:
        pytest.skip("Sandbox denies loopback bind; real HTTP parser is covered by in-memory transport tests")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    connection = HTTPConnection(*server.server_address, timeout=3)
    try:
        connection.request("GET", "/api/overview")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["available"] is True
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_concurrent_cold_load_burst_never_resets(paths):
    from concurrent.futures import ThreadPoolExecutor

    try:
        server = create_server(paths, port=0)
    except PermissionError:
        pytest.skip("Sandbox denies loopback bind; real HTTP parser is covered by in-memory transport tests")
    assert server.request_queue_size >= 64
    routes = [*ASSETS, *API_ROUTES]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    host, port = server.server_address
    burst = min(48, len(routes))
    barrier = threading.Barrier(burst)

    def fetch(item):
        idx, route = item
        if idx < burst:
            barrier.wait(timeout=5)
        conn = HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", route)
            resp = conn.getresponse()
            body = resp.read()
            return route, resp.status, len(body)
        finally:
            conn.close()

    try:
        with ThreadPoolExecutor(max_workers=48) as pool:
            results = list(pool.map(fetch, enumerate(routes)))
        for route, status, size in results:
            assert status == 200 and size > 0, (route, status, size)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_cli_defaults_flags_and_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("DASHBOARD_STATUS", str(tmp_path / "status.json"))
    monkeypatch.setenv("DASHBOARD_PORT", "8800")
    args = parser().parse_args([])
    assert args.status == tmp_path / "status.json" and args.port == 8800
    args = parser().parse_args(["--port", "8791", "--status", "custom.json"])
    assert str(args.status) == "custom.json" and args.port == 8791
    assert all(hasattr(args, key) for key in Paths.__dataclass_fields__)
    assert "--live-status" in parser().format_help()
    assert "--books-dir" in parser().format_help()
