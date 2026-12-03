"""Tests for observe 50/50 HODL alpha reporting and L_book / L_pool self-dilution cap."""

from __future__ import annotations

from types import SimpleNamespace
import pytest

from lpbot.observe import config as obs_config
from lpbot.observe.process import ObservationProcess
from lpbot.paper.observation import ObservationEngine
from lpbot.v3math import get_amounts_for_liquidity, get_sqrt_ratio_at_tick


def test_observe_config_validates_liq_share_cap(tmp_path) -> None:
    (tmp_path / "observation.yaml").write_text(
        'since: "2026-11-04T00:00:00Z"\nmax_liq_share: 0.05\nliq_share_cap_since: "2026-12-02T16:30:00Z"\n'
    )
    cfg = obs_config.load(tmp_path)
    assert cfg["max_liq_share"] == 0.05
    assert cfg["liq_share_cap_since"] == "2026-12-02T16:30:00Z"
    assert cfg["liq_share_cap_since_ts"] == 1796229000

    (tmp_path / "observation.yaml").write_text("max_liq_share: 1.5\n")
    with pytest.raises(ValueError):
        obs_config.load(tmp_path)


def test_liq_share_cap_usd_respects_since_and_range_width() -> None:
    eng = ObservationEngine.__new__(ObservationEngine)
    eng.max_liq_share = 0.05
    eng.liq_share_cap_since = 2000

    sp = get_sqrt_ratio_at_tick(0)
    pool_liq = 10**22
    ctx = SimpleNamespace(sp=sp, rp=SimpleNamespace(liquidity=pool_liq))
    u = (1e-18, 1e-18)  # both 18-dec tokens at $1

    # Before since: cap disabled (preserves historical replay byte-for-byte)
    assert eng._liq_share_cap_usd(ctx, u, 1999, -10, 10) is None

    # After since: narrow range [-10, 10) gets a much tighter USD cap than wide range [-100, 100)
    cap_narrow = eng._liq_share_cap_usd(ctx, u, 2000, -10, 10)
    cap_wide = eng._liq_share_cap_usd(ctx, u, 2000, -100, 100)
    assert cap_narrow is not None and cap_wide is not None
    assert cap_narrow < cap_wide / 5.0

    # Verify exact math: 5% of exact pool amounts in [-10, 10)
    a0, a1 = get_amounts_for_liquidity(sp, get_sqrt_ratio_at_tick(-10), get_sqrt_ratio_at_tick(10), pool_liq)
    expected = 0.05 * (a0 * u[0] + a1 * u[1])
    assert cap_narrow == pytest.approx(expected, rel=1e-12)


def test_render_includes_50_50_alpha_and_liq_share() -> None:
    payload = {
        "observation_only": True,
        "since": "2026-11-04T00:00:00Z",
        "ts": 1796229000,
        "episodes": [
            {
                "id": "ep1",
                "pool": "bsc:0x6a41179d270446ca0968baba9f5c64acefb91e50",
                "qualified_ts": 1794120000,
                "entered_at": 1794123580,
                "retired_ts": None,
                "data_gap": [],
                "books": [
                    {
                        "arm": "primary",
                        "scale": "usd90",
                        "deposited_usd": 90.0,
                        "pnl_usd": 9.0,
                        "fees_usd": 19.0,
                        "costs_usd": 1.8,
                        "alpha_50_50_pct": 14.85,
                        "liq_share": 0.0052,
                    }
                ],
            }
        ],
    }
    md = ObservationProcess.render(payload)
    assert "50/50 超额 %" in md
    assert "L占比" in md
    assert "+14.85%" in md
    assert "0.52%" in md
