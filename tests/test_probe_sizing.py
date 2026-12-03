"""M4a C35 (review of ba0813c): the capital-derived probe sizes reach every call path - the runner's entry-gate job and
the shadow scanner (run -> scan_cfg -> onchain_rows -> measured_apr) - for a small and a large book separately; a config
that cannot size them is an error of the scan, never 24 h rejects of the pools."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from lpbot.rotation import entry_gate as EG
from lpbot.rotation import onchain_scan as OS
from lpbot.rotation import onchain_universe as OU

SMALL, LARGE = 44.9, 100_000.0


def _targets(capital, **entry):
    return {"live_satellite_max_usd": capital, "live_allocation_usd": {"main": 90},
            "universe": {"slot": "satellite", "chains": ["bsc"], "entry": {
                "min_eff_apr": 1.0, "exit_probe_multiple": 4.0, "eff_probe_multiple": 1.0, **entry}}}


# ----------------------------------------------------------------------------- shadow scanner
def _scanner_probe(monkeypatch, tmp_path, targets) -> tuple[dict, list]:
    """run() with the config loader and scan_chain stubbed: scan_chain feeds the cfg it got into the REAL onchain_rows
    (one pool), whose measured_apr call is spied. Returns (the saved universe_onchain.json, probe_usd values seen)."""
    now = 1_792_000_000
    p, t0, t1 = "0x" + "aa" * 20, "0x" + "ee" * 20, "0x" + "55" * 20
    h1 = {"ts": now, "sp": OU.Q96, "tick": 0, "liq": 10 ** 20, "fg0": 0, "fg1": 0, "qbal": 10 ** 24, "spacing": 50}
    seen = []

    def spy(prev, cur, u0, u1, probe_usd, half_width, *a, **k):
        seen.append(probe_usd)
        return {"lp_fees_usd_day": 5e4, "eff_apr": 4.0, "eff_apr_raw": 4.0, "in_range": 1.0, "dt_h": 24.0}

    def scan_chain(ch, out, chains_cfg, tg, cfg, now_, gt_scan=None, *, deferred=None):
        rows = OU.onchain_rows(ch, {p: [t0, t1, 2500, 1, now - 30 * 86400, "pcs_v3", True]},
                               {p: [{**h1, "ts": now - 86400}, h1]},
                               {t0: {"symbol": "MEME", "decimals": 18}, t1: {"symbol": "USDT", "decimals": 18}},
                               {p: 10 ** 6}, 1.0, {t1: 1e-18}, now, cfg)
        return {"chain": ch, "measured": len(rows)}
    monkeypatch.setattr(OU, "measured_apr", spy)
    monkeypatch.setattr(OS, "scan_chain", scan_chain)
    monkeypatch.setattr(OS.config, "load", lambda name: {"chains": {"bsc": {}}, "targets": targets}[name])
    OS.run(tmp_path, ["bsc"], gt=False, now=now)
    return json.loads((tmp_path / "universe_onchain.json").read_text()), seen


def test_scanner_measures_eff_apr_at_the_small_book_probe(monkeypatch, tmp_path):
    res, seen = _scanner_probe(monkeypatch, tmp_path, _targets(SMALL))
    assert seen == [pytest.approx(44.9)] and res["chains"]["bsc"] == {"chain": "bsc", "measured": 1}


def test_scanner_measures_eff_apr_at_the_large_book_probe(monkeypatch, tmp_path):
    res, seen = _scanner_probe(monkeypatch, tmp_path, _targets(LARGE))
    assert seen == [pytest.approx(100_000.0)] and res["chains"]["bsc"] == {"chain": "bsc", "measured": 1}


def test_scanner_probe_follows_the_multiple_and_never_a_default(monkeypatch, tmp_path):
    assert "probe_usd" not in OU.DEFAULTS                                         # no stale constant to fall back to
    _, seen = _scanner_probe(monkeypatch, tmp_path, _targets(SMALL, eff_probe_multiple=2.0))
    assert seen == [pytest.approx(89.8)]


@pytest.mark.parametrize("bad", [{"capital": 0}, {"capital": float("nan")}, {"eff_probe_multiple": None},
                                 {"eff_probe_usd": 1000}])
def test_scanner_records_an_unsizeable_config_per_chain_instead_of_crashing(monkeypatch, tmp_path, bad):
    """The output is still written, with the error on every chain, so the runner's onchain source falls back to GT."""
    cap = bad.pop("capital", SMALL)
    res, seen = _scanner_probe(monkeypatch, tmp_path, _targets(cap, **bad))
    assert seen == [] and res["chains"]["bsc"]["error"].startswith("entry probe sizing:")
    assert (tmp_path / "history.jsonl").read_text().count("entry probe sizing") == 1


# ----------------------------------------------------------------------------- runner entry-gate job
def _runner_job(monkeypatch, tmp_path, targets):
    from lpbot.ops.runner import PaperRunner
    U, E = {"min_tvl_usd": 1e5, "min_vol24_usd": 5e4, "min_tx24": 200, "min_age_d": 1}, {"min_eff_apr": 1.0}
    cands = OU.select_onchain([{"chain": "bsc", "pool": "0xb1", "dex": "pcs_v3", "tradable": True, "fee": 0.0025,
                                "tvl": 3e5, "quote_tvl_usd": 1.5e5, "vol24": 2e6, "tx24": 5000, "age_d": 30.0,
                                "base": "MEME", "quote": "USDT", "eff_apr": 3.0, "dt_h": 24, "name": "MEME / USDT 0.25%",
                                "estimated": True, "base_addr": "0x" + "ee" * 20, "quote_addr": "0x" + "55" * 20,
                                "base_usd": 0.5, "quote_usd": 1.0}], U, E)
    state = tmp_path / "paper_state"
    state.mkdir()
    (tmp_path / "onchain_universe").mkdir()
    now = 1_792_000_000
    (tmp_path / "onchain_universe" / "universe_onchain.json").write_text(
        json.dumps({"ts": now - 60, "chains": {"bsc": {"cands": cands, "measured": 1}}}))
    probes = []
    monkeypatch.setattr(EG, "entry_gate", lambda rpc, h, cc, tc, c, meta, e, cache: probes.append(
        (e["exit_probe_usd"], e["eff_probe_usd"])) or {"ok": False, "checks": {"exit": ["FAIL", "x"]}})
    me = SimpleNamespace(ucfg={"source": "onchain", "chains": ["bsc"], "top_n": 6, "slot": "satellite"}, dir=state,
                         ONCHAIN_MAX_AGE_S=PaperRunner.ONCHAIN_MAX_AGE_S, chains_cfg={"bsc": {"dex": "pcs_v3"}},
                         targets_cfg=targets, rpc_factory=lambda ch, use_hyperrpc=False: None,
                         hyper_rpc_factory=lambda ch: None, _gt_candidates=None,
                         snapshotter=SimpleNamespace(pool_meta=lambda rpc, dex, pool: None))
    me._onchain_candidates = lambda *a: PaperRunner._onchain_candidates(me, *a)
    return list(PaperRunner._universe_job(me, set(), 2, now)), probes


def test_runner_gates_the_small_book_with_its_probes(monkeypatch, tmp_path):
    out, probes = _runner_job(monkeypatch, tmp_path, _targets(SMALL))
    assert probes == [(pytest.approx(179.6), pytest.approx(44.9))] and out[0] == {"rejects": {"bsc:0xb1": 1_792_000_000}}


def test_runner_gates_the_large_book_with_its_probes(monkeypatch, tmp_path):
    out, probes = _runner_job(monkeypatch, tmp_path, _targets(LARGE))
    assert probes == [(pytest.approx(400_000.0), pytest.approx(100_000.0))]


@pytest.mark.parametrize("bad", [{"capital": 0}, {"capital": float("inf")}, {"exit_probe_multiple": float("nan")},
                                 {"exit_probe_usd": 350}])
def test_runner_unsizeable_config_is_a_scan_error_not_pool_rejects(monkeypatch, tmp_path, bad):
    cap = bad.pop("capital", SMALL)
    out, probes = _runner_job(monkeypatch, tmp_path, _targets(cap, **bad))
    assert probes == [] and len(out) == 1 and out[0]["error"].startswith("entry probe sizing:")
    assert not any("rejects" in o for o in out)
