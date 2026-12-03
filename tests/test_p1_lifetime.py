"""P1-T7 reporting: actual funding, active-slot accounting, and replay-derived UTC closes."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from threading import Event

import pytest

from lpbot.ops.lifetime import DAY, advance_with_daily, lifetime
from lpbot.ops.runner import PaperRunner
from test_c100_mint_exit_cap import AT, POOL, T0, engine
from test_p1_management import cash_case, managed_engine
from test_p1_owner_ops import new_runner, runner_case
from test_p1_slot_enable import scenario


def identities(data):
    assert data["pnl_usd"] == pytest.approx(data["equity_usd"] - data["principal_usd"])
    assert data["pnl_pct"] == pytest.approx(100 * data["pnl_usd"] / data["principal_usd"])
    assert data["pnl_usd"] == pytest.approx(data["net_usd"] + data["hodl_usd"])


def test_lifetime_active_tenures_keep_original_principal_and_match_continuous_equity(tmp_path):
    eng = scenario(tmp_path, {"since": None})
    advance_with_daily(eng, T0 + 11 * DAY)
    fingerprint = deepcopy(eng.fingerprint())
    data = lifetime(eng)
    assert eng.active_pool("main") != eng.slot_active_history[0]["pool"]
    assert any(e.kind == "reenter" and e.key.slot == "main" for e in eng.ledger.entries)
    for scale, report in data.items():
        portfolio = report["portfolio"]
        identities(portfolio)
        for slot, values in report["slots"].items():
            identities(values)
            assert values["principal_usd"] == eng.capital[slot, scale]
            assert values["start_ts"] == T0 and values["days"] == 11
            if scale == eng.risk_scale:
                assert values["equity_usd"] == pytest.approx(eng._slot_equity(slot, scale, "primary", eng.now))
        for field in ("principal_usd", "equity_usd", "pnl_usd", "fees_usd", "costs_usd", "net_usd", "hodl_usd"):
            assert portfolio[field] == pytest.approx(sum(s[field] for s in report["slots"].values()))
    assert eng.fingerprint() == fingerprint


def test_actual_funding_not_configured_cap_and_late_start_not_engine_start(tmp_path):
    eng, book, ctx = engine(tmp_path, state="pending")
    assert all(v is None for v in lifetime(eng)["k1000"]["portfolio"].values())
    eng.now = AT
    eng.ledger.open_initial(book, ctx, AT, -200, 200, *eng.u_pair(POOL, AT), capital=175)
    eng.now = AT + DAY
    data = lifetime(eng)["k1000"]["slots"]["main"]
    assert book.capital == 1000 and data["principal_usd"] == 175
    assert data["start_ts"] == AT and data["days"] == 1
    identities(data)


def test_initial_managed_open_costs_and_idle_usdt_cash_are_in_lifetime(tmp_path):
    eng = managed_engine(tmp_path / "managed")
    eng.run_until(T0)
    data = lifetime(eng)["k1000"]["slots"]["main"]
    assert data["principal_usd"] == pytest.approx(1000)
    assert data["pnl_usd"] < 0 and data["costs_usd"] > 0
    assert data["net_usd"] == pytest.approx(data["fees_usd"] - data["costs_usd"], abs=1e-9)
    identities(data)
    eng, book, ctx, usdt, connector, prices = cash_case(tmp_path / "cash")
    eng.ledger.settle_to_usdt(book, ctx, AT, usdt, connector, *prices, "usd_stop")
    eng.now = AT
    data = lifetime(eng)["k1000"]["slots"]["main"]
    mark = eng.ledger.valuation(book, ctx, AT, *prices)
    assert book.cash.usd > 0 and book.loose0 == book.loose1 == 0
    assert data["equity_usd"] == pytest.approx(book.cash.usd + book.fees_usd - book.gas)
    assert data["equity_usd"] == mark.equity
    assert data["costs_usd"] == mark.costs
    identities(data)


def test_daily_does_not_change_existing_engine_history_even_with_unaligned_marks(tmp_path):
    plain = scenario(tmp_path / "plain", {"since": None})
    observed = scenario(tmp_path / "observed", {"since": None})
    # Exact closes must not use an hourly/stale mark as a guessed midnight valuation.
    for eng in (plain, observed):
        eng.mark_every = 3700
    plain.run_until(T0 + 11 * DAY + 123)
    advance_with_daily(observed, T0 + 11 * DAY + 123)
    assert observed.fingerprint() == plain.fingerprint()
    assert len(observed._portfolio_daily) == 11
    assert [r["ts"] for r in observed._portfolio_daily] == [T0 + i * DAY for i in range(1, 12)]
    for row in observed._portfolio_daily:
        assert row["date"] == datetime.fromtimestamp(row["ts"] - 1, timezone.utc).strftime("%Y-%m-%d")
        for values in row["scale"].values():
            assert values["pnl_usd"] == pytest.approx(values["equity_usd"] - values["principal_usd"])


def test_daily_restart_repairs_gaps_and_scratch_replay_is_byte_identical(tmp_path):
    run = runner_case(tmp_path, management=False)
    run.clock.t = T0 + 2 * DAY + 123
    run.step()
    status = run.write_status()
    expected = (run.dir / "portfolio_daily.jsonl").read_bytes()
    fingerprint = deepcopy(run.engine.fingerprint())
    assert len(expected.splitlines()) == 2
    assert "## Lifetime (primary arm, USD)" in (run.dir / "status.md").read_text()
    assert status["lifetime"] == lifetime(run.engine)
    assert run.engine.fingerprint() == fingerprint
    run.write_status()
    assert (run.dir / "portfolio_daily.jsonl").read_bytes() == expected
    run.close()
    restarted = new_runner(run.dir, run.cfg_dir, run.clock)
    restarted.step()
    restarted.write_status()
    assert restarted.engine.fingerprint() == fingerprint
    assert (run.dir / "portfolio_daily.jsonl").read_bytes() == expected
    # Missing first day and torn final JSON are repaired from the replay cache, not trusted as a cursor.
    (run.dir / "portfolio_daily.jsonl").write_bytes(expected.splitlines(keepends=True)[1] + b'{"date":')
    restarted.write_status()
    assert (run.dir / "portfolio_daily.jsonl").read_bytes() == expected
    (run.dir / "portfolio_daily.jsonl").unlink()
    restarted.engine = restarted.build_engine()
    restarted.write_status()
    assert (run.dir / "portfolio_daily.jsonl").read_bytes() == expected
    restarted.clock.t += DAY
    restarted.step()
    restarted.write_status()
    extended = (run.dir / "portfolio_daily.jsonl").read_bytes()
    assert extended.startswith(expected) and len(extended.splitlines()) == 3
    assert len({json.loads(row)["ts"] for row in extended.splitlines()}) == 3
    restarted.close()


@pytest.mark.parametrize("interrupted", [False, True])
def test_daily_concurrent_reader_sees_only_complete_snapshots_during_short_write(tmp_path, monkeypatch, interrupted):
    run = runner_case(tmp_path, management=False)
    try:
        run.clock.t = T0 + 2 * DAY + 123
        run.step()
        rows = run.engine._portfolio_daily
        assert len(rows) == 2
        run.engine._portfolio_daily = rows[:1]
        run.write_portfolio_daily()
        path = run.dir / "portfolio_daily.jsonl"
        old = path.read_bytes()
        new = "".join(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in rows).encode()
        run.engine._portfolio_daily = rows
        half_written, reader_done = Event(), Event()
        original_open = Path.open

        class ShortWrite:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stream.close()

            def write(self, text):
                middle = len(text) // 2
                self.stream.write(text[:middle])
                self.stream.flush()
                half_written.set()
                assert reader_done.wait(5), "concurrent reader did not finish"
                if interrupted:
                    raise OSError("injected interrupted daily write")
                self.stream.write(text[middle:])
                return len(text)

        def intercepted(target, mode="r", *args, **kwargs):
            stream = original_open(target, mode, *args, **kwargs)
            if target.parent == run.dir and target.name.startswith(path.name) and mode in ("a", "w"):
                return ShortWrite(stream)
            return stream

        def read_during_write():
            assert half_written.wait(5), "writer did not reach injection point"
            try:
                return path.read_bytes()
            finally:
                reader_done.set()

        with ThreadPoolExecutor(max_workers=1) as workers:
            reader = workers.submit(read_during_write)
            with monkeypatch.context() as patch:
                patch.setattr(Path, "open", intercepted)
                if interrupted:
                    with pytest.raises(OSError, match="injected interrupted daily write"):
                        run.write_portfolio_daily()
                else:
                    run.write_portfolio_daily()
            visible = reader.result(timeout=5)
        assert visible in (old, new)
        assert [json.loads(line) for line in visible.splitlines()] in (rows[:1], rows)
        assert path.read_bytes() == (old if interrupted else new)
        # A subsequent publication recovers from the interrupted temporary write, with no duplicate date.
        run.write_portfolio_daily()
        assert path.read_bytes() == new
    finally:
        run.close()


def test_daily_invalid_encoding_is_repaired_without_blocking_status(tmp_path, monkeypatch):
    from lpbot.ops import runner as module

    run = runner_case(tmp_path, management=False)
    try:
        run.clock.t = T0 + 2 * DAY + 123
        run.step()
        run.write_status()
        path = run.dir / "portfolio_daily.jsonl"
        expected = path.read_bytes()
        for _ in range(2):
            path.write_bytes(expected + b"\xff")
            (run.dir / "status.json").write_text("stale JSON")
            (run.dir / "status.md").write_text("stale Markdown")
            run.clock.t += 1
            result = run.write_status()
            assert path.read_bytes() == expected
            assert (run.dir / "status.json").read_text() == json.dumps(result, indent=1, default=str)
            assert (run.dir / "status.md").read_text() == run.render_status_md(result)

        original_write = module._atomic_write
        def reject_redundant_daily_write(target, text):
            assert target != path, "unchanged daily snapshot should not be rewritten"
            original_write(target, text)
        monkeypatch.setattr(module, "_atomic_write", reject_redundant_daily_write)
        run.write_status()
        assert path.read_bytes() == expected
    finally:
        run.close()
