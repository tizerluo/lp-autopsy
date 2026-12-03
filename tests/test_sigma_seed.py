"""M4a C39: a newly added pool's sigma seed falls back to the shadow scanner's own ~2 h snapshots when GeckoTerminal's
hourly candles are unavailable (GT TLS-reset from this network 10-18 21:32Z; without a seed the strategy waits 24 h
before the new member gets a position, so it cannot be scored or rotated into)."""
from __future__ import annotations

import json
import math
import random
from types import SimpleNamespace

import pytest

from lpbot.rotation import entry_gate as EG
from lpbot.rotation import onchain_universe as OU
from lpbot.rotation import universe as UV

NOW = 1_792_000_000


def _hist(daily_sigma, step_s=7200, n=15, seed=7, jitter=0):
    """Snapshots {ts, sp} with i.i.d. normal log-price returns of `daily_sigma` per day (sp = sqrt(price) x Q96)."""
    rng, lp, out = random.Random(seed), 0.0, []
    t = NOW - n * step_s
    for _ in range(n):
        t += step_s + (rng.randint(-jitter, jitter) if jitter else 0)
        lp += rng.gauss(0.0, daily_sigma * math.sqrt(step_s / 86400))
        out.append({"ts": t - 1, "sp": int(math.exp(lp / 2) * OU.Q96)})
    return out


def test_snapshot_sigma_recovers_the_daily_sigma_of_a_2h_path():
    est = [OU.sigma_from_snapshots(_hist(0.08, n=24, seed=s), NOW, cap=9) for s in range(200)]
    assert sum(est) / len(est) == pytest.approx(0.08, rel=0.05)


def test_snapshot_sigma_normalises_uneven_spacing():
    """Returns over 1 h and 3 h gaps are both scaled to one hour: the estimate does not depend on the spacing."""
    a = [OU.sigma_from_snapshots(_hist(0.08, step_s=3600, n=40, seed=s), NOW, cap=9) for s in range(200)]
    b = [OU.sigma_from_snapshots(_hist(0.08, step_s=10800, n=14, seed=s), NOW, cap=9) for s in range(200)]
    c = [OU.sigma_from_snapshots(_hist(0.08, n=20, seed=s, jitter=2400), NOW, cap=9, max_age_s=9e9)   # jitter drifts
         for s in range(200)]                                                  # the series end; spacing only here
    for est in (a, b, c):
        assert sum(est) / len(est) == pytest.approx(0.08, rel=0.08)


def test_snapshot_sigma_guards():
    h = _hist(0.08)
    assert OU.sigma_from_snapshots(h[:7], NOW) is None                       # < min_points
    assert OU.sigma_from_snapshots(_hist(0.08, step_s=600, n=20), NOW) is None   # 20 points but a 3 h span
    assert OU.sigma_from_snapshots([], NOW) is None
    assert OU.sigma_from_snapshots(h, NOW, cap=0.01) == 0.01                 # capped like lagged_sigma
    late = [{**x, "ts": x["ts"] + 10 ** 6} for x in h]
    assert OU.sigma_from_snapshots(late, NOW) is None                        # no look-ahead
    assert OU.sigma_from_snapshots(h + [{"ts": NOW - 5, "sp": 0}], NOW) == OU.sigma_from_snapshots(h, NOW)
    flat = [{**x, "sp": OU.Q96} for x in h]
    assert OU.sigma_from_snapshots(flat, NOW) == 0.0


# ----------------------------------------------------------------------------- runner job
def _job(monkeypatch, tmp_path, gt, snaps):
    from lpbot.ops.runner import PaperRunner
    U, E = {"min_tvl_usd": 1e5, "min_vol24_usd": 5e4, "min_tx24": 200, "min_age_d": 1}, {"min_eff_apr": 1.0}
    cands = OU.select_onchain([{"chain": "bsc", "pool": "0xb1", "dex": "pcs_v3", "tradable": True, "fee": 0.0025,
                                "tvl": 3e5, "quote_tvl_usd": 1.5e5, "vol24": 2e6, "tx24": 5000, "age_d": 30.0,
                                "base": "MEME", "quote": "USDT", "eff_apr": 3.0, "dt_h": 24, "name": "MEME / USDT 0.25%",
                                "estimated": True, "base_addr": "0x" + "ee" * 20, "quote_addr": "0x" + "55" * 20,
                                "base_usd": 0.5, "quote_usd": 1.0}], U, E)
    state, ou = tmp_path / "paper_state", tmp_path / "onchain_universe"
    state.mkdir()
    ou.mkdir()
    (ou / "universe_onchain.json").write_text(json.dumps({"ts": NOW - 60, "chains": {"bsc": {"cands": cands,
                                                                                              "measured": 1}}}))
    if snaps is not None:
        (ou / "snapshots_bsc.json").write_text(json.dumps(snaps))
    monkeypatch.setattr(EG, "entry_gate", lambda *a: {"ok": True, "checks": {}})
    monkeypatch.setattr(UV, "sigma_seed", gt)
    targets = {"live_satellite_max_usd": 44.9, "universe": {"entry": {"exit_probe_multiple": 4.0,
                                                                       "eff_probe_multiple": 1.0}}}
    snap = SimpleNamespace(state=SimpleNamespace(ts=NOW, block=1))
    me = SimpleNamespace(ucfg={"source": "onchain", "chains": ["bsc"], "top_n": 6, "slot": "satellite"}, dir=state,
                         ONCHAIN_MAX_AGE_S=PaperRunner.ONCHAIN_MAX_AGE_S, chains_cfg={"bsc": {"dex": "pcs_v3"}},
                         targets_cfg=targets, rpc_factory=lambda ch, use_hyperrpc=False: None,
                         hyper_rpc_factory=lambda ch: None, _gt_candidates=None,
                         snapshotter=SimpleNamespace(pool_meta=lambda rpc, dex, pool: None,
                                                     full_snapshot=lambda rpc, meta: snap))
    me._onchain_candidates = lambda *a: PaperRunner._onchain_candidates(me, *a)
    me._snapshot_sigma = lambda *a: PaperRunner._snapshot_sigma(me, *a)
    out = list(PaperRunner._universe_job(me, set(), 2, NOW))
    return [o["add"] for o in out if "add" in o]


def _gt_down(*a):
    raise RuntimeError("GeckoTerminal GET failed: SSLEOFError")


def test_gt_down_seeds_sigma_from_the_scanner_snapshots(monkeypatch, tmp_path):
    h = _hist(0.08)
    add, = _job(monkeypatch, tmp_path, _gt_down, {"0xb1": {"hist": h}})
    assert add["sigma"] == OU.sigma_from_snapshots(h, NOW) and add["sigma_src"] == "onchain_snapshots"


def test_gt_without_candles_also_falls_back(monkeypatch, tmp_path):
    h = _hist(0.08)
    add, = _job(monkeypatch, tmp_path, lambda *a: None, {"0xb1": {"hist": h}})
    assert add["sigma_src"] == "onchain_snapshots" and add["sigma"] > 0


def test_gt_seed_wins_when_available(monkeypatch, tmp_path):
    add, = _job(monkeypatch, tmp_path, lambda *a: 0.0671, {"0xb1": {"hist": _hist(0.2)}})
    assert add["sigma"] == 0.0671 and add["sigma_src"] == "geckoterminal"


@pytest.mark.parametrize("snaps", [None, {}, {"0xb1": {"hist": _hist(0.08)[:3]}}, {"0xb1": {"hist": [{"ts": 1}]}}])
def test_no_usable_snapshots_leaves_no_seed_and_still_adds(monkeypatch, tmp_path, snaps):
    add, = _job(monkeypatch, tmp_path, _gt_down, snaps)
    assert add["sigma"] is None and add["sigma_src"] is None


# ----------------------------------------------------------------------------- C39 review D / E
def test_stale_history_is_no_seed():
    """A series that stopped 34-36 h ago (inside the 48 h lag window, >= 8 points, >= 12 h span) is not today's
    volatility: the newest snapshot must be within the scanner's freshness limit."""
    h = _hist(0.08, step_s=5400, n=40)                                         # 1.5 h steps over 60 h
    for gap_h in (34, 36):
        old = [{**x, "ts": x["ts"] - gap_h * 3600} for x in h]
        assert len([x for x in old if x["ts"] >= NOW - 48 * 3600]) >= 8
        assert OU.sigma_from_snapshots(old, NOW) is None
    edge = [{**x, "ts": x["ts"] - (3 * 3600 - 1)} for x in h]                  # newest exactly at the limit: a seed
    assert OU.sigma_from_snapshots(edge, NOW) is not None
    assert OU.sigma_from_snapshots(edge, NOW, max_age_s=3600) is None


def test_stale_history_leaves_no_seed_in_the_runner_job(monkeypatch, tmp_path):
    old = [{**x, "ts": x["ts"] - 35 * 3600} for x in _hist(0.08)]
    add, = _job(monkeypatch, tmp_path, _gt_down, {"0xb1": {"hist": old}})
    assert add["sigma"] is None and add["sigma_src"] is None


@pytest.mark.parametrize("bad", [{"sp": float("inf")}, {"sp": float("nan")}, {"ts": float("inf")}, {"ts": float("nan")},
                                 {"sp": "123"}, {"ts": None}, {"sp": True}])
def test_non_finite_or_non_numeric_snapshot_fails_closed(bad):
    h = _hist(0.08)
    h[5] = {**h[5], **bad}
    assert OU.sigma_from_snapshots(h, NOW) is None
    assert OU.sigma_from_snapshots(_hist(0.08), float("nan")) is None


def test_overflowing_returns_fail_closed():
    """Finite sp values whose returns / variance overflow (1e308-scale squares) -> None, never inf / NaN."""
    h = _hist(0.08)
    h[4] = {**h[4], "sp": 1e-300}
    h[6] = {**h[6], "sp": 1e300}
    v = OU.sigma_from_snapshots(h, NOW, cap=float("inf"))
    assert v is None or math.isfinite(v)


def test_json_infinity_from_the_snapshot_file_leaves_no_seed(monkeypatch, tmp_path):
    """json.loads accepts the Infinity literal: a snapshot file carrying one yields no seed (and no NaN downstream)."""
    h = _hist(0.08)
    raw = json.dumps({"0xb1": {"hist": h}}).replace(str(h[3]["sp"]), "Infinity", 1)
    assert "Infinity" in raw
    add, = _job(monkeypatch, tmp_path, _gt_down, json.loads(raw))
    assert add["sigma"] is None and add["sigma_src"] is None
