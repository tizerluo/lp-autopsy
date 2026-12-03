import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from lpbot.dashboard.loaders import Paths, Store
from lpbot.dashboard.server import make_handler

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 10, 22, 22, 15, tzinfo=UTC)


@pytest.fixture
def paths(tmp_path):
    for path in (ROOT / "fixtures/dashboard").iterdir():
        shutil.copyfile(path, tmp_path / path.name)
    # Business decisions change independently of the dashboard code; every test gets a fixed, interleaved input.
    (tmp_path / "decisions.json").write_text(json.dumps({
        "updated": "2026-10-22T22:00:00Z",
        "items": [{"id": key, "kind": "test", "title": f"测试待决项 {key}", "note": "合成测试数据",
                   "owner_action": owner} for key, owner in
                  [("N1", False), ("UI1", True), ("N2", False), ("D1", True)]],
    }))
    return Paths(status=tmp_path / "status.json", alerts=tmp_path / "alerts.log",
                 live_status=tmp_path / "live_status.json", recon=tmp_path / "recon_daily.jsonl",
                 books_dir=tmp_path, decisions=tmp_path / "decisions.json",
                 tournament=tmp_path / "tournament.json", portfolio_daily=tmp_path / "portfolio_daily.jsonl")


@pytest.fixture
def store(paths):
    return Store(paths, now=lambda: NOW)


@pytest.fixture
def missing_paths(tmp_path):
    return replace(Paths(), **{field: tmp_path / field for field in Paths.__dataclass_fields__})


class MemoryConnection:
    """Byte transport for the actual stdlib HTTP parser, without binding sockets."""

    def __init__(self, data):
        self.input = BytesIO(data)
        self.output = BytesIO()

    def makefile(self, *args):
        return self.input

    def sendall(self, data):
        self.output.write(data)


@pytest.fixture
def http_request(store):
    def send(path, method="GET", body=None):
        body = body or b""
        raw = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        connection = MemoryConnection(raw)
        make_handler(store)(connection, ("127.0.0.1", 12345), SimpleNamespace())
        response = HTTPResponse(MemoryConnection(connection.output.getvalue()), method=method)
        response.begin()
        return response.status, dict(response.getheaders()), response.read()
    return send
