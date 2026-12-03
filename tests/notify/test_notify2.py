"""Offline main() tests: synthetic files, durable state across runs, fake mail only.

NOTIFY_MODULE_PATH allows the same cases to run against the archived c7424ca baseline.
"""
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
T0 = 1793106000
SECRET = "https://private-rpc.invalid/secret-key 0x" + "ab" * 32


@pytest.fixture
def h(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "notify_under_test", os.environ.get("NOTIFY_MODULE_PATH", str(ROOT / "src/lpbot/notify/notifier.py")))
    n = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(n)
    for key, name in [("STATUS", "status.json"), ("LIVE_STATUS", "live_status.json"),
                      ("STATE", "state.json"), ("EVENTS", "events.jsonl")]:
        monkeypatch.setattr(n, key, tmp_path / name)
    paths = {"paper": tmp_path / "alerts.log", "live": tmp_path / "live_alerts.log"}
    for path in paths.values():
        path.write_text("")
    monkeypatch.setattr(n, "SOURCES", paths)
    monkeypatch.setattr(n, "PROCS", {})
    monkeypatch.setattr(n.subprocess, "run", lambda *a, **k: pytest.fail("unexpected subprocess/Keychain"))
    monkeypatch.setattr(n, "mac_notify", lambda *a: None)

    class Harness:
        def __init__(self):
            self.n, self.t, self.mail = n, T0, []

        def send(self, subject, body):
            self.mail.append({"at": self.t, "subject": subject, "body": body})
            return True

        def run(self, *, advance=0, lag=100, feeds=None, live_age=0, rows=(), status=None, live=None):
            self.t += advance
            data = {"generated_at": self.t, "engine": {"ts": self.t - lag},
                    "feeds": feeds if feeds is not None else {}, "slots": {}}
            n.STATUS.write_text(json.dumps(status if status is not None else data))
            n.LIVE_STATUS.write_text(json.dumps({"ts": self.t - live_age} if live is None else live))
            with paths["paper"].open("a") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
            before = len(self.mail)
            assert n.main() == 0
            return self.mail[before:]

        def row(self, kind="rpc_error_burst", chain="bsc", **fields):
            ts = fields.pop("ts", self.t)
            return {"ts": ts, "iso": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "kind": kind, "chain": chain, **fields}

        def state(self):
            return json.loads(n.STATE.read_text())

        def events(self):
            return [json.loads(s) for s in n.EVENTS.read_text().splitlines()]

        def digest_due(self):
            state = self.state()
            state["last_digest"] = self.t - n.DIGEST_S
            n.save_state(state)

    harness = Harness()
    monkeypatch.setattr(n, "now", lambda: harness.t)
    monkeypatch.setattr(n, "send", harness.send)
    return harness


def test_engine_lag_boundary_mute_recovery_and_new_episode(h):
    assert h.run(lag=100) == []
    assert h.run(advance=60, lag=1799) == []
    sent = h.run(advance=60, lag=1800)
    assert len(sent) == 1 and "引擎停住" in sent[0]["subject"]
    assert "30.0 分钟" in sent[0]["body"]
    assert h.run(advance=60, lag=1860) == []
    assert [e for e in h.events() if e["key"] == "engine_lag"][-1]["muted"] is True
    h.digest_due()
    assert h.run(advance=60, lag=100) == []
    assert "已恢复" in h.run(advance=600, lag=100)[0]["body"]
    assert "engine_lag" not in h.state()["muted"]
    assert len(h.run(advance=60, lag=1800)) == 1
    assert h.run(advance=6 * 3600 - 1, lag=1800) == []
    assert len(h.run(advance=1, lag=1800)) == 1


def test_feed_stale_recovery_unmutes_and_realerts(h):
    h.run()
    bad = {"bsc": {"stale": True, "last_poll_ok_age_s": 40, "errors": {"consecutive": 3, "last": SECRET}}}
    assert "BSC 数据源中断" in h.run(feeds=bad)[0]["subject"]
    assert h.run(advance=60, feeds=bad) == []
    assert h.events()[-1]["muted"] is True
    h.digest_due()
    good = {"bsc": {"stale": False, "last_poll_ok_age_s": 10, "errors": {"consecutive": 0}}}
    assert h.run(advance=60, feeds=good) == []
    assert "已恢复" in h.run(advance=600, feeds=good)[0]["body"]
    assert "feed_down:bsc" not in h.state()["muted"]
    assert len(h.run(advance=60, feeds=bad)) == 1


def test_poll_age_triggers_even_without_stale_flag(h):
    assert h.run(feeds={"robinhood": {"stale": False, "last_poll_ok_age_s": 1800}}) == []
    assert "Robinhood 数据源中断" in h.run(
        advance=1, feeds={"robinhood": {"stale": False, "last_poll_ok_age_s": 1801}})[0]["subject"]
    assert h.events()[-1]["key"] == "feed_down:robinhood"


def test_three_bursts_in_hour_persist_across_runs_and_are_muted(h):
    h.run()
    for i in range(2):
        assert h.run(rows=[h.row(ts=h.t + 600)], advance=600) == []
    sent = h.run(rows=[h.row(ts=h.t + 600)], advance=600)
    assert len(sent) == 1 and "BSC 数据源持续出错" in sent[0]["subject"]
    notices = [e for e in h.events() if e["severity"] == "notice"]
    assert len(notices) == 2
    assert h.events()[-1]["key"] == "rpc_burst:bsc"
    assert h.run(rows=[h.row(ts=h.t + 60)], advance=60) == []
    assert h.events()[-1]["muted"] is True


def test_burst_rolling_window_chain_isolation_and_stale_backlog(h):
    h.run()
    assert h.run(rows=[h.row(ts=h.t - 3601), h.row(), h.row(chain="robinhood")]) == []
    assert h.run(advance=3601, rows=[h.row(ts=h.t + 3601)]) == []
    assert h.run(advance=60, rows=[h.row(ts=h.t + 60)]) == []
    assert len(h.run(advance=60, rows=[h.row(ts=h.t + 60)])) == 1
    assert h.events()[-1]["key"] == "rpc_burst:bsc"


def test_feed_recovered_clears_feed_and_burst_keys_and_resets_count(h):
    h.run()
    bad = {"bsc": {"stale": True}}
    h.run(feeds=bad, rows=[h.row(), h.row(), h.row()])
    assert {"rpc_burst:bsc", "feed_down:bsc"} <= h.state()["muted"].keys()
    h.digest_due()
    good = {"bsc": {"stale": False, "last_poll_ok_age_s": 10, "errors": {"consecutive": 0}}}
    early = h.run(advance=60, feeds=good, rows=[h.row("feed_recovered")])
    assert all("已恢复" not in mail["body"] for mail in early)  # older notices may already be due
    assert {"rpc_burst:bsc", "feed_down:bsc"} <= h.state()["muted"].keys()
    h.digest_due()
    sent = h.run(advance=600, feeds=good)
    assert len(sent) == 1 and "数据源已恢复" in sent[0]["body"]
    assert "feed_down:bsc" not in h.state()["muted"]
    assert "rpc_burst:bsc" not in h.state()["muted"]
    assert h.run(rows=[h.row(), h.row()]) == []
    assert "持续出错" in h.run(rows=[h.row()])[0]["subject"]


def test_chain_freeze_and_feed_stale_are_notices_and_do_not_leak_detail(h):
    h.run()
    h.digest_due()
    cases = [("bsc: " + SECRET, "BSC"), ("robinhood: " + SECRET, "Robinhood"),
             ("bsc-evil: " + SECRET, "一条链"), (SECRET, "一条链"), (None, "一条链"),
             ({"raw": SECRET}, "一条链"), (" BSC: " + SECRET, "一条链")]
    rows = []
    for detail, _ in cases:
        row = h.row("kill_event", trigger="feed_stale_s", level="freeze", pool=None, detail=detail)
        del row["chain"]
        rows.append(row)
    rows += [h.row("kill_event", chain="robinhood", trigger="feed_stale_s", level="freeze", pool=None,
                   detail="bsc: " + SECRET), h.row("feed_stale", detail=SECRET)]
    sent = h.run(rows=rows)
    assert len(sent) == 1 and sent[0]["subject"].startswith(f"LP 汇总：{len(rows)}")
    assert [e["title"].split(" 数据源")[0] for e in h.events()] == [label for _, label in cases] + ["Robinhood", "BSC"]
    assert "常规操作暂停" in sent[0]["body"]
    material = json.dumps(h.events()) + sent[0]["body"]
    for marker in ["private-rpc", "secret-key", "ab" * 32, "bsc-evil"]:
        assert marker not in material


def test_chain_allowlist_and_raw_error_privacy_in_health_bursts_and_recovery(h):
    h.run()
    sent = h.run(feeds={SECRET: {"stale": True, "errors": {"last": SECRET, "consecutive": SECRET}}},
                 rows=[h.row(chain=SECRET, last=SECRET) for _ in range(3)])
    assert len(sent) == 1 and "一条链" in sent[0]["subject"]
    assert {e["key"] for e in h.events() if e["severity"] == "urgent"} == {"rpc_burst:unknown", "feed_down:unknown"}
    h.digest_due()
    h.run(rows=[h.row("feed_recovered", chain=SECRET, detail=SECRET)])
    material = json.dumps(h.state()) + json.dumps(h.events()) + json.dumps(h.mail)
    for marker in ["private-rpc", "secret-key", "ab" * 32]:
        assert marker not in material


def test_live_staleness_accepts_observed_interval_then_alerts_and_recovers(h):
    assert h.run(live_age=817) == []
    assert h.run(live_age=952) == []  # actual normal status update interval observed 2026-10-27
    assert h.run(advance=60, live_age=1800) == []
    sent = h.run(advance=1, live_age=1801)
    assert len(sent) == 1 and "真钱跟随状态" in sent[0]["subject"]
    assert h.events()[-1]["key"] == "stale_live"
    h.digest_due()
    assert h.run(advance=60) == []
    assert "已恢复" in h.run(advance=600)[0]["body"]
    assert "stale_live" not in h.state()["muted"]


def test_invalid_feed_fields_do_not_clear_an_episode_or_leak(h):
    h.run(feeds={"bsc": {"stale": True}})
    assert "feed_down:bsc" in h.state()["muted"]
    h.run(advance=60, status={"generated_at": h.t + 60, "engine": {"ts": SECRET},
                            "feeds": {"bsc": {"stale": SECRET, "last_poll_ok_age_s": SECRET}}})
    assert "feed_down:bsc" in h.state()["muted"]
    assert not any("已恢复" in e["title"] for e in h.events())
    assert SECRET not in json.dumps(h.events())


def test_new_urgent_event_uses_fixed_retry_batch(h, monkeypatch):
    attempts = []

    def flaky(subject, body):
        attempts.append((subject, body))
        return len(attempts) > 1

    monkeypatch.setattr(h.n, "send", flaky)
    h.run(lag=1800)
    assert len(attempts) == 1
    assert h.state()["inflight_pending_urgent"]["events"][0]["key"] == "engine_lag"
    h.run(advance=60, lag=100)
    assert attempts[0] == attempts[1]
    assert h.state()["inflight_pending_urgent"] is None


def replay_e30(h, *, engine_stalled):
    fixture = json.loads((Path(__file__).resolve().parent / "fixtures/e30_alerts.json").read_text())
    rows = fixture["rows"]
    model = fixture["engine_reconstruction"]

    def status(t):
        data = json.loads(json.dumps(model["status_shape"]))
        data["generated_at"] = t
        engine_ts = t - model["normal_lag_s"]
        if engine_stalled and t < model["caught_up_wall_ts"]:
            engine_ts = min(engine_ts, model["stalled_engine_ts"])
        data["engine"]["ts"] = engine_ts
        return data

    h.t = fixture["start_ts"]
    h.run(status=status(h.t))  # initialize offsets before adding historical rows
    cursor = 0
    recovery_end = ((model["caught_up_wall_ts"] + 59) // 60) * 60 + 600
    for tick in range(h.t + 60, max(fixture["end_ts"], recovery_end) + 1, 60):
        fresh = []
        while cursor < len(rows) and rows[cursor]["ts"] <= tick:
            fresh.append(rows[cursor])
            cursor += 1
        h.run(advance=tick - h.t, rows=fresh, status=status(tick))
    assert cursor == len(rows)
    h.digest_due()
    h.run(status=status(h.t))  # flush the delayed recovery notice using the existing digest mechanism
    return fixture


def test_e30_real_alerts_and_stalled_status_first_urgent(h):
    fixture = replay_e30(h, engine_stalled=True)
    urgent = [m for m in h.mail if m["subject"].startswith("【紧急】")]
    assert urgent and urgent[0]["at"] == 1792939620  # 2026-10-25 14:47:00 UTC
    assert "引擎停住" in urgent[0]["subject"]
    engine = [e for e in h.events() if e["key"] == "engine_lag"]
    assert engine[0]["ts"] == urgent[0]["at"]
    assert engine[0]["ts"] - fixture["engine_reconstruction"]["stalled_engine_ts"] == 1802
    assert "30.0 分钟" in urgent[0]["body"]
    assert any("纸面引擎已恢复" in m["body"] for m in h.mail)
    assert next(e["ts"] for e in h.events() if e["title"] == "纸面引擎已恢复，风控评估继续") == 1793023800
    assert "engine_lag" not in h.state()["muted"]
    assert {"BSC 数据源中断，常规操作暂停", "Robinhood 数据源中断，常规操作暂停"} <= {
        e["title"] for e in h.events() if e["kind"] == "kill_event"}


def test_e30_real_alerts_only_rpc_escalation(h):
    fixture = replay_e30(h, engine_stalled=False)
    urgent = [m for m in h.mail if m["subject"].startswith("【紧急】")]
    assert urgent and urgent[0]["at"] == 1792940280  # 2026-10-25 14:58:00 UTC
    assert "BSC 数据源持续出错" in urgent[0]["subject"]
    assert urgent[0]["at"] - fixture["rows"][0]["ts"] == 2114
