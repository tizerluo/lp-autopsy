"""C21: live follower decision rules and the paper runner's live target (offline)."""
from __future__ import annotations

import json

import pytest

from lpbot.live.follower import decide

from test_wp8_ops import STEP_TIMES, BASE, Clock, make_runner  # noqa: F401

P, Q = "bsc:0xaa", "bsc:0xbb"
NOW = 1_800_000_000


def _t(**kw):
    return {"id": "x", "ts": NOW - 60, "wall": NOW - 10, "kind": "remint", "pool": P, "tick_lower": -100,
            "tick_upper": 100, "flat": False, "halted": False, **kw}


CUR = {"pool": P, "token_id": 7, "tick_lower": -100, "tick_upper": 100}


@pytest.fixture(scope="module")
def run(smoke_run):
    return smoke_run


def test_in_sync_rebalance_and_pool_switch():
    assert decide(_t(), CUR, NOW, 0)[0] == "none"
    assert decide(_t(tick_lower=-50, tick_upper=150), CUR, NOW, 0)[0] == "rebalance"
    assert decide(_t(pool=Q), CUR, NOW, 0)[0] == "exit"                          # exit first, open next step
    assert decide(_t(pool=Q), {}, NOW, 0)[0] == "open"


def test_flat_halted_and_kill_exit():
    assert decide(_t(flat=True, kind="exit", tick_lower=None, tick_upper=None), CUR, NOW, 0)[0] == "exit"
    assert decide(_t(halted=True), CUR, NOW, 0)[0] == "exit"
    assert decide(_t(flat=True), {}, NOW, 0)[0] == "none"


def test_silent_runner_and_missing_target_never_act():
    assert decide(None, CUR, NOW, 0)[0] == "wait"
    assert decide(_t(wall=NOW - 601), CUR, NOW, 0)[0] == "wait"
    assert decide(_t(wall=NOW - 601, halted=True), CUR, NOW, 0)[0] == "wait"     # even an exit waits for a live brain


def test_stale_target_opens_only_while_the_price_is_inside():
    old = _t(ts=NOW - 7200)
    assert decide(old, {}, NOW, 0)[0] == "open"
    assert decide(old, {}, NOW, 100)[0] == "wait"                                # upper tick is exclusive
    assert decide(old, {}, NOW, None)[0] == "wait"
    assert decide(_t(), {}, NOW, 500)[0] == "open"                               # fresh: mirror paper even out of range


def test_runner_writes_the_main_dust_target_each_step(run, tmp_path):
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    r.init()
    for t in STEP_TIMES:
        clock.t = t
        r.step()
    d = json.loads((tmp_path / "live_target.json").read_text())
    eng = r.engine
    mine = [e for e in eng.ledger.entries if (e.key.slot, e.key.arm, e.key.scale) == ("main", "primary", "dust")
            and e.kind in ("open", "remint", "reenter", "exit")]
    assert {e.key.pool for e in mine} - {eng._active["main"]}, "fixture should also have backup-pool entries"
    last = [e for e in mine if e.key.pool == eng._active["main"]][-1]                # never a backup's action
    assert d["ts"] == last.ts and d["pool"] == last.key.pool and d["kind"] == last.kind
    assert d["wall"] == int(clock.t) and d["active"] == eng._active["main"]
    if last.kind != "exit":
        assert (d["tick_lower"], d["tick_upper"]) == (last.data["tick_lower"], last.data["tick_upper"])
    assert d["flat"] == (last.kind == "exit" or last.key.pool != d["active"])
    sw = [h for h in eng.slot_active_history if h["slot"] == "main" and h.get("prev")]     # C82 round 2
    assert d["switch"] == ({k: (int(v) if k == "ts" else v) for k, v in sw[-1].items() if k in ("ts", "prev", "pool",
                                                                                               "reason")} if sw else None)
    mk = eng.book_mark(last.key)                                                     # C22: paper mark for recon
    assert d["paper"]["pool"] == d["active"] and d["paper"]["equity"] == pytest.approx(mk.equity)
    assert d["paper"]["a0"] == mk.a0 and d["paper"]["u1"] == mk.u1
    r.close()


# ----------------------------------------------------------------------------- C22: fail closed, live book, recon
from lpbot.exec.sender import CapExceeded, SendGuard, SendPaused, Sender  # noqa: E402
from lpbot.live import recon  # noqa: E402
from lpbot.live.follower import LiveFollower  # noqa: E402

U, X = "0x" + "aa" * 20, "0x" + "bb" * 20         # quote (USDT-like, 18 dec, $1) / risky token


class _Sender(Sender):
    def __init__(self, d):
        self.guard, self.wallet = SendGuard(d), "0x" + "cc" * 20
        self.chain = "bsc"


def _follower(tmp_path, clock_t=NOW):
    paper, live = tmp_path / "paper", tmp_path / "live"
    paper.mkdir()
    (paper / "live_target.json").write_text(json.dumps(_t(active=P)))
    f = LiveFollower(paper, live, None, {}, None, {P: object()}, 90.0, _Sender(live), clock=lambda: clock_t)
    f.verify_current = lambda cur: None
    f.target = lambda: _t(active=P)
    import lpbot.live.follower as F
    F.price = lambda rpc, meta: (0, 0)
    f._balances = lambda meta: {U: 100 * 10 ** 18, X: 0, "native": 10 ** 18}
    return f


def test_failure_after_a_broadcast_pauses_and_every_later_step_is_a_no_op(tmp_path, monkeypatch):
    import lpbot.live.follower as F
    monkeypatch.setattr(F, "price", lambda rpc, meta: (0, 0))
    f = _follower(tmp_path)
    calls = []

    def boom(*a):
        calls.append(a)
        f.sender.guard.audit({"event": "broadcast", "spend_usd": 45})       # the swap went out ...
        raise RuntimeError("mint receipt has no token id")                   # ... then the plan broke
    f._execute = boom
    out = f.step(armed=True)
    assert out["broadcasts"] == 1 and "no token id" in out["error"] and f.sender.guard.paused()
    assert (f.dir / "inflight.json").exists()                                # kept for the human reconciling it
    assert f.step(armed=True)["action"] == "paused" and len(calls) == 1
    kinds = [json.loads(x)["kind"] for x in (f.dir / "live_alerts.log").read_text().splitlines()]
    assert kinds == ["residual_pending", "live_error", "live_paused"]
    with pytest.raises(SendPaused, match="residual recovery"):
        f.sender.guard.resume("checked by hand")
    f.sender.guard.audit({"event": "residual_recovered", "chain": "bsc", "wallet": f.sender.wallet})
    f.sender.guard.resume("checked by hand")                                 # recovery alone is not enough while
    assert f.step(armed=True)["action"] == "paused" and f.sender.guard.paused()   # the in-flight marker is there


def test_refusal_before_any_broadcast_does_not_pause(tmp_path, monkeypatch):
    import lpbot.live.follower as F
    monkeypatch.setattr(F, "price", lambda rpc, meta: (0, 0))
    f = _follower(tmp_path)

    def refuse(*a):
        raise CapExceeded("live open of $90.00 (swap + mint) does not fit today's cap")
    f._execute = refuse
    out = f.step(armed=True)
    assert out["broadcasts"] == 0 and not f.sender.guard.paused() and not (f.dir / "inflight.json").exists()
    assert not f.current()


def test_a_repeating_refusal_alerts_once_an_hour_but_every_step_is_logged(tmp_path, monkeypatch):
    import lpbot.live.follower as F
    monkeypatch.setattr(F, "price", lambda rpc, meta: (0, 0))
    now = [NOW]
    f = _follower(tmp_path)
    f.clock = lambda: now[0]
    f.target = lambda: _t(active=P, ts=now[0] - 60, wall=now[0] - 10)   # the paper runner keeps writing
    msg = ["CapExceeded: live open of $90.00 (swap + mint) does not fit today's cap"]

    def refuse(*a):
        raise RuntimeError(msg[0])
    f._execute = refuse

    def alerts():
        return [json.loads(x) for x in (f.dir / "live_alerts.log").read_text().splitlines()]
    for _ in range(30):                                       # 30 one-minute loops
        f.step(armed=True)
        now[0] += 60
    assert len(alerts()) == 1 and "repeats" not in alerts()[0]
    for _ in range(31):                                       # past the hour: one more, carrying the count
        f.step(armed=True)
        now[0] += 60
    assert len(alerts()) == 2 and alerts()[1]["repeats"] == 59
    msg[0] = "RuntimeError: wallet holds less than $90.0 of WBNB"
    f.step(armed=True)                                        # a different error alerts at once
    assert len(alerts()) == 3 and alerts()[2]["error"].endswith("WBNB") and "repeats" not in alerts()[2]
    logged = [json.loads(x) for x in (f.dir / "live_follow.jsonl").read_text().splitlines()]
    assert sum("error" in r for r in logged) == 62

    def boom(*a):
        f.sender.guard.audit({"event": "broadcast", "spend_usd": 45})
        raise RuntimeError(msg[0])
    f._execute = boom
    f.step(armed=True)                                        # an error after a broadcast always alerts
    assert alerts()[-1]["broadcasts"] == 1 and alerts()[-1]["paused"]


def test_restart_with_an_action_in_flight_pauses_before_reading_anything(tmp_path):
    f = _follower(tmp_path)
    f._write("inflight.json", {"action": "open"})
    f._execute = lambda *a: pytest.fail("must not act")
    assert f.step(armed=True)["action"] == "paused" and "in flight" in f.sender.guard.paused()


def test_live_book_and_reconciliation_math():
    u = {U: 1e-18, X: 2e-15}                                   # X = $2000 per 1e18 raw ... i.e. $0.002 per 1e12
    bk = recon.book_open(90.0, U, 1e-18, "bsc")
    assert bk["loose"] == {U.lower(): 90 * 10 ** 18}
    before = {U.lower(): 100 * 10 ** 18, X.lower(): 0, "native": 10 ** 18}
    after = {U.lower(): 10 * 10 ** 18, X.lower(): 10 ** 14, "native": 10 ** 18 - 10 ** 14}     # $0.2 X left loose
    pos = {U.lower(): 45 * 10 ** 18, X.lower(): int(44.7e18 / 2000)}                           # $89.7 in the position
    paper0 = {"pool": P, "ts": 1, "equity": 90.0, "hodl": 90.0, "fees": 1.0, "costs": 0.5, "a0": 45e18, "a1": 2.25e16,
              "u0": 1e-18, "u1": 2e-15}
    bk = recon.book_apply(bk, "open", before, after, 600e-18, 100, pos, {U.lower(): 1e-18, X.lower(): 2e-15}, paper0)
    assert bk["loose"][U.lower()] == 0 and abs(bk["gas_usd"] - 0.06) < 1e-9
    assert abs(bk["value_open"] - 89.9) < 1e-6 and bk["paper_open"] == paper0 and bk["opened_ts"] == 100
    ul = {U.lower(): 1e-18, X.lower(): 2e-15}
    same = recon.evaluate(bk, pos, {}, ul, paper0)
    assert abs(same["equity"] - 89.84) < 1e-6 and abs(same["net_w"] + 0.06) < 1e-6          # only gas
    assert abs(same["net"] + 0.16) < 1e-6 and abs(same["open_cost_usd"] - 0.1) < 1e-6        # + the open's cost
    assert abs(same["deviation_usd"] + 0.06) < 1e-6
    # X +10%, position unchanged in tokens (illustrative), $0.30 uncollected fees in U; paper earned $0.40 net_w
    ux = {U.lower(): 1e-18, X.lower(): 2.2e-15}
    paper1 = {**paper0, "ts": 2, "equity": 90.0 + 2.25e16 * 0.2e-15 + 0.4, "fees": 1.4, "u1": 2.2e-15}
    ev = recon.evaluate(bk, pos, {U.lower(): 3 * 10 ** 17}, ux, paper1)
    assert abs(ev["net_w"] - (0.3 - 0.06)) < 1e-6 and abs(ev["paper"]["net_w"] - 0.4) < 1e-6
    assert abs(ev["deviation_usd"] - (0.24 - 0.4)) < 1e-6
    assert recon.evaluate(bk, pos, {}, ux, {**paper1, "pool": Q})["paper"] is None             # paper switched pool


def test_daily_row_once_per_day_after_0030(tmp_path):
    day0 = 1_792_195_200                                       # 2026-10-17 00:00Z
    t = {"now": day0 + 3600}
    f = _follower(tmp_path)
    f.clock = lambda: t["now"]
    f.metas = {}
    f.usd = lambda chain, t: 1e-18 if t.lower() == U.lower() else None
    bk = {**recon.book_open(90.0, U, 1e-18, "bsc"), "basket": {U.lower(): 90 * 10 ** 18}, "value_open": 90.0,
          "opened_ts": day0 + 1800}
    f._write("live_book.json", bk)
    f._log({"action": "open", "executed": True, "tx_hashes": ["0x1", "0x2"]})
    f.report()
    assert not (f.dir / "recon_daily.jsonl").exists()          # the book did not exist during 10-16
    t["now"] = day0 + 86400 + 600                              # 10-18 00:10Z: too early
    f.report()
    assert not (f.dir / "recon_daily.jsonl").exists()
    t["now"] = day0 + 86400 + 1900
    f.report()
    f.report()
    rows = [json.loads(x) for x in (f.dir / "recon_daily.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["date"] == "2026-10-17" and rows[0]["tx_hashes"] == ["0x1", "0x2"]
    assert "| 2026-10-17 |" in (f.dir / "recon_daily.md").read_text()
    assert json.loads((f.dir / "live_status.json").read_text())["eval"]["equity"] == pytest.approx(90.0)


def test_executed_action_records_the_residual_reset_tx_too(tmp_path, monkeypatch):
    """C24 P3: the sender's approve(0) reset after a mint is mined during the action but not in the plan's return."""
    import lpbot.live.follower as F
    monkeypatch.setattr(F, "price", lambda rpc, meta: (0, 0))
    f = _follower(tmp_path)
    g = f.sender.guard
    g.audit({"event": "mined", "tx_hash": "0xold", "status": 1, "gas_usd": 9.0})   # an earlier action: not counted

    def run(*a):
        for h, gas in (("0xa", 0.01), ("0xm", 0.02), ("0xr", 0.001)):              # approve, mint, residual reset
            g.audit({"event": "broadcast", "spend_usd": 1})
            g.audit({"event": "mined", "tx_hash": h, "status": 1, "gas_usd": gas})
        return [{"tx_hash": "0xa", "gas_usd": 0.01}, {"tx_hash": "0xm", "gas_usd": 0.02}], \
            {"pool": P, "token_id": 9, "tick_lower": -100, "tick_upper": 100}
    f._execute = run
    out = f.step(armed=True)
    assert out["executed"] and out["tx_hashes"] == ["0xa", "0xm", "0xr"]
    assert out["gas_usd"] == pytest.approx(0.031)


def test_dry_run_decisions_alert_as_would_not_as_executed(tmp_path, monkeypatch):
    import lpbot.live.follower as F
    monkeypatch.setattr(F, "price", lambda rpc, meta: (0, 0))
    f = _follower(tmp_path)
    f._execute = lambda *a: pytest.fail("dry-run must not act")
    assert f.step(armed=False)["action"] == "open"
    f.step(armed=False)                                                      # same decision: no second alert
    kinds = [json.loads(x)["kind"] for x in (f.dir / "live_alerts.log").read_text().splitlines()]
    assert kinds == ["live_would_open"]


def test_verify_open_checks_pass_on_a_clean_open_and_name_each_failure():
    from lpbot.live import verify as V
    W, NPM, P = "0x" + "ab" * 20, "0x" + "cd" * 20, "bsc:0x8768c8969e177575e37435b8295afa2dfb231c86"
    tgt = {"pool": P, "tick_lower": -35400, "tick_upper": -35150}
    il = {"address": NPM, "topics": [V.INCREASE_LIQ, "0x" + (7).to_bytes(32, "big").hex()],
          "data": "0x" + b"".join(x.to_bytes(32, "big") for x in (55, 45 * 10**18, 10**17)).hex()}
    assert V.increase_liquidity({"logs": [il]}, NPM, 7) == {"liquidity": 55, "amount0": 45 * 10**18, "amount1": 10**17}
    assert V.increase_liquidity({"logs": [il]}, NPM, 8) is None
    hs = ["0x1", "0x2"]
    base = dict(since=1000, wallet=W, target=tgt, budget=90.0,
                follow=[{"ts": 1100, "action": "open", "executed": True, "tx_hashes": hs}],
                audit=[*({"event": "mined", "status": 1, "tx_hash": h} for h in hs),
                       {"event": "broadcast", "ts": 1050, "iso": "1970-01-01T00:17:30Z", "spend_usd": 90.0},
                       {"event": "broadcast", "ts": 1060, "iso": "1970-01-01T00:17:40Z", "spend_usd": 45.0}],
                position={"pool": P, "token_id": 7, "tick_lower": -35400, "tick_upper": -35150},
                receipts={h: {"status": "0x1", "from": W.upper().replace("0X", "0x")} for h in hs},
                onchain_pos={"tick_lower": -35400, "tick_upper": -35150, "liquidity": 55}, owner=W,
                allowances={"USDT->npm": 0, "USDT->router": 0, "FXIon->npm": 0, "FXIon->router": 0},
                files={"inflight": False, "paused": False}, book={"slot": "main"}, status={"eval": {"equity": 89.4}})
    res = V.check(**base)
    assert all(ok for _, ok, _ in res), [r for r in res if not r[1]]
    failed = lambda **kw: {n for n, ok, _ in V.check(**{**base, **kw}) if not ok}  # noqa: E731
    assert failed(allowances={**base["allowances"], "USDT->router": 1}) == {"all residual allowances 0"}
    assert failed(receipts={"0x1": {"status": "0x0", "from": W}, "0x2": base["receipts"]["0x2"]}) == {
        "every tx mined status 1 from the wallet"}
    assert failed(onchain_pos={"tick_lower": -35400, "tick_upper": -35150, "liquidity": 0}) == {
        "NPM position ticks match, liquidity > 0"}
    assert failed(owner="ownerOf reverted: burned") == {"tokenId owned by the wallet"}
    assert failed(audit=base["audit"] + [{"event": "broadcast", "ts": 1070, "iso": "1970-01-01T00:17:50Z",
                                          "spend_usd": 101.0}]) == {"per-tx spend within cap",
                                                                    "UTC-day spend within cap"}
    assert failed(files={"inflight": True, "paused": False}) == {"no inflight.json, sending not paused"}
    assert failed(status={"eval": {"equity": 80.0}}) == {"live equity >= 98% of budget"}
    assert "executed open after since" in failed(since=1200)


# ----------------------------------------------------------------------------- C59: deviation survives a pool switch

def _paper(pool, ts, equity, fees, a0, a1, u0, u1):
    return {"pool": pool, "ts": ts, "equity": equity, "hodl": equity, "fees": fees, "costs": 0.0, "a0": a0, "a1": a1,
            "u0": u0, "u1": u1}


def test_c59_a_re_open_in_another_pool_re_anchors_the_paper_comparison():
    """Each pool's paper book is its own: after exit -> open in Q, the deviation compares live and paper since the
    re-open (before C59 it stayed None for the life of the position); the inception net is unchanged."""
    u = {U.lower(): 1e-18, X.lower(): 2e-15}
    bk = recon.book_open(90.0, U, 1e-18, "bsc")
    pos = {U.lower(): 45 * 10 ** 18, X.lower(): int(45e18 / 2000)}
    pP = _paper(P, 1, 90.0, 1.0, 45e18, 2.25e16, 1e-18, 2e-15)
    bk = recon.book_apply(bk, "open", {U.lower(): 90 * 10 ** 18, X.lower(): 0, "native": 10 ** 18},
                          {U.lower(): 0, X.lower(): 0, "native": 10 ** 18 - 10 ** 14}, 600e-18, 100, pos, u, pP)
    first = recon.evaluate(bk, pos, {}, u, pP)
    assert first["seg_net_w"] == pytest.approx(first["net_w"]) and first["deviation_usd"] == pytest.approx(-0.06)
    # exit: everything back loose (U 45 + X 0.0225 = $90), then open in Q with $0.06 more gas
    bk = recon.book_apply(bk, "exit", {U.lower(): 0, X.lower(): 0, "native": 10 ** 18 - 10 ** 14},
                          {U.lower(): 45 * 10 ** 18, X.lower(): int(45e18 / 2000), "native": 10 ** 18 - 2 * 10 ** 14},
                          600e-18, 200, {}, u, None)
    pQ0 = _paper(Q, 300, 50.0, 2.0, 25e18, 1.25e16, 1e-18, 2e-15)
    bk = recon.book_apply(bk, "open", {U.lower(): 45 * 10 ** 18, X.lower(): int(45e18 / 2000),
                                       "native": 10 ** 18 - 2 * 10 ** 14},
                          {U.lower(): 0, X.lower(): 0, "native": 10 ** 18 - 3 * 10 ** 14}, 600e-18, 300, pos, u, pQ0)
    assert bk["paper_open"] == pP and bk["opened_ts"] == 100                  # the inception anchor is kept
    assert bk["seg"]["ts"] == 300 and bk["seg"]["paper"] == pQ0 and abs(bk["seg"]["gas_usd"] - 0.12) < 1e-9
    # X +10%; live earned $0.30 of fees; paper Q earned $0.25 net_w
    ux = {U.lower(): 1e-18, X.lower(): 2.2e-15}
    pQ1 = {**pQ0, "ts": 400, "equity": 50.0 + 1.25e16 * 0.2e-15 + 0.25, "u1": 2.2e-15}
    ev = recon.evaluate(bk, pos, {U.lower(): 3 * 10 ** 17}, ux, pQ1)
    assert ev["seg_ts"] == 300 and ev["seg_net_w"] == pytest.approx(0.30 - 0.06)    # this open's gas counts
    assert ev["paper"]["net_w"] == pytest.approx(0.25) and ev["deviation_usd"] == pytest.approx(0.24 - 0.25)
    assert ev["net_w"] == pytest.approx(0.30 - 0.18)                          # inception: all three actions' gas
    assert recon.evaluate(bk, pos, {}, ux, {**pQ1, "pool": P})["deviation_usd"] is None


def test_c59_a_pre_c59_book_after_a_switch_is_anchored_at_the_next_report(tmp_path):
    """The live book on 10-19: its only anchor is the FXIon/USDT paper book, the position is in FXIon/WBNB. The next
    report anchors a segment there (deviation 0 at the anchor) and later reports measure from it."""
    t = {"now": NOW}
    f = _follower(tmp_path)
    f.clock = lambda: t["now"]
    f.metas = {Q: object()}
    pos = {U.lower(): 45 * 10 ** 18, X.lower(): int(45e18 / 2000)}
    fees = {"v": {U.lower(): 10 ** 17}}
    f._pos_tokens = lambda meta, cur: dict(pos)
    f._fees_tokens = lambda meta, cur: dict(fees["v"])
    px = {"x": 2e-15}
    f.usd = lambda chain, tok: 1e-18 if tok.lower() == U.lower() else px["x"]
    pP = _paper(P, 1, 90.0, 1.0, 45e18, 2.25e16, 1e-18, 2e-15)
    bk = {**recon.book_open(90.0, U, 1e-18, "bsc"), "loose": {U.lower(): 5 * 10 ** 16}, "gas_usd": 0.2,
          "basket": {U.lower(): 90 * 10 ** 18}, "value_open": 90.0, "paper_open": pP, "opened_ts": NOW - 86400}
    f._write("live_book.json", bk)
    f._save({"pool": Q, "token_id": 9, "tick_lower": -100, "tick_upper": 100})
    pQ = _paper(Q, NOW, 60.0, 3.0, 30e18, 1.5e16, 1e-18, 2e-15)
    f.target = lambda: {**_t(pool=Q, active=Q), "paper": tgt["p"]}
    tgt = {"p": pQ}
    (f.dir / "inflight.json").write_text("{}")
    assert f.report()["eval"]["deviation_usd"] is None and "seg" not in f.book()   # never mid-action
    (f.dir / "inflight.json").unlink()
    st = f.report()
    seg = f.book()["seg"]
    assert seg["lazy"] and seg["ts"] == NOW and seg["paper"] == pQ and seg["gas_usd"] == 0.2
    assert st["eval"]["seg_net_w"] == pytest.approx(0.0) and st["eval"]["deviation_usd"] == pytest.approx(0.0)
    # an hour later: X +10%, live fees +$0.20; paper Q net_w +$0.15
    t["now"], px["x"], fees["v"] = NOW + 3600, 2.2e-15, {U.lower(): 3 * 10 ** 17}
    tgt["p"] = {**pQ, "ts": NOW + 3600, "equity": 60.0 + 1.5e16 * 0.2e-15 + 0.15, "u1": 2.2e-15}
    ev = f.report()["eval"]
    assert f.book()["seg"]["ts"] == NOW                                       # anchored once
    assert ev["seg_net_w"] == pytest.approx(0.20) and ev["deviation_usd"] == pytest.approx(0.05)


# ----------------------------------------------------------------------------- C61: paused after a burn

GONE = "eth_call: {'code': 3, 'message': 'execution reverted: Invalid token ID'}"


def _burned_follower(tmp_path, monkeypatch):
    """10-20 00:05Z: the rebalance burned token 100002, its mint failed; inflight + pause stay, the record still names
    the burned token, the book's loose legs hold what came out of it."""
    from lpbot.chain.rpc import RpcError
    f = _follower(tmp_path)
    f.metas = {Q: object()}
    f._save({"pool": Q, "token_id": 100002, "tick_lower": -100, "tick_upper": 100})

    def gone(*a):
        raise RpcError(GONE)
    import lpbot.live.follower as F
    monkeypatch.setattr(F, "position", gone)          # the NPM read itself reverts
    f._pos_tokens = gone
    f._fees_tokens = lambda meta, cur: pytest.fail("no collect() on a burned token")
    f.usd = lambda chain, tok: 1e-18 if tok.lower() == U.lower() else 2e-15
    bk = {**recon.book_open(90.0, U, 1e-18, "bsc"), "loose": {U.lower(): 5 * 10 ** 16, X.lower(): int(44.5e18 / 2000)},
          "gas_usd": 0.15, "basket": {U.lower(): 90 * 10 ** 18}, "value_open": 90.0, "paper_open": None,
          "opened_ts": NOW - 86400,
          "partial": "rebalance failed after 9 broadcast(s) at 1799999800: preflight failed: Transaction too old"}
    f._write("live_book.json", bk)
    (f.dir / "inflight.json").write_text(json.dumps({"action": "rebalance", "ts": NOW - 300}))
    for i, kind in enumerate(("decrease", "collect", "burn", "approve", "swap")):      # all settled before the note
        f.sender.guard.audit({"event": "broadcast", "kind": kind, "bid": f"b{i}", "ts": NOW - 290 + i})
        f.sender.guard.audit({"event": "mined", "bid": f"b{i}", "status": 1, "ts": NOW - 285 + i})
    return f


def test_c61_a_burned_position_reports_the_books_loose_legs(tmp_path, monkeypatch):
    f = _burned_follower(tmp_path, monkeypatch)
    ev = f.report()["eval"]
    assert ev["burned_token"] == 100002 and "incomplete" not in ev and ev["equity"] == pytest.approx(0.05 + 44.5 - 0.15)   # loose less gas
    assert ev["fees_uncollected_usd"] == 0
    assert json.loads((f.dir / "live_status.json").read_text())["eval"]["burned_token"] == 100002


def test_c61_any_other_position_read_error_still_raises(tmp_path, monkeypatch):
    from lpbot.chain.rpc import RpcError
    import lpbot.live.follower as F
    f = _burned_follower(tmp_path, monkeypatch)

    def down(*a):
        raise RpcError("eth_call: timeout")
    f._pos_tokens = down
    monkeypatch.setattr(F, "position", down)
    with pytest.raises(RpcError):
        f.report()


def test_c61r_p2_the_error_text_alone_is_not_a_burn_the_npm_read_must_revert(tmp_path, monkeypatch):
    """Review P2: positions() fine, the price read after it fails with text containing "Invalid token ID"."""
    from lpbot.chain.rpc import RpcError
    import lpbot.live.follower as F
    f = _burned_follower(tmp_path, monkeypatch)
    monkeypatch.setattr(F, "position", lambda *a: object())          # the token exists

    def slot0_fails(*a):
        raise RpcError("eth_call: upstream said: Invalid token ID")
    f._pos_tokens = slot0_fails
    with pytest.raises(RpcError):
        f.report()
    assert not (f.dir / "live_status.json").exists()


def test_c61r_p1_a_mint_since_the_action_or_no_action_marks_the_valuation_incomplete(tmp_path, monkeypatch):
    """Review P1: a replacement minted before a later failure is in no record; loose legs are then not the slot."""
    f = _burned_follower(tmp_path, monkeypatch)
    f.sender.guard.audit({"event": "broadcast", "kind": "mint", "ts": NOW - 600})        # an earlier action's mint
    assert "incomplete" not in f.report()["eval"]
    f.sender.guard.audit({"event": "broadcast", "kind": "mint", "ts": NOW - 100})
    ev = f.report()["eval"]
    assert ev["burned_token"] == 100002 and "a mint was broadcast" in ev["incomplete"]
    (f.dir / "inflight.json").unlink()
    assert "outside a recorded action" in f.report()["eval"]["incomplete"]


def test_c61_a_paused_step_and_a_failing_loop_error_alert_once_each(tmp_path):
    """10-20 00:10Z-02:55Z: 'live_paused' and the report's RpcError alternated in one dedupe slot: 323 alerts."""
    f = _follower(tmp_path)
    (f.dir / "inflight.json").write_text('{"action": "rebalance"}')
    for _ in range(5):
        f.step(armed=True)
        f._say({"action": "error", "why": "RpcError: eth_call: Invalid token ID"}, slot="loop")
    kinds = [json.loads(x)["kind"] for x in (f.dir / "live_alerts.log").read_text().splitlines()]
    assert kinds.count("live_paused") == 1 and kinds.count("live_error") == 2   # the pause's own + the loop error
    f._last_said.pop("loop")                                                    # a healthy loop, then the error again
    f._say({"action": "error", "why": "RpcError: eth_call: Invalid token ID"}, slot="loop")
    assert [json.loads(x)["kind"] for x in (f.dir / "live_alerts.log").read_text().splitlines()].count("live_error") == 3


def test_c61_the_loop_retries_a_failing_report_at_the_next_interval_not_every_loop(tmp_path, monkeypatch):
    import lpbot.live.follower as F
    calls = {"report": 0, "step": 0}

    class Fake:
        _last_said: dict = {}

        def step(self, armed):
            calls["step"] += 1
            if calls["step"] >= 4:
                (tmp_path / "STOP").write_text("")
            return {"action": "paused"}

        def report(self):
            calls["report"] += 1
            raise RuntimeError("Invalid token ID")

        def _say(self, out, slot="step"):
            self._last_said[slot] = out["action"]
    monkeypatch.setattr(F, "build", lambda *a, **k: Fake())
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    assert F.main(["--state", str(tmp_path), "--paper-state", str(tmp_path), "--loop-s", "1", "--report-s", "900"]) == 0
    assert calls["step"] == 4 and calls["report"] == 1


def test_c61r2_p1_a_book_not_updated_after_the_action_is_incomplete(tmp_path, monkeypatch):
    """Re-review P1: the process died after collect / burn: inflight stays, no mint, but _book_partial never ran."""
    f = _burned_follower(tmp_path, monkeypatch)
    assert "incomplete" not in f.report()["eval"]                       # the live 10-20 shape: note at +500 s
    bk = f.book()
    f._write("live_book.json", {**bk, "partial": "rebalance failed after 3 broadcast(s) at 1799999000: x"})
    assert "not updated after the action" in f.report()["eval"]["incomplete"]   # an older action's note
    f._write("live_book.json", {k: v for k, v in bk.items() if k != "partial"})
    assert "not updated after the action" in f.report()["eval"]["incomplete"]
    f._write("live_book.json", {**bk, "partial_ts": NOW - 200})
    assert "incomplete" not in f.report()["eval"]                       # C61 books carry partial_ts


def test_c61r2_p2_the_daily_row_and_alert_carry_the_burn_and_the_warning(tmp_path, monkeypatch):
    f = _burned_follower(tmp_path, monkeypatch)
    f._write("live_book.json", {k: v for k, v in f.book().items() if k != "partial"})
    t = {"now": 1_800_028_800 + 3600}                                   # 17:00Z: the previous day's row is due
    f.clock = lambda: t["now"]
    f._write("inflight.json", {"action": "rebalance", "ts": NOW - 300})
    f.report()
    md = (f.dir / "recon_daily.md").read_text().splitlines()[-1]
    assert "#100002 burned (loose legs only) INCOMPLETE:" in md
    daily = [json.loads(x) for x in (f.dir / "live_alerts.log").read_text().splitlines()
             if json.loads(x)["kind"] == "live_daily"]
    assert len(daily) == 1 and "not updated after the action" in daily[0]["incomplete"]


def test_c61r3_p1_a_tx_settled_after_the_book_update_keeps_the_valuation_incomplete(tmp_path, monkeypatch):
    """Second re-review P1: a swap timed out (paused, book updated), then confirmed later: the book is stale."""
    f = _burned_follower(tmp_path, monkeypatch)
    f.sender.guard.audit({"event": "broadcast", "kind": "swap", "bid": "late", "ts": NOW - 250})
    assert "not settled" in f.report()["eval"]["incomplete"]                    # no receipt yet
    f.sender.guard.audit({"event": "mined", "bid": "late", "status": 1, "ts": NOW - 100})   # after the note (-200)
    assert "not settled" in f.report()["eval"]["incomplete"]


def test_c61r3_p3_a_failing_report_keeps_its_loop_error_deduped_until_a_report_succeeds(tmp_path, monkeypatch):
    import lpbot.live.follower as F
    st = {"t": 10_000.0, "steps": 0, "fail": True, "said": 0}           # wall time: the first loop reports

    class Said(dict):
        def pop(self, k, *d):
            st.setdefault("pops", []).append((st["steps"], k))
            return super().pop(k, *d)

    class Fake:
        _last_said = Said()

        def step(self, armed):
            st["steps"] += 1
            if st["steps"] == 40:
                st["fail"] = False
            if st["steps"] >= 50:
                (tmp_path / "STOP").write_text("")
            return {"action": "paused"}

        def report(self):
            if st["fail"]:
                raise RuntimeError("Invalid token ID")

        def _say(self, out, slot="step"):
            if self._last_said.get(slot) != out["action"]:
                self._last_said[slot] = out["action"]
                st["said"] += 1

    def sleep(s):
        st["t"] += s
    monkeypatch.setattr(F, "build", lambda *a, **k: Fake())
    monkeypatch.setattr(F.time, "sleep", sleep)
    monkeypatch.setattr(F.time, "time", lambda: st["t"])
    F.main(["--state", str(tmp_path), "--paper-state", str(tmp_path), "--loop-s", "60", "--report-s", "900"])
    assert st["said"] == 1                                    # one alert for the failing report over 39 minutes
    assert st["pops"] and min(n for n, _ in st["pops"]) >= 40  # cleared only once a report succeeded


def test_c68_deviation_values_live_at_the_paper_marks_prices():
    """10-20 16:54Z: live priced FXIon via FXIon/USDT 0.29 % below the paper's FXIon/WBNB x WBNB/USDT; with live holding
    ~1.1 FXIon more than its segment basket, that gap read as -$0.11 deviation. The deviation now uses the paper's u0/u1
    for the pool's tokens; equity / net stay on live prices."""
    bk = recon.book_open(90.0, U, 1e-18, "bsc")
    before = {U.lower(): 100 * 10 ** 18, X.lower(): 0}
    after = {U.lower(): 10 * 10 ** 18, X.lower(): 0}
    pos = {U.lower(): 45 * 10 ** 18, X.lower(): int(45e18 / 2000)}
    paper0 = {"pool": P, "ts": 1, "equity": 90.0, "hodl": 90.0, "fees": 1.0, "costs": 0.5, "a0": 45e18, "a1": 2.25e16,
              "u0": 1e-18, "u1": 2e-15}
    bk = recon.book_apply(bk, "open", before, after, 0.0, 100, pos, {U.lower(): 1e-18, X.lower(): 2e-15}, paper0)
    # price fell 10 %: the LP bought X (position now holds more X, less U); paper's book did exactly the same
    pos1 = {U.lower(): 40 * 10 ** 18, X.lower(): int(45e18 / 2000) + int(5e18 / 1800)}
    d_eq = 40 + (2.25e16 + 5e18 / 1800 / 1e3 * 1e3) * 1.8e-15 - 90.0
    paper1 = {**paper0, "ts": 2, "equity": 90.0 + d_eq, "u1": 1.8e-15}
    same_px = {U.lower(): 1e-18, X.lower(): 1.8e-15}
    base = recon.evaluate(bk, pos1, {}, same_px, paper1, (U, X))
    assert base["deviation_usd"] == pytest.approx(0.0, abs=1e-6)
    assert base["deviation_live_px_usd"] == pytest.approx(base["deviation_usd"])
    # live's own price source reads X 0.3 % lower: the old deviation shows the source gap, the new one does not
    gap = {U.lower(): 1e-18, X.lower(): 1.8e-15 * 0.997}
    ev = recon.evaluate(bk, pos1, {}, gap, paper1, (U, X))
    extra_x = (pos1[X.lower()] - pos[X.lower()])
    assert ev["deviation_live_px_usd"] == pytest.approx(-extra_x * 1.8e-15 * 0.003, rel=1e-3)
    assert ev["deviation_usd"] == pytest.approx(0.0, abs=1e-6)
    assert ev["equity"] == pytest.approx(base["equity"] - pos1[X.lower()] * 1.8e-15 * 0.003)   # equity: live prices
    assert recon.evaluate(bk, pos1, {}, gap, paper1)["deviation_usd"] == pytest.approx(ev["deviation_live_px_usd"])


def test_c68_report_passes_the_pools_tokens_so_a_price_source_gap_is_not_deviation(tmp_path):
    from types import SimpleNamespace as NS
    t = {"now": NOW}
    f = _follower(tmp_path)
    f.clock = lambda: t["now"]
    f.metas = {Q: NS(token0=NS(address=U), token1=NS(address=X))}
    pos = {U.lower(): 45 * 10 ** 18, X.lower(): int(45e18 / 2000)}
    fees = {"v": {U.lower(): 10 ** 17}}
    f._pos_tokens = lambda meta, cur: dict(pos)
    f._fees_tokens = lambda meta, cur: dict(fees["v"])
    px = {"x": 2e-15}
    f.usd = lambda chain, tok: 1e-18 if tok.lower() == U.lower() else px["x"]
    pQ = _paper(Q, NOW, 60.0, 3.0, 30e18, 1.5e16, 1e-18, 2e-15)
    bk = {**recon.book_open(90.0, U, 1e-18, "bsc"), "loose": {U.lower(): 5 * 10 ** 16}, "gas_usd": 0.2,
          "basket": {U.lower(): 90 * 10 ** 18}, "value_open": 90.0, "paper_open": pQ, "opened_ts": NOW - 86400}
    f._write("live_book.json", bk)
    f._save({"pool": Q, "token_id": 9, "tick_lower": -100, "tick_upper": 100})
    tgt = {"p": pQ}
    f.target = lambda: {**_t(pool=Q, active=Q), "paper": tgt["p"]}
    f.report()
    # an hour later: X +10 % on the paper's source, live's source reads it 0.3 % lower; live holds 0.0225 X more
    pos[X.lower()] += int(0.0225e18)
    t["now"], px["x"], fees["v"] = NOW + 3600, 2.2e-15 * 0.997, {U.lower(): 3 * 10 ** 17}
    tgt["p"] = {**pQ, "ts": NOW + 3600, "equity": 60.0 + 1.5e16 * 0.2e-15 + 0.15, "u1": 2.2e-15}
    ev = f.report()["eval"]
    gap = (int(45e18 / 2000) + int(0.0225e18)) * 2.2e-15 * 0.003
    assert ev["deviation_live_px_usd"] == pytest.approx(ev["deviation_usd"] - gap, rel=1e-6)
    f.metas = {Q: object()}                                     # no token addresses -> the old reading
    assert f.report()["eval"]["deviation_usd"] == pytest.approx(ev["deviation_live_px_usd"], rel=1e-6)
