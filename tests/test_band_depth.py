"""M4a C4: liquidity_drop measured on the average liquidity within +-band of the price (band_depth) instead of the
single active tick. A wall that migrates a few ticks with the price is not a pull; a real withdrawal still is."""
from __future__ import annotations

import pytest

from lpbot.accounting.tickmap import TickMap, band_depth


def _tm(walls):
    """walls: list of (lower, upper, L) positions -> TickMap with only liquidity_net/gross populated."""
    net, gross = {}, {}
    for lo, hi, L in walls:
        net[lo] = net.get(lo, 0) + L
        net[hi] = net.get(hi, 0) - L
        gross[lo] = gross.get(lo, 0) + L
        gross[hi] = gross.get(hi, 0) + L
    return TickMap(10, {}, gross, net, {}, {})


def _active(walls, tick):
    return sum(L for lo, hi, L in walls if lo <= tick < hi)


def test_band_depth_is_the_average_of_the_liquidity_step_function():
    walls = [(-1000, 1000, 100), (0, 50, 900)]                        # base 100 everywhere, a 900 wall on [0, 50)
    tm = _tm(walls)
    # band [-100, 100]: 200 ticks; wall covers 50 of them -> 100 + 900 * 50/200 = 325
    assert band_depth(tm, 0, _active(walls, 0), 100) == pytest.approx(325.0)
    assert band_depth(tm, 70, _active(walls, 70), 100) == pytest.approx(100 + 900 * 50 / 200)   # wall now below price
    assert band_depth(tm, 0, _active(walls, 0), 0) == _active(walls, 0)                           # legacy: active tick


def test_wall_migration_reads_as_a_dip_in_active_L_but_not_in_band_depth():
    """E5 shape: the price moves 60 ticks off a 50-tick wall; active L falls ~90 %, band depth is unchanged."""
    walls = [(-5000, 5000, 1), (0, 50, 9)]
    tm = _tm(walls)
    a0, a1 = _active(walls, 10), _active(walls, 70)
    assert 1 - a1 / a0 == pytest.approx(0.9)
    d0, d1 = band_depth(tm, 10, a0, 198), band_depth(tm, 70, a1, 198)
    assert d1 == pytest.approx(d0)


def test_real_pull_drops_band_depth():
    walls = [(-5000, 5000, 1), (-400, 400, 9)]
    before = band_depth(_tm(walls), 0, _active(walls, 0), 198)
    pulled = [(-5000, 5000, 1)]
    after = band_depth(_tm(pulled), 0, _active(pulled, 0), 198)
    assert 1 - after / before == pytest.approx(0.9)


# ----------------------------------------------------------------------------- engine positive control
import yaml  # noqa: E402

from lpbot.paper import PaperEngine  # noqa: E402
from test_wp6_paper import DAY, PA, PB, PC, T0, SynthSource, _kw, _synth_cfg  # noqa: E402

WALL = 8 * 10 ** 23                                                   # 4x the synthetic base liquidity


def _band_cfg(tmp_path):
    d = _synth_cfg(tmp_path)
    r = yaml.safe_load(open(d / "risk.yaml"))
    r["kill"]["liquidity_drop"].update(band_pct=0.02, sample_s=120)
    yaml.safe_dump(r, open(d / "risk.yaml", "w"))
    return d


@pytest.mark.parametrize("pull", [True, False])
def test_engine_band_depth_fires_on_a_real_pull_of_long_standing_depth_only(tmp_path, pull):
    extras = [(T0 + 3600, "mint", -100, 100, WALL)]                 # deep +-1 % wall around the price for 2 days ...
    if pull:
        extras.append((T0 + 2 * DAY, "burn", -100, 100, WALL))      # ... then withdrawn (a real pull)
    src = SynthSource(crash_step=None, extras={PB: extras})
    eng = PaperEngine(_band_cfg(tmp_path), src, **_kw())
    assert eng._band_ticks == 198
    eng.run_until(T0 + 3 * DAY)
    ld = [e for e in eng.kill_log if e.trigger == "liquidity_drop" and e.level.value == "exit_slot"]
    if pull:
        assert [e.slot for e in ld] == [PB] and T0 + 2 * DAY < ld[0].ts <= T0 + 2 * DAY + 3600 and ld[0].value > 0.5
    else:
        assert not ld
