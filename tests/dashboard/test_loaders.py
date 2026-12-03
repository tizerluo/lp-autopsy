import json
from datetime import timedelta
from pathlib import Path

import pytest

from lpbot.dashboard.loaders import DataError, Store, latest_file, read_tail

ROOT_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures/dashboard"


def change(path, update):
    raw = json.loads(path.read_text())
    update(raw)
    path.write_text(json.dumps(raw))


def test_fixture_portfolio_has_both_yardsticks_and_live_is_allowlisted(store):
    overview = store.overview()["data"]
    paper = overview["paper"]["data"]
    values = paper["portfolio"]["k1000"]["data"]
    assert values["net"] == pytest.approx(-58.91940835970331)
    assert values["total"] == pytest.approx(-133.9505593550993)
    assert values["net_pct"] != values["total_pct"]
    assert paper["data_iso"] == "2026-10-22T22:12:54Z"
    live = overview["live"]["data"]
    assert live["in_sync"] is True
    assert live["stale"] is False
    assert live["eval"]["equity"] == pytest.approx(87.74187498562772)
    assert set(live["eval"]) == {"equity", "net", "net_pct", "pnl_usd", "deviation_usd", "broken",
                                 "fees_uncollected_usd", "gas_usd"}
    assert len(overview["reconciliation"]["data"]["items"]) == 4
    assert overview["reconciliation"]["data"]["items"][0]["date"] == "2026-10-21"
    serialized = json.dumps(overview)
    for private in ("loose", "basket", "budget_usd", "book", "token_id", "tx_hashes", "paper_open"):
        assert f'"{private}"' not in serialized


@pytest.mark.parametrize("seconds,stale", [(900, False), (901, True)])
def test_status_staleness_boundary(paths, seconds, stale):
    raw = json.loads(paths.status.read_text())
    from lpbot.dashboard.loaders import moment
    now = moment(raw["engine"]["iso"]) + timedelta(seconds=seconds)
    paper = Store(paths, lambda: now).paper()
    assert paper["available"]
    assert paper["data"]["stale"] is stale
    assert bool(paper["warnings"]) is stale


@pytest.mark.parametrize("seconds,stale", [(900, False), (1800, False), (1801, True)])
def test_live_staleness_boundary(paths, seconds, stale):
    from lpbot.dashboard.loaders import moment
    raw = json.loads(paths.live_status.read_text())
    now = moment(raw["ts"]) + timedelta(seconds=seconds)
    live = Store(paths, lambda: now).live()
    assert live["data"]["stale"] is stale
    assert bool(live["warnings"]) is stale


def test_old_engine_cannot_be_hidden_by_recent_generated_time(paths, store):
    change(paths.status, lambda raw: raw["engine"].update(iso="2026-10-22T21:00:00Z"))
    assert store.paper()["data"]["stale"] is True
    assert store.slots()["data"]["stale"] is True


def test_old_snapshot_cannot_be_hidden_by_recent_engine(paths, store):
    change(paths.status, lambda raw: raw.update(generated_iso="2026-10-22T21:00:00Z"))
    assert store.paper()["data"]["stale"] is True
    assert store.slots()["data"]["stale"] is True


def test_future_timestamp_warns(paths, store):
    change(paths.live_status, lambda raw: raw.update(ts=9999999999))
    live = store.live()
    assert live["data"]["stale"]
    assert "未来" in live["warnings"][0]


def test_slots_real_money_is_from_actual_position(store):
    slots = store.slots()["data"]["items"]
    assert [row["slot"] for row in slots] == ["main", "satellite", "stock"]
    assert [row["data"]["real_money"] for row in slots] == [True, False, False]
    assert "dust" not in slots[2]["data"]["scales"]


def test_unknown_live_and_missing_slot_are_isolated(paths, store):
    paths.live_status.unlink()
    change(paths.status, lambda raw: raw["slots"].pop("satellite"))
    result = store.slots()
    assert result["available"] and result["warnings"]
    assert result["data"]["items"][0]["data"]["real_money"] is None
    assert not result["data"]["items"][1]["available"]
    assert result["data"]["items"][2]["available"]


@pytest.mark.parametrize("broken,pool,synced", [("mismatch", None, False), (None, "other:pool", False), (False, None, True)])
def test_sync_uses_broken_and_pool(paths, store, broken, pool, synced):
    def update(raw):
        raw["eval"]["broken"] = broken
        if pool:
            raw["position"]["pool"] = pool
    change(paths.live_status, update)
    assert store.live()["data"]["in_sync"] is synced


def test_live_survives_missing_paper_with_unknown_sync(paths, store):
    paths.status.unlink()
    live = store.live()
    assert live["available"] and live["data"]["in_sync"] is None
    assert live["warnings"]
    assert not store.overview()["data"]["paper"]["available"]


def test_closed_position_keeps_the_followed_slot(paths, store):
    # UI-T8 R3 (owner, after the 10-24 halt): with no live position the main slot still follows real money, it is
    # just flat; before R3 no slot was marked. lpbot's follower mirrors main (live/recon.py:1, strategy.yaml:20).
    for empty in (None, {}):
        change(paths.live_status, lambda raw, empty=empty: raw.update(position=empty))
        assert store.live()["data"]["position_open"] is False
        flags = {row["slot"]: (row["data"]["real_money"], row["data"]["live_open"]) for row in store.slots()["data"]["items"]}
        assert flags == {"main": (True, False), "satellite": (False, False), "stock": (False, False)}


def test_latest_books_by_name_not_mtime_and_latest_names(paths, store):
    original = json.loads((paths.books_dir / "books_2026-10-22.json").read_text())
    recent = paths.books_dir / "books_2026-10-23.json"
    recent.write_text(json.dumps(original[:1]))
    (paths.books_dir / "books_2020-01-01.json").write_text("[]")
    (paths.books_dir / "names_2026-10-24.json").write_text(json.dumps({original[0]["pool"]: "最新名称"}))
    assert latest_file(paths.books_dir, "books_*.json") == recent
    data = store.pools()["data"]
    assert data["source"] == recent.name
    assert data["items"][0]["pair"] == "最新名称"
    assert data["default_arm"] == "primary" and data["default_scale"] == "k1000"
    assert data["items"][0]["net_pct"] != data["items"][0]["total_pct"]


def test_all_pool_arms_and_scales_available(store):
    data = store.pools()["data"]
    assert len(data["items"]) == 196
    assert set(data["arms"]) == {"primary", "k0.5", "k2", "strict"}
    assert set(data["scales"]) == {"k1000", "dust"}


def test_missing_names_falls_back_with_warning(paths, store):
    (paths.books_dir / "names_2026-10-22.json").unlink()
    data = store.pools()
    assert data["available"] and data["warnings"]
    assert data["data"]["items"][0]["pair"] == "?/?"


def test_fixture_alerts_window_and_human_readable_kill(store):
    result = store.alerts()
    items = result["data"]["items"]
    assert items
    assert items == sorted(items, key=lambda row: row["iso"], reverse=True)
    assert all("2026-10-20T22:15:00Z" <= row["iso"] <= "2026-10-22T22:15:00Z" for row in items)
    kill = next(row for row in items if row["kind"] == "kill_event")
    assert "SPCX/WETH" in kill["title"] and "24 小时跌幅" in kill["title"] and "已解除" in kill["title"]
    # UI-T9 R4: the public API carries no runner text; the raw detail is in neither a field nor the wording.
    assert "detail" not in kill and "summary" not in kill
    raw = json.loads(next(line for line in (ROOT_FIXTURES / "alerts.log").read_text().splitlines()
                          if '"CLEARED: drop_24h"' in line))["detail"]
    assert raw not in json.dumps(result, ensure_ascii=False)


def test_alert_window_excludes_old_and_future_with_inclusive_boundary(paths, store):
    rows = [{"iso": date, "kind": "test"} for date in
            ("2026-10-20T22:14:59Z", "2026-10-20T22:15:00Z", "2026-10-22T22:15:00Z", "2026-10-22T22:15:01Z")]
    paths.alerts.write_text("\n".join(json.dumps(row) for row in rows))
    assert [row["iso"] for row in store.alerts()["data"]["items"]] == ["2026-10-22T22:15:00Z", "2026-10-20T22:15:00Z"]


def test_tail_is_bounded_by_bytes_and_lines(paths):
    with paths.alerts.open("wb") as stream:
        stream.write(b"x" * 1_000_000 + b"\n")
        for i in range(20):
            stream.write(json.dumps({"n": i}).encode() + b"\n")
    rows, warnings = read_tail(paths.alerts, max_bytes=180, max_lines=3)
    assert rows == [{"n": 17}, {"n": 18}, {"n": 19}]
    assert len(warnings) == 2
    paths.alerts.write_bytes(b"x" * 10000)
    assert read_tail(paths.alerts, max_bytes=100)[0] == []


def test_tail_boundary_keeps_complete_first_line_and_utf8(paths):
    raw = b'old\n' + json.dumps({"text": "风控"}, ensure_ascii=False).encode() + b'\n'
    paths.alerts.write_bytes(raw)
    assert read_tail(paths.alerts, max_bytes=len(raw) - 4)[0] == [{"text": "风控"}]


def test_bad_partial_lines_are_skipped_and_reported(paths, store):
    with paths.alerts.open("ab") as stream:
        stream.write(b'\n{"unfinished":')
    result = store.alerts()
    assert result["available"] and result["data"]["items"]
    assert any("跳过 1 行" in warning for warning in result["warnings"])


def test_decisions_owner_actions_first_and_stable(store):
    decisions = store.decisions()["data"]["items"]
    flags = [row["owner_action"] for row in decisions]
    assert flags == sorted(flags, reverse=True)
    assert [row["id"] for row in decisions if row["owner_action"]][:2] == ["UI1", "D1"]
    assert [row["id"] for row in decisions] == ["UI1", "D1", "N1", "N2"]


def test_tournament_optional_present_and_malformed(paths, store):
    assert store.tournament()["data"] == {"ready": False, "message": "擂台结果尚未就绪", "results": None,
                                         "message_t": {"key": "msg.tournament_pending", "params": {}}}
    paths.tournament.write_text('{"winner": "策略甲"}')
    assert store.tournament()["data"]["results"] == {"winner": "策略甲"}
    paths.tournament.write_text("{")
    assert not store.tournament()["available"]


@pytest.mark.parametrize("method", ["paper", "live", "reconciliation", "slots", "pools", "alerts", "decisions"])
def test_missing_files_are_unavailable(missing_paths, method):
    result = getattr(Store(missing_paths), method)()
    assert result["available"] is False
    assert result["data"] is None
    assert "数据不可用" in result["error"]


@pytest.mark.parametrize("field,method,filename", [
    ("status", "paper", None), ("status", "slots", None), ("live_status", "live", None),
    ("recon", "reconciliation", None), ("alerts", "alerts", None), ("decisions", "decisions", None),
    ("books_dir", "pools", "books_2026-10-22.json"),
])
@pytest.mark.parametrize("content", [b"{", b"null", b"[]", b"\xff", b'{"n": NaN}'])
def test_malformed_files_never_raise(paths, store, field, method, filename, content):
    path = getattr(paths, field)
    if filename:
        path = path / filename
    path.write_bytes(content)
    result = getattr(store, method)()
    # An empty books array is valid; an empty alert array is not a JSONL object.
    assert isinstance(result["available"], bool)
    if not (method == "pools" and content == b"[]"):
        assert result["available"] is False
        assert "数据不可用" in result["error"]


def test_partial_portfolio_isolated_and_invalid_numeric_not_silent(paths, store):
    change(paths.status, lambda raw: raw["portfolio"]["dust"].update(net="oops"))
    paper = store.paper()
    assert paper["available"]
    assert paper["data"]["portfolio"]["k1000"]["available"]
    assert not paper["data"]["portfolio"]["dust"]["available"]


def test_invalid_nested_shapes_do_not_crash(paths, store):
    change(paths.live_status, lambda raw: raw.update(position=[]))
    assert not store.live()["available"]
    change(paths.status, lambda raw: raw.update(slots=[]))
    assert not store.slots()["available"]


@pytest.mark.parametrize("content", ['{"value": 1e400}', '{"value": NaN}', '{"value": ' + '9' * 5000 + '}'])
def test_invalid_or_unserializable_tournament_numbers(paths, store, content):
    paths.tournament.write_text(content)
    result = store.tournament()
    assert not result["available"] and "数据不可用" in result["error"]


def test_missing_position_is_not_assumed_closed(paths, store):
    change(paths.live_status, lambda raw: raw.pop("position"))
    assert not store.live()["available"]


def test_all_bad_jsonl_rows_have_reason(paths):
    paths.alerts.write_text('{"bad":')
    with pytest.raises(DataError, match="格式错误"):
        read_tail(paths.alerts)
