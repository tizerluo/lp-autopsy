"""Review R3 counterexamples through main(), durable state and fake mail."""
import pytest

from .test_notify2 import SECRET, h  # noqa: F401 - reuse the complete offline main() fixture


def paper(t, *, engine=None, feeds=None, generated=None):
    return {"generated_at": t if generated is None else generated,
            "engine": engine, "feeds": feeds or {}, "slots": {}}


def feed(*, stale=False, age=20, consecutive=0):
    return {"bsc": {"stale": stale, "last_poll_ok_age_s": age,
                    "errors": {"consecutive": consecutive, "last": SECRET}}}


def test_r3_startup_without_any_success_alerts_after_30_minutes(h):
    start = h.t
    for minute in range(32):
        t = start + minute * 60
        h.run(advance=t - h.t, status=paper(t, feeds=feed(age=None, consecutive=5)))
    urgent = [m for m in h.mail if m["subject"].startswith("【紧急】")]
    assert urgent and urgent[0]["at"] == start + 1800
    keys = {e["key"] for e in h.events() if e["severity"] == "urgent"}
    assert {"engine_lag", "feed_down:bsc"} <= keys
    assert not any("已恢复" in e["title"] for e in h.events())
    assert SECRET not in str(h.mail) + str(h.events()) + str(h.state())


def test_r3_startup_shape_and_recovered_log_cannot_clear_an_existing_alarm(h):
    h.run(lag=1800, feeds=feed(stale=True, age=1900, consecutive=5))
    before = dict(h.state()["muted"])
    h.digest_due()
    for _ in range(12):
        t = h.t + 60
        h.run(advance=60, status=paper(t, feeds=feed(age=None, consecutive=5)),
              rows=[h.row("feed_recovered", ts=t)])
    assert {"engine_lag", "feed_down:bsc"} <= h.state()["muted"].keys()
    assert h.state()["muted"]["feed_down:bsc"]["at"] == before["feed_down:bsc"]["at"]
    assert not any("已恢复" in e["title"] for e in h.events())


@pytest.mark.parametrize("stale", ["false", 0, None])
def test_r3_wrong_stale_type_with_age_20_is_unknown_not_recovered(h, stale):
    h.run(feeds=feed(stale=True, age=1900))
    h.digest_due()
    h.run(advance=60, feeds=feed(stale=stale))
    h.run(advance=600, feeds=feed(stale=stale))
    assert "feed_down:bsc" in h.state()["muted"]
    assert not any("已恢复" in e["title"] for e in h.events())


@pytest.mark.parametrize("consecutive", [None, "0", False, -1])
def test_r3_invalid_error_counter_is_not_recovery_evidence(h, consecutive):
    h.run(feeds=feed(stale=True, age=1900))
    h.digest_due()
    h.run(advance=60, feeds=feed(consecutive=consecutive))
    h.run(advance=600, feeds=feed(consecutive=consecutive))
    assert "feed_down:bsc" in h.state()["muted"]
    assert not any("已恢复" in e["title"] for e in h.events())


@pytest.mark.parametrize("which,key", [("engine", "engine_lag"), ("live", "stale_live"),
                                      ("generated", "stale_status")])
@pytest.mark.parametrize("ahead", [30, 3600])
def test_r3_future_timestamps_and_negative_ages_alert_as_unknown_after_30_minutes(h, which, key, ahead):
    start = h.t
    for minute in range(32):
        t = start + minute * 60
        generated = t + ahead if which == "generated" else t
        engine = t + ahead if which == "engine" else generated - 100
        live = {"ts": t + ahead if which == "live" else t}
        h.run(advance=t - h.t, status=paper(t, generated=generated, engine={"ts": engine}), live=live)
    urgent = [m for m in h.mail if m["subject"].startswith("【紧急】")]
    assert urgent and urgent[0]["at"] == start + 1800
    assert key in h.state()["muted"]
    assert not any("已恢复" in e["title"] for e in h.events())


def test_r3_future_status_cannot_clear_existing_engine_and_live_alarms(h):
    h.run(lag=1800, live_age=1801)
    h.digest_due()
    for _ in range(12):
        t = h.t + 60
        h.run(advance=60, status=paper(t, generated=t + 3600, engine={"ts": t + 3500}),
              live={"ts": t + 3600})
    assert {"engine_lag", "stale_live"} <= h.state()["muted"].keys()
    assert not any("已恢复" in e["title"] for e in h.events())


def test_r3_ten_flaps_stay_one_episode_until_continuous_ten_minute_recovery(h):
    h.run(lag=1800, feeds=feed(stale=True, age=1900), live_age=1801)
    initial = {key: value["at"] for key, value in h.state()["muted"].items()}
    h.digest_due()
    for i in range(1, 11):
        bad = i % 2 == 0
        t = h.t + 60
        h.run(advance=60, lag=1800 if bad else 100, live_age=1801 if bad else 0,
              feeds=feed(stale=bad, age=1900 if bad else 20),
              rows=[] if bad else [h.row("feed_recovered", ts=t)])
    assert len([m for m in h.mail if m["subject"].startswith("【紧急】")]) == 1
    assert all(h.state()["muted"][key]["at"] == at for key, at in initial.items())
    assert not any("已恢复" in e["title"] for e in h.events())
    h.run(advance=60, feeds=feed())
    h.run(advance=599, feeds=feed())
    assert all(key in h.state()["muted"] for key in initial)
    h.run(advance=1, feeds=feed())
    assert all(key not in h.state()["muted"] for key in initial)
    assert len([e for e in h.events() if "已恢复" in e["title"]]) == 3
    h.run(advance=60, lag=1800, feeds=feed(stale=True, age=1900), live_age=1801)
    assert len([m for m in h.mail if m["subject"].startswith("【紧急】")]) == 2


def test_r3_unknown_interrupts_a_partly_completed_recovery_streak(h):
    h.run(lag=1800, live_age=1801)
    h.digest_due()
    h.run(advance=60)
    h.run(advance=300, status={}, live={"ts": None})
    h.run(advance=300)
    assert {"engine_lag", "stale_live"} <= h.state()["muted"].keys()
    assert not any("已恢复" in e["title"] for e in h.events())
    h.run(advance=599)
    assert {"engine_lag", "stale_live"} <= h.state()["muted"].keys()
    h.run(advance=1)
    assert not ({"engine_lag", "stale_live"} & h.state()["muted"].keys())
