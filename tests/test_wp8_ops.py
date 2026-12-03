"""WP8 tests: paper runner (init/step/status/alerts/resume/report). Offline: a FakeRpc replays the smoke fixture run."""
from __future__ import annotations

import copy
import dataclasses
import json
import time

import pytest
from eth_abi import decode, encode

from lpbot import config, fixtures_io
from lpbot.chain import abi
from lpbot.chain.rpc import Rpc, RpcError
from lpbot.ops import PaperRunner
from lpbot.ops import cli as ops_cli
from lpbot.paper import BookKey

# BSC data are shifted in time so both chains' recordings overlap the engine start (robinhood's last first-snapshot).
SHIFT = {"bsc": 200, "robinhood": 0}
BASE = 1_792_010_000
STEP_TIMES = [BASE + t for t in (1301, 1311, 1321, 1331, 1491, 1501, 1511, 1521)]


class Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeRpc:
    """Read-only offline chain for ONE chain: serves recorded checkpoints (multicall), head and logs for a settable time."""

    def __init__(self, run, chain: str, clock: Clock):
        self.chain, self.clock, self.run = chain, clock, run
        metas = {k: m for k, m in fixtures_io.metas(run).items() if m.chain == chain}
        self.pools = [m.address for m in metas.values()]
        self.logs = {p: copy.deepcopy(fixtures_io.raw_logs(run, chain, p)) for p in self.pools}
        self.cps = {p: [dataclasses.replace(c, ts=c.ts + SHIFT[chain]) for c in fixtures_io.checkpoints(run, chain, p)]
                    for p in self.pools}
        self.fail = 0                     # next N calls raise
        self.calls = 0

    def _maybe_fail(self):
        self.calls += 1
        if self.fail > 0:
            self.fail -= 1
            raise RpcError("injected failure")

    def _idx(self) -> int:
        ref = self.cps[self.pools[0]]
        ok = [i for i, c in enumerate(ref) if c.ts <= self.clock()]
        return ok[-1] if ok else 0

    def head(self) -> int:
        self._maybe_fail()
        return self.cps[self.pools[0]][self._idx()].block

    def get_logs(self, frm, to, address, topics=None, **_):
        self._maybe_fail()
        to = min(to, self.head())
        return [copy.deepcopy(lg) for lg in self.logs[address.lower()] if frm <= int(lg["blockNumber"], 16) <= to]

    def eth_call(self, to, data, block="latest", **_):
        self._maybe_fail()
        assert to == abi.MULTICALL3 and data.startswith(abi.SEL["aggregate3"])      # read-only multicall only
        i = self._idx()
        (calls,) = decode(["(address,bool,bytes)[]"], bytes.fromhex(data[10:]))
        out = []
        for target, _a, cd in calls:
            sel, target = "0x" + cd[:4].hex(), target.lower()
            if target in (abi.MULTICALL3, abi.ARBSYS.lower()):
                cp = self.cps[self.pools[0]][i]
                out.append((True, encode(["uint256"], [cp.ts if sel == abi.SEL["getCurrentBlockTimestamp"] else cp.block])))
                continue
            st = self.cps[target][i]
            if sel == abi.SEL["slot0"]:
                ret = encode(["uint160", "int24", "uint16", "uint16", "uint16", "uint256", "bool"],
                             [st.sqrt_price_x96, st.tick, 0, 0, 0, st.fee_protocol, True])
            elif sel == abi.SEL["liquidity"]:
                ret = encode(["uint256"], [st.liquidity])
            elif sel == abi.SEL["feeGrowthGlobal0X128"]:
                ret = encode(["uint256"], [st.fee_growth_global0_x128])
            elif sel == abi.SEL["feeGrowthGlobal1X128"]:
                ret = encode(["uint256"], [st.fee_growth_global1_x128])
            else:
                raise AssertionError(sel)
            out.append((True, ret))
        return "0x" + encode(["(bool,bytes)[]"], [out]).hex()


class FakeSnapshotter:
    """Serves the FIRST recorded full snapshot of each pool (the replay start), time-shifted like FakeRpc."""

    def __init__(self, run):
        self.metas = fixtures_io.metas(run)
        self.run = run

    def pool_meta(self, rpc, dex, pool):
        return self.metas[f"{rpc.chain}:{pool}"]

    def full_snapshot(self, rpc, meta):
        s = fixtures_io.full_snapshots(self.run, meta.chain, meta.address)[0]
        return dataclasses.replace(s, state=dataclasses.replace(s.state, ts=s.state.ts + SHIFT[meta.chain]))


class FakeGates:
    """Stands in for risk.gates: no network. `paused` = set of token addresses reported as paused."""

    def __init__(self):
        self.paused: set[str] = set()
        self.calls: list[str] = []

    def token_status(self, rpc, token, baseline=None):
        self.calls.append("token_status")
        return {"paused": token.lower() in self.paused, "implementation_changed": False, "changes": []}

    def exit_quote_cost_bps(self, rpc, chains_cfg, meta, amount_in_raw, zero_for_one):
        self.calls.append("exit_quote")
        return 12.5

    def sell_tax_estimate(self, rpc, token, pool, amount_raw):
        self.calls.append("sell_tax")
        return 0.0, "ok"


ENGINE_KW = {"check_every": 60, "mark_every": 30, "kill_every": 30}


@pytest.fixture(scope="module")
def run(smoke_run):
    return smoke_run


def make_runner(run, state_dir, clock, rpcs=None, gates=None, **kw):
    rpcs = rpcs if rpcs is not None else {}

    def factory(chain, use_hyperrpc=False):
        if chain not in rpcs:
            rpcs[chain] = FakeRpc(run, chain, clock)
        return rpcs[chain]
    kw.setdefault("engine_kwargs", ENGINE_KW)
    kw.setdefault("universe_job", lambda exclude, room, now: iter(()))     # never the network scan offline
    kw.setdefault("universe_sync", True)
    r = PaperRunner(state_dir, rpc_factory=factory, clock=clock, snapshotter=FakeSnapshotter(run),
                    gates=gates or FakeGates(), lag_s=0, state_every_s=0, risk_refresh_s=1, status_every_s=0,
                    feed_obs_every_s=20, **kw)
    r.rpcs = rpcs
    return r


def drive(r, clock, times):
    out = []
    for t in times:
        clock.t = t
        out.append(r.step())
    return out


def alerts(d):
    p = d / "alerts.log"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


# ----------------------------------------------------------------------------- init / steps / status
def test_init_pool_set_and_snapshot_files(run, tmp_path):
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    assert set(r.pool_keys) == set(fixtures_io.metas(run))          # slots + backups + consent pool + refs + anchors
    assert "bsc:0x47bc06722295ac316a569eef87ac32faa455f441" in r.pool_keys     # owner_consent_required shadow
    timings = r.init()
    snaps = sorted((tmp_path / "snapshots").glob("*.json"))
    assert len(snaps) == 12 and "chain:bsc" in timings and "chain:robinhood" in timings
    d = json.loads(snaps[0].read_text())
    assert isinstance(d["snapshot"]["state"]["sqrt_price_x96"], int) and d["meta"]["chain"] in ("bsc", "robinhood")
    assert (tmp_path / "lpbot.sqlite").exists()
    # resumable: a second init does not touch existing snapshots
    mt = [p.stat().st_mtime_ns for p in snaps]
    PaperRunner.init(r)
    assert [p.stat().st_mtime_ns for p in snaps] == mt
    r.close()


def test_steps_status_json_has_all_slots(run, tmp_path):
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    r.init()
    res = drive(r, clock, STEP_TIMES[:5])
    assert res[0]["engine_now"] is not None
    st = json.loads((tmp_path / "status.json").read_text())
    assert st["paper_mode"] is True and set(st["slots"]) == {"main", "satellite", "stock"}
    for name, s in st["slots"].items():
        assert s["active_pool"] and s["kill_level"] == "none" and "last_decision" in s and "in_range" in s
        assert s["position"] is not None and s["scales"]["k1000"]["equity"] > 0
        assert s["kill_levels"][s["active_pool"]] == "none"
    assert set(st["portfolio"]) == {"k1000", "dust"} and set(st["feeds"]) == {"bsc", "robinhood"}
    assert st["feeds"]["bsc"]["errors"]["total"] == 0
    for s in st["slots"].values():                     # no switch yet: the slot's equity is its active book's
        assert s["scales"]["k1000"]["slot_equity"] == pytest.approx(s["scales"]["k1000"]["equity"])
        assert all(v["slot_equity"] is None for sc, v in s["scales"].items() if sc != "k1000")   # offset: risk scale only
    md = (tmp_path / "status.md").read_text()
    assert "PAPER MODE" in md and "Feed health" in md
    assert (tmp_path / "journal.jsonl").exists() and r.gates.calls           # risk refresh ran, observations journaled
    assert alerts(tmp_path) == [] or all(a["kind"] != "kill_event" for a in alerts(tmp_path))
    r.close()


def test_kill_path_alert_and_exit_in_status(run, tmp_path):
    clock = Clock(BASE + 1290)
    gates = FakeGates()
    r = make_runner(run, tmp_path, clock, gates=gates)
    r.init()
    drive(r, clock, STEP_TIMES[:3])
    fx = next(t.address for m in r.metas.values() for t in (m.token0, m.token1) if t.symbol == "FXIon")
    gates.paused.add(fx)                                                  # the FXIon token reports paused()
    drive(r, clock, STEP_TIMES[3:])
    kills = [a for a in alerts(tmp_path) if a["kind"] == "kill_event"]
    assert any(a["trigger"] == "token_paused" and a["level"] == "exit_slot" for a in kills)
    st = json.loads((tmp_path / "status.json").read_text())
    assert "exit_slot" in st["slots"]["main"]["kill_levels"].values()
    assert any(a["kind"] == "kill_event" for a in st["recent_alerts"])
    eng = r.engine
    assert eng.kill_exits and all(x["trigger"] == "token_paused" for x in eng.kill_exits)
    n_alerts = len(kills)
    drive(r, clock, [BASE + 1531])
    assert len([a for a in alerts(tmp_path) if a["kind"] == "kill_event"]) >= n_alerts     # never re-emitted twice
    r.close()


class DustQuoteGates(FakeGates):
    """QuoterV2 per-swap bp of a dust amount (1 wei NVDA -> amountOut 0 -> 10000bp), as seen live 2026-10-15 03:03Z."""

    def exit_quote_cost_bps(self, rpc, chains_cfg, meta, amount_in_raw, zero_for_one):
        self.calls.append("exit_quote")
        return 10000.0


def test_exit_cost_is_scaled_to_whole_holdings(run, tmp_path):
    """M4a amendment A1: the gate returns bp of the swapped amount; the rule (M2-design §5.2, Ledger.exit_cost_bps)
    is bp of the WHOLE holdings -> the runner injects gate_bp x risky USD share, never the raw per-swap value."""
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock, gates=DustQuoteGates())
    r.init()
    drive(r, clock, STEP_TIMES[:2])
    seen: dict = {}
    inject = r._inject
    r._inject = lambda pk, **f: (seen.__setitem__(pk, f.get("exit_cost_bps")), inject(pk, **f))[1]
    eng = r.engine
    shares = {pk: r._risky_share(pk, *eng.u_pair(pk, eng.now)) for pk in eng.slot_pools}
    r.refresh_risk()
    assert seen and all(v is not None for v in seen.values())
    for pk, v in seen.items():
        assert 0.0 <= shares[pk] <= 1.0
        assert v == pytest.approx(10000.0 * shares[pk])
    assert any(0.0 < s < 1.0 for s in shares.values())                   # in-range books hold both legs
    r.close()


@pytest.mark.parametrize("restart_at", [2, 5])
def test_resume_is_deterministic_and_never_realerts(run, tmp_path, restart_at):
    times = STEP_TIMES
    gates_a, gates_b = FakeGates(), FakeGates()

    def scenario(d, restart_at, gates):
        clock = Clock(BASE + 1290)
        rpcs: dict = {}
        r = make_runner(run, d, clock, rpcs=rpcs, gates=gates)
        r.init()
        for i, t in enumerate(times):
            if i == 3:
                fxion = next(t_.address for m in r.metas.values() for t_ in (m.token0, m.token1) if t_.symbol == "FXIon")
                gates.paused.add(fxion)
            if restart_at is not None and i == restart_at:
                r.close()
                r = make_runner(run, d, clock, rpcs=rpcs, gates=gates)      # fresh process: engine rebuilt from disk
                assert r.engine is None
            clock.t = t
            r.step()
        fp = copy.deepcopy(r.engine.fingerprint())
        now = r.engine.now
        r.close()
        return fp, now

    fp_a, now_a = scenario(tmp_path / "a", None, gates_a)
    fp_b, now_b = scenario(tmp_path / "b", restart_at, gates_b)         # 2 = before the pause is injected, 5 = after the exit
    assert now_a == now_b
    assert fp_a["ledger"] and fp_a["kill"]
    assert fp_a == fp_b
    ka = [(a["trigger"], a["pool"], a["engine_ts"]) for a in alerts(tmp_path / "a") if a["kind"] == "kill_event"]
    kb = [(a["trigger"], a["pool"], a["engine_ts"]) for a in alerts(tmp_path / "b") if a["kind"] == "kill_event"]
    assert ka and ka == kb                                                # no duplicate alerts after the restart
    # offline rebuild (what `report` does) lands on the same engine
    r = make_runner(run, tmp_path / "b", Clock(0))
    r._open()
    assert r.build_engine().fingerprint() == fp_a
    r.close()


# ----------------------------------------------------------------------------- RPC errors
def test_rpc_errors_are_counted_not_fatal_and_burst_alerts(run, tmp_path):
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock, burst_n=3)
    r.init()
    drive(r, clock, STEP_TIMES[:2])
    for rpc in r.rpcs.values():
        rpc.fail = 10 ** 6                                                # chain down
    drive(r, clock, STEP_TIMES[2:5])                                      # must not raise
    st = r.state["errors"]
    assert st["bsc"]["total"] > 0 and st["robinhood"]["total"] > 0 and st["bsc"]["consecutive"] > 0
    assert any(a["kind"] == "rpc_error_burst" for a in alerts(tmp_path))
    assert st["bsc"]["last"].endswith(": invalid") and "injected failure" not in st["bsc"]["last"]
    assert "injected failure" in st["robinhood"]["last"]
    for rpc in r.rpcs.values():
        rpc.fail = 0
    # backoff: the next poll is delayed, so recover with a later clock
    drive(r, clock, [BASE + 1500, BASE + 1600])
    assert r.state["errors"]["bsc"]["consecutive"] == 0
    assert json.loads((tmp_path / "status.json").read_text())["feeds"]["bsc"]["errors"]["total"] == st["bsc"]["total"]
    r.close()


def test_feed_stale_alert(run, tmp_path):
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    r.init()
    drive(r, clock, STEP_TIMES[:2])
    for rpc in r.rpcs.values():
        rpc.fail = 10 ** 6
    drive(r, clock, [BASE + 1311 + 700])
    assert any(a["kind"] == "feed_stale" for a in alerts(tmp_path))
    r.close()


# ----------------------------------------------------------------------------- report / cli
def test_report_renders_pa1_pa2(run, tmp_path, capsys):
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    r.init()
    drive(r, clock, STEP_TIMES[:5])
    p = r.write_weekly()
    r.close()
    md = p.read_text()
    assert "PA1" in md and "PA2" in md and p.with_suffix(".json").exists()
    assert json.loads(p.with_suffix(".json").read_text())["pa1"]["scales"]
    rc = ops_cli.main(["--state-dir", str(tmp_path), "report"])                # offline rebuild, no network
    out = capsys.readouterr().out
    assert rc == 0 and "PA1" in out and "PA2" in out
    assert ops_cli.main(["--state-dir", str(tmp_path), "status"]) == 0
    assert "PAPER MODE" in capsys.readouterr().out


def test_weekly_report_written_on_monday_boundary(run, tmp_path):
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    r.init()
    drive(r, clock, STEP_TIMES[:5])
    eng = r.engine
    r.state["last_weekly_ws"] = None
    # pretend the engine sits in the following week -> the finished (partial) week is written exactly once
    eng.now += 8 * 86400
    files = r._weekly_check()
    assert len(files) == 1 and files[0].exists() and files[0].parent.name == "weekly"
    assert r._weekly_check() == []
    r.close()


def test_no_secrets_or_sending_in_ops_package():
    import pathlib
    src = "".join(p.read_text() for p in pathlib.Path(__file__).parents[1].joinpath("src/lpbot/ops").glob("*.py"))
    for bad in ("sendRawTransaction", "eth_sendTransaction", "signer", "private_key"):
        assert bad not in src


# ----------------------------------------------------------------------------- online smoke
@pytest.mark.online
def test_online_init_and_two_steps(tmp_path):
    t0 = time.time()
    r = PaperRunner(tmp_path, lag_s=0, status_every_s=0, risk_refresh_s=10 ** 9, engine_kwargs={"check_every": 300})
    timings = r.init()
    t_init = time.time() - t0
    print(f"\nONLINE init {t_init:.1f}s per chain:", {k: v for k, v in timings.items() if k.startswith("chain:")})
    steps = []
    for _ in range(2):
        t1 = time.time()
        res = r.step()
        steps.append(time.time() - t1)
        time.sleep(3)
    print("ONLINE step times:", [round(x, 1) for x in steps], "engine_now:", res["engine_now"])
    st = json.loads((tmp_path / "status.json").read_text())
    assert set(st["feeds"]) == {"bsc", "robinhood"}
    assert st["feeds"]["bsc"]["errors"]["total"] == 0 or st["feeds"]["bsc"]["polls"] >= 1
    assert len(list((tmp_path / "snapshots").glob("*.json"))) == 12
    if st.get("engine"):
        assert set(st["slots"]) == {"main", "satellite", "stock"}
    r.close()


# ----------------------------------------------------------------------------- rotation universe (addendum v2)
WALLET = "robinhood:0x9501a20bedb8bea0798fe5d4c411f5e270965d49"


def _universe_cfg(tmp_path):
    import shutil

    import yaml
    d = tmp_path / "cfg"
    shutil.copytree(config.CONFIG_DIR, d)
    t = yaml.safe_load(open(d / "targets.yaml"))
    t["slots"]["satellite"]["backups"] = [b for b in t["slots"]["satellite"]["backups"] if b != WALLET]
    t["universe"].update(scan_every_s=0)
    yaml.safe_dump(t, open(d / "targets.yaml", "w"))
    return d


def test_universe_add_is_journaled_activated_after_feed_catchup_and_replayed(run, tmp_path):
    cfg = _universe_cfg(tmp_path)
    calls = []

    def job(exclude, room, now):
        calls.append((set(exclude), room))
        if len(calls) > 1:
            return
        snap = FakeSnapshotter(run)
        meta = snap.metas[WALLET]
        yield {"rejects": {"robinhood:0x" + "12" * 20: now}}
        yield {"add": {"key": WALLET, "slot": "satellite", "meta": meta, "snap": snap.full_snapshot(None, meta),
                       "sigma": 0.08, "risky": meta.token0.address.lower(), "baseline": {"impl": None}, "name": "WALLET"}}
        yield {"summary": {"rows": 1, "candidates": 2, "gated": 2, "added": 1}}

    clock = Clock(BASE + 1290)
    d = tmp_path / "state"
    r = make_runner(run, d, clock, cfg_dir=cfg, universe_job=job)
    assert WALLET not in r.pool_keys
    r.init()
    drive(r, clock, STEP_TIMES)
    eng = r.engine
    assert WALLET in eng.members["satellite"] and eng.dynamic_pools and calls[0][1] == 12
    assert WALLET in calls[1][0]                                              # tracked pools are never re-scanned
    kinds = [a["kind"] for a in alerts(d)]
    assert {"universe_register", "pool_added", "universe_scan"} <= set(kinds)
    rec = [j for j in r._journal() if j.get("kind") == "add_pool"]
    assert len(rec) == 1 and rec[0]["pool"] == WALLET and rec[0]["sigma"] == 0.08
    assert eng.ledger.books[BookKey("satellite", WALLET, "primary", "k1000")].state == "open"
    assert eng.replay_health()[WALLET]["unmatched"] == 0
    assert "robinhood:0x" + "12" * 20 in r.state["universe_rejects"]
    st = r.write_status()
    rot = st["rotation"]["satellite"]
    assert WALLET in rot["pools"] and rot["pools"][WALLET]["chain"] == "robinhood" and "robinhood" in rot["best_net_by_chain"]
    assert set(rot["best_net_w_by_chain"]) == set(rot["best_net_by_chain"]) and "net_w" in rot["pools"][WALLET]
    assert "## Rotation: satellite" in (d / "status.md").read_text() and "| net_w % |" in (d / "status.md").read_text()
    fp = copy.deepcopy(eng.fingerprint())
    r.close()
    r2 = make_runner(run, d, Clock(0), cfg_dir=cfg, universe_job=job)        # rebuild from disk replays the add
    r2._open()
    assert WALLET in r2.pool_keys and r2._baseline("robinhood", rec[0]["risky"]) == {"impl": None}
    assert r2.build_engine().fingerprint() == fp
    r2.close()


def _retire_runner(run, tmp_path, second):
    """max_dynamic 1, keep_room 1, min_age 0: the first scan adds WALLET; the second yields `second(meta, snap)`."""
    import yaml
    cfg = _universe_cfg(tmp_path)
    t = yaml.safe_load(open(cfg / "targets.yaml"))
    t["universe"].update(max_dynamic=1, retire={"keep_room": 1, "min_age_h": 0, "window_h": 1})
    yaml.safe_dump(t, open(cfg / "targets.yaml", "w"))
    calls = []

    def job(exclude, room, now):
        calls.append((set(exclude), room))
        snap = FakeSnapshotter(run)
        meta = snap.metas[WALLET]
        if len(calls) == 1:
            yield {"add": {"key": WALLET, "slot": "satellite", "meta": meta, "snap": snap.full_snapshot(None, meta),
                           "sigma": 0.08, "risky": meta.token0.address.lower(), "baseline": None, "name": "WALLET"}}
        elif len(calls) == 2:
            yield from second(meta, snap)
    d = tmp_path / "state"
    return cfg, d, job, calls


OTHER_POOL = "robinhood:0x" + "34" * 20


def test_universe_retires_worst_stale_dynamic_pool_only_when_a_candidate_needs_the_place(run, tmp_path):
    """M4a C6 / C87: with the dynamic cap reached, a scan still gets a place (the retirable WALLET); WALLET is retired
    (journaled retire_pool) only when a gated candidate takes the place; a rebuild from disk replays add + retire."""
    def second(meta, snap):
        m2 = dataclasses.replace(meta, address=OTHER_POOL.split(":")[1])
        yield {"add": {"key": OTHER_POOL, "slot": "satellite", "meta": m2, "snap": snap.full_snapshot(None, meta),
                       "sigma": 0.08, "risky": meta.token0.address.lower(), "baseline": None, "name": "OTHER"}}
    cfg, d, job, calls = _retire_runner(run, tmp_path, second)
    clock = Clock(BASE + 1290)
    r = make_runner(run, d, clock, cfg_dir=cfg, universe_job=job)
    r.init()
    drive(r, clock, STEP_TIMES)
    eng = r.engine
    j = r._journal()
    kinds = [x.get("kind") for x in j]
    assert kinds.index("add_pool") < kinds.index("retire_pool")
    assert eng.retired and WALLET in eng.retired and WALLET not in eng.members["satellite"]
    assert WALLET in r.pool_keys and WALLET not in r._live_keys()            # snapshot kept, no longer polled
    assert calls[0][1] == 1 and calls[1][1] == 1 and WALLET in calls[1][0]   # a place via the retirable; never re-added
    assert OTHER_POOL in r._awaiting or OTHER_POOL in eng.pool_slot          # the candidate took the place
    ret = [a for a in alerts(d) if a["kind"] == "pool_retired"]
    assert len(ret) == 1 and ret[0]["pool"] == WALLET
    st = r.write_status()
    assert st["rotation"]["satellite"]["retired"] == [WALLET] and WALLET not in st["rotation"]["satellite"]["pools"]
    fp = copy.deepcopy(eng.fingerprint())
    r.close()
    r2 = make_runner(run, d, Clock(0), cfg_dir=cfg, universe_job=job)
    r2._open()
    assert r2._retired == {WALLET}
    assert r2.build_engine().fingerprint() == fp
    r2.close()


def test_c87_a_scan_that_gates_nothing_retires_nothing_and_a_full_universe_says_so(run, tmp_path):
    def second(meta, snap):
        yield {"rejects": {"robinhood:0x" + "56" * 20: 0.0}}
        yield {"summary": {"rows": 1, "candidates": 1, "gated": 1, "added": 0}}
    cfg, d, job, calls = _retire_runner(run, tmp_path, second)
    clock = Clock(BASE + 1290)
    r = make_runner(run, d, clock, cfg_dir=cfg, universe_job=job)
    r.init()
    drive(r, clock, STEP_TIMES)
    eng = r.engine
    assert len(calls) >= 2 and calls[1][1] == 1                              # the scan ran with the retirable's place
    assert not eng.retired and WALLET in eng.members["satellite"]            # ... and nothing was retired for it
    assert not [x for x in r._journal() if x.get("kind") == "retire_pool"]
    # no free place and nothing retirable (min_age not met) -> the skipped scan is an alert, not silence
    r.ucfg = {**r.ucfg, "retire": {**r.ucfg["retire"], "min_age_h": 10 ** 6}}
    r.state["last_universe_wall"] = 0.0
    n = len(calls)
    r._universe_tick(clock.t)
    full = [a for a in alerts(d) if a["kind"] == "universe_full"]
    assert len(calls) == n and full and full[-1]["live"] == 1 and full[-1]["max_dynamic"] == 1
    r.close()


def test_universe_job_falls_back_to_dexscreener_and_reports_the_source(run, tmp_path, monkeypatch):
    """M4a C7: GeckoTerminal failing (TLS EOF since 10-15 ~17:00Z) -> DexScreener seeds = saved GT seeds + tracked
    pool tokens + DexScreener attention tokens (quote tokens dropped); the summary / universe.json name the source.
    A GeckoTerminal success saves its risky tokens as future seeds."""
    from lpbot.ops.runner import PaperRunner
    from lpbot.rotation import universe as UV
    d = tmp_path / "state"
    r = make_runner(run, d, Clock(BASE + 1290))
    r.init()
    r._open()
    r.ucfg = {**r.ucfg, "source": "geckoterminal"}      # this test is the GT / DS path; the shipped config is onchain (C53)
    ch = r.chains_cfg
    gt_rows = []
    for n in ("robinhood", "bsc"):
        gt_rows += UV.parse_pools(json.load(open(config.FIXTURES_DIR / "gt" / f"gt_{n}_1.json")), n, 1_792_000_000)
    # 1) GeckoTerminal serves -> seeds saved
    monkeypatch.setattr(UV, "scan", lambda chains, pages, now: gt_rows)
    out = list(PaperRunner._universe_job(r, set(), 0, 1_792_000_000))
    assert out[-1]["summary"]["source"] == "geckoterminal" and out[-1]["summary"]["gt_error"] is None
    saved = r._load_seeds()
    assert saved["bsc"] == UV.seed_tokens_from_rows(gt_rows, ch)["bsc"]
    # 2) GeckoTerminal down -> DexScreener
    def boom(*a, **k):
        raise RuntimeError("GeckoTerminal GET failed: SSLEOFError")
    monkeypatch.setattr(UV, "scan", boom)
    monkeypatch.setattr(UV, "ds_attention_tokens", lambda chains: {"robinhood": {"0x" + "ab" * 20}})
    seen = {}

    def fake_scan_ds(chains, seeds, ucfg, now, fee_fn):
        seen.update(seeds=seeds, fee_fn=fee_fn)
        rows = [dict(x, fee=0.01) for x in gt_rows if x["chain"] == "robinhood"]
        return [dict(x, src="dexscreener", estimated=True) for x in rows]
    monkeypatch.setattr(UV, "scan_ds", fake_scan_ds)
    out = list(PaperRunner._universe_job(r, set(), 0, 1_792_000_100))
    sm = out[-1]["summary"]
    assert sm["source"] == "dexscreener" and "SSLEOFError" in sm["gt_error"] and sm["rows"] > 0
    sd = seen["seeds"]
    quotes = {a.lower() for c in ch.values() for a in [c["wrapped_native"], *c["stables"]]}
    tracked = {m.token0.address.lower() for m in r.metas.values()} | {m.token1.address.lower() for m in r.metas.values()}
    assert "0x" + "ab" * 20 in sd["robinhood"] and saved["robinhood"] <= sd["robinhood"]
    assert (tracked - quotes) <= set().union(*sd.values()) and not (set().union(*sd.values()) & quotes)
    uj = json.loads((d / "universe.json").read_text())
    assert uj["source"] == "dexscreener" and "SSLEOFError" in uj["gt_error"]
    r.close()


def test_stale_alert_cursors_are_clamped_after_a_rebuild(run, tmp_path):
    """A rebuild that replays a shorter history (changed rules) must not swallow the next real alerts."""
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    r.init()
    drive(r, clock, STEP_TIMES[:3])
    r.state["kill_alerted"], r.state["switch_alerted"] = 99, 99
    r._save_state()
    r.close()
    r2 = make_runner(run, tmp_path, clock)
    drive(r2, clock, STEP_TIMES[3:4])
    assert r2.state["kill_alerted"] == len(r2.engine.kill_log)
    assert r2.state["switch_alerted"] == len(r2.engine.slot_active_history)
    r2.close()


def test_c66_status_slot_equity_is_continuous_across_a_switch(run, tmp_path):
    # E14: the "equity" column is the active pool's own shadow book, so it jumped $973 -> $1044 when the satellite moved to
    # a pool added later; slot_equity (book + the engine's switch offset) carries on, less the switch cost
    clock = Clock(BASE + 1290)
    r = make_runner(run, tmp_path, clock)
    r.init()
    drive(r, clock, STEP_TIMES[:5])
    eng = r.engine
    before = r.write_status()["slots"]["satellite"]["scales"]["k1000"]
    new = next(p for p in eng.members["satellite"] if p != eng._active["satellite"]
               and eng._book("satellite", p, "primary", eng.risk_scale) is not None)
    eng.switch_slot("satellite", new, eng.now, "owner")
    after = r.write_status()["slots"]["satellite"]
    cost = eng.slot_active_history[-1]["costs"][eng.risk_scale]
    assert after["active_pool"] == new and cost > 0
    assert after["scales"]["k1000"]["slot_equity"] == pytest.approx(before["slot_equity"] - cost, abs=1e-6)
    assert after["scales"]["k1000"]["equity"] != pytest.approx(after["scales"]["k1000"]["slot_equity"])
    assert "| slot equity | pool book equity |" in (tmp_path / "status.md").read_text()
    r.close()
