"""Unit tests for isolated meme observation category (owner approved 2026-11-10 & 2026-12-02)."""

from __future__ import annotations

import json

import pytest

from lpbot.observe import config as obs_config
from lpbot.observe.selection import Selection
from lpbot.rotation.discovery_history import record_scan, summarize


def _row(chain: str, idx: int, *, samples: int = 25, eff_apr: float = 1.5, sigma: float = 0.08) -> dict:
    pool = f"0x{idx:040x}"
    return {
        "key": f"{chain}:{pool}",
        "chain": chain,
        "pool": pool,
        "name": f"MEME{idx} / WETH 1%",
        "dex": "uni_v3",
        "category": [],
        "eff_apr_method": "capped_legacy_sampled_k5_v1",
        "eff_apr": eff_apr,
        "vol_tvl": 5.0,
        "sigma": sigma,
        "price_width_24h": 0.12,
        "valid_sample_count": samples,
        "wash_score": None,
        "identity_verified": None,
        "identity_suspect": None,
        "invalidated": False,
    }


def _cfg(**overrides) -> dict:
    base = {
        "since": "2026-11-04T00:00:00Z",
        "since_ts": 1000,
        "min_streak": 2,
        "drop_streak": 2,
        "min_valid_samples": 20,
        "max_pools_per_chain": 1,
        "max_pools_total": 2,
        "meme_since": "2026-12-02T00:00:00Z",
        "meme_since_ts": 2000,
        "max_meme_pools_per_chain": 2,
        "max_meme_pools_total": 3,
    }
    base.update(overrides)
    return base


def test_meme_config_validation(tmp_path) -> None:
    (tmp_path / "observation.yaml").write_text(
        'since: "2026-11-04T00:00:00Z"\nmeme_since: "2026-12-02T17:00:00Z"\n'
        "max_meme_pools_per_chain: 3\nmax_meme_pools_total: 6\n"
    )
    cfg = obs_config.load(tmp_path)
    assert cfg["meme_since"] == "2026-12-02T17:00:00Z"
    assert cfg["meme_since_ts"] == 1796230800
    assert obs_config.meme_active(cfg, 1796230800)
    assert not obs_config.meme_active(cfg, 1796230799)

    (tmp_path / "observation.yaml").write_text("max_meme_pools_per_chain: 0\n")
    with pytest.raises(ValueError):
        obs_config.load(tmp_path)


def test_meme_since_gating_and_legacy_compat() -> None:
    sel = Selection(_cfg(meme_since=None, meme_since_ts=None))
    # Legacy schema without "meme" key still works
    assert sel.scan({"schema": 1, "chain": "bsc", "scan_ts": 1500, "success": True, "steady": [_row("bsc", 1)], "wash": []})
    # When meme_since is null, meme rows are ignored completely
    assert sel.scan({"schema": 1, "chain": "bsc", "scan_ts": 2500, "success": True, "steady": [_row("bsc", 1)], "wash": [], "meme": [_row("bsc", 9)]})
    assert sel.meme_pools == {}
    admits = sel.admissions()
    assert len(admits) == 1 and admits[0]["pool"] == _row("bsc", 1)["key"] and "track" not in admits[0]


def test_meme_quota_strictly_isolated_from_default() -> None:
    sel = Selection(_cfg())
    # Pre-since scan ignores meme
    sel.scan({"schema": 1, "chain": "bsc", "scan_ts": 1900, "success": True,
              "steady": [_row("bsc", 1)], "wash": [], "meme": [_row("bsc", 10), _row("bsc", 11), _row("bsc", 12)]})
    assert sel.meme_pools == {}
    # Two post-since scans qualify both default (1 pool, hits max_pools_per_chain=1) and meme (3 qualified, capped at max_meme_pools_per_chain=2)
    for ts in (2000, 2100):
        sel.scan({"schema": 1, "chain": "bsc", "scan_ts": ts, "success": True,
                  "steady": [_row("bsc", 1), _row("bsc", 2)], "wash": [],
                  "meme": [_row("bsc", 10), _row("bsc", 11), _row("bsc", 12)]})
    admits = sel.admissions()
    default_admits = [a for a in admits if a.get("track") != "meme"]
    meme_admits = [a for a in admits if a.get("track") == "meme"]
    assert len(default_admits) == 1
    assert len(meme_admits) == 2
    assert {a["pool"] for a in meme_admits} == {_row("bsc", 10)["key"], _row("bsc", 11)["key"]}

    # Simulate active meme episodes and verify drop retirement works independently
    for a in meme_admits:
        eid = sel.episode_id(a["pool"], a["qualified_ts"])
        sel.episodes[eid] = {"id": eid, "pool": a["pool"], "qualified_ts": a["qualified_ts"], "track": "meme", "retired_ts": None}
    for ts in (2200, 2300):
        sel.scan({"schema": 1, "chain": "bsc", "scan_ts": ts, "success": True,
                  "steady": [_row("bsc", 1)], "wash": [], "meme": [_row("bsc", 10)]})
    rets = sel.retirements()
    assert len(rets) == 1 and rets[0][2] == "dropped"


def test_discovery_history_records_meme_only_when_active(tmp_path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "observation.yaml").write_text('since: "2026-11-04T00:00:00Z"\nmeme_since: "2026-12-02T17:00:00Z"\n')
    out = tmp_path / "out"
    out.mkdir()
    r_meme = {
        "key": f"bsc:0x{99:040x}", "name": "DOGE / WBNB 1%", "dex": "pcs_v3",
        "category": [], "metrics": {"eff_apr": 2.5, "vol_tvl": 4.0, "sigma": 0.12, "price_width_24h": 0.2, "valid_sample_count": 30},
        "wash_score": None,
    }
    # Pre-meme_since: no "meme" key written
    ts1 = 1796230700
    (out / "discovery_bsc.json").write_text(json.dumps({
        "scan_ts": ts1, "history_complete": True, "eff_apr_method": "capped_legacy_sampled_k5_v1",
        "top_steady": [], "top_wash": [], "top_meme": [r_meme],
    }))
    w1 = record_scan(out, {"ts": ts1, "chains": {"bsc": {}}}, cfg_dir=cfg_dir)
    assert len(w1) == 1 and "meme" not in w1[0]

    # Post-meme_since: "meme" key written & summarized
    ts2 = 1796230800
    (out / "discovery_bsc.json").write_text(json.dumps({
        "scan_ts": ts2, "history_complete": True, "eff_apr_method": "capped_legacy_sampled_k5_v1",
        "top_steady": [], "top_wash": [], "top_meme": [r_meme],
    }))
    w2 = record_scan(out, {"ts": ts2, "chains": {"bsc": {}}}, cfg_dir=cfg_dir)
    assert len(w2) == 1 and len(w2[0]["meme"]) == 1
    summary = summarize([w1[0], w2[0]])
    assert any(row["list"] == "meme" and row["appearances"] == 1 for row in summary)


def test_select_top_meme_excludes_stock_major_steady_and_ranks_by_fee_over_var() -> None:
    from lpbot.rotation.discovery import select_top_meme

    rows = [
        {"key": "bsc:0x" + "1" * 40, "steady_eligible": True, "category": ["low_volatility"], "reasons": [],
         "metrics": {"eff_apr": 5.0, "sigma": 0.02, "valid_sample_count": 30, "apr_valid_sample_count": 30}},
        {"key": "bsc:0x" + "2" * 40, "steady_eligible": False, "category": ["tokenized_stock_hint"], "reasons": [],
         "metrics": {"eff_apr": 5.0, "sigma": 0.05, "valid_sample_count": 30, "apr_valid_sample_count": 30}},
        {"key": "bsc:0x" + "3" * 40, "steady_eligible": False, "category": [], "reasons": [],
         "metrics": {"eff_apr": 2.0, "sigma": 0.20, "valid_sample_count": 30, "apr_valid_sample_count": 30}},
        {"key": "bsc:0x" + "4" * 40, "steady_eligible": False, "category": [], "reasons": [],
         "metrics": {"eff_apr": 1.5, "sigma": 0.05, "valid_sample_count": 30, "apr_valid_sample_count": 30}},
        {"key": "bsc:0x" + "5" * 40, "steady_eligible": False, "category": [], "reasons": ["invalid_swap_log"],
         "metrics": {"eff_apr": 9.0, "sigma": 0.05, "valid_sample_count": 30, "apr_valid_sample_count": 30}},
    ]
    top = select_top_meme(rows, top_n=10)
    assert [r["key"] for r in top] == ["bsc:0x" + "4" * 40, "bsc:0x" + "3" * 40]

