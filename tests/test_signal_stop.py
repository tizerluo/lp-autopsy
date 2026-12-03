"""Regression tests ensuring SIGTERM during poll sleep does not self-deadlock on Event._cond._lock."""

from __future__ import annotations

import os
import signal
import threading
import time

from lpbot.observe.process import ObservationProcess
from lpbot.ops.runner import PaperRunner


def _send_sigterm_after(delay_s: float) -> threading.Thread:
    def _fire() -> None:
        time.sleep(delay_s)
        os.kill(os.getpid(), signal.SIGTERM)

    t = threading.Thread(target=_fire, daemon=True)
    t.start()
    return t


def test_runner_sigterm_during_wait_does_not_deadlock() -> None:
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    runner = PaperRunner.__new__(PaperRunner)
    runner.stop_event = threading.Event()
    runner.chains = ["bsc"]
    runner.chains_cfg = {"bsc": {"poll_seconds": 30}}
    runner.clock = time.time
    runner.dir = "dummy"
    runner.use_hyperrpc = False
    runner.engine = None
    runner.state = {}
    runner.store = None
    alerts: list[tuple[str, dict]] = []
    runner.ensure_init = lambda: None
    runner.step = lambda: None
    runner._alert = lambda kind, **kw: alerts.append((kind, kw))
    runner._save_state = lambda: None
    runner.close = lambda: None
    try:
        t0 = time.monotonic()
        sender = _send_sigterm_after(0.15)
        runner.run(hours=1.0, install_signals=True)
        sender.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"PaperRunner took {elapsed:.2f}s to exit on SIGTERM"
        assert runner.stop_event.is_set()
        assert any(k == "runner_stop" and kw.get("reason") == "signal/stop" for k, kw in alerts)
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)


def test_observe_sigterm_during_wait_does_not_deadlock() -> None:
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    proc = ObservationProcess.__new__(ObservationProcess)
    proc.stop_event = threading.Event()
    proc.cfg = {"since": "2026-11-04T00:00:00Z", "since_ts": 1, "poll_seconds": 30}
    proc.clock = time.time
    proc.store = None
    closed = []
    proc.step = lambda: None
    proc.close = lambda: closed.append(True)
    try:
        t0 = time.monotonic()
        sender = _send_sigterm_after(0.15)
        proc.run(hours=1.0, install_signals=True)
        sender.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"ObservationProcess took {elapsed:.2f}s to exit on SIGTERM"
        assert proc.stop_event.is_set()
        assert closed == [True]
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
