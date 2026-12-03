"""WP4 strategy tests (offline)."""
import math
import random

import pytest

from lpbot import config, fixtures_io
from lpbot.strategy import (arm_config, decide, half_width_of, is_check_time, lagged_sigma, sigma_floor, snap_range)
from lpbot.strategy.m1_replay import hourly_series, pool_meta_from_m1, schedule_on_m1, tick_from_sp
from lpbot.types import Action, PoolMeta, Position, TokenMeta

CFG = config.load("strategy")
PRIM = arm_config(CFG, "primary")
DAY = 86400
T0 = 1_790_000_000 // DAY * DAY   # a UTC midnight

STEMS = {"T1": "bsc_0x8768c8969e", "T2": "robinhood_0xa70fc67c9f", "WALLET": "robinhood_0x9501a20bed",
         "T3": "robinhood_0xc3c9f01714"}
REF_REMINTS = {"T1": 0, "T2": 1, "WALLET": 2, "T3": 1}


def meta(spacing=50):
    t = TokenMeta("0x" + "0" * 40, "A", 18)
    return PoolMeta("bsc", "0x" + "1" * 40, "pcs_v3", t, t, 2500, spacing, 0)


def pos(lo, hi):
    return Position("s", "p", lo, hi, 1, 0, 0, 0, 0)


def hourly_const(now, n=48, step=0.001):
    """n hourly points ending an hour before now, alternating +/-step -> known sigma."""
    out, p = [], 0.0
    for i in range(n):
        p += step if i % 2 else -step
        out.append((now - (n - i) * 3600, p))
    return out


# ------------------------------------------------------------------ 1. no look-ahead
@pytest.mark.parametrize("stem", ["bsc_0x8768c8969e", "robinhood_0xa70fc67c9f"])
def test_no_lookahead_property(stem):
    a, m, _ = fixtures_io.m1_pool(stem)
    ts, sp = a["ts"], a["sp"]
    pm = pool_meta_from_m1(a, m)
    full = hourly_series(ts, sp)
    rng = random.Random(7)
    for _ in range(300):
        now = int(rng.uniform(ts[0] + 3600, ts[-1]))
        i = int((ts <= now).sum()) - 1
        tick = tick_from_sp(sp[i])
        p = rng.choice([None, pos(tick - 3 * pm.tick_spacing * rng.randint(0, 5) - 100,
                                  tick + 3 * pm.tick_spacing * rng.randint(0, 5) + 100)])
        d_full = decide(now, pm, tick, p, full, PRIM)
        d_trunc_list = decide(now, pm, tick, p, [h for h in full if h[0] <= now], PRIM)
        d_trunc_data = decide(now, pm, tick, p, hourly_series(ts, sp, upto_ts=now), PRIM)
        assert d_full == d_trunc_list == d_trunc_data
        # future garbage must not matter
        poisoned = [h for h in full if h[0] < now] + [(now + 3600 * j, 99.0) for j in range(1, 30)]
        assert lagged_sigma(poisoned, now) == lagged_sigma(full, now)


# ------------------------------------------------------------------ 2. snapping
@pytest.mark.parametrize("tick,w,s,exp", [
    (-35412, 0.0147, 50, (-35550, -35200)),   # half_ticks=146 -> n=3; floor -35450, ceil -35400
    (1000, 0.0147, 50, (850, 1150)),            # tick on multiple: symmetric
    (-1000, 0.0147, 50, (-1150, -850)),
    (-1, 0.0001, 10, (-20, 10)),                # min one spacing; floor -10, ceil 0
    (5, 0.02, 200, (-200, 400)),                # half_ticks=198 -> n=1
    (-5, 0.02, 200, (-400, 200)),
    (-101234, 0.1, 200, (-102400, -100200)),    # half_ticks=954 -> n=5 ; floor -101400, ceil -101200
])
def test_snap_exact(tick, w, s, exp):
    if tick == -35412:
        # recompute expectation from the definition to avoid hand arithmetic slips
        n = max(1, math.ceil(math.ceil(math.log(1 + w) / math.log(1.0001)) / s))
        exp = ((tick // s) * s - n * s, -((-tick) // s) * s + n * s)
    assert snap_range(tick, w, s) == exp


def test_snap_properties():
    rng = random.Random(1)
    for _ in range(2000):
        s = rng.choice([10, 50, 60, 200])
        tick = rng.randint(-200000, 200000)
        w = rng.uniform(1e-4, 0.25)
        lo, hi = snap_range(tick, w, s)
        assert lo % s == 0 and hi % s == 0
        assert lo < tick < hi or lo <= tick <= hi
        assert hi - lo >= 2 * s
        assert (hi - tick) - (tick - lo) in range(-s, s + 1)       # asymmetry <= 1 spacing
        assert (tick - lo) >= math.log1p(w) / math.log(1.0001) - 1e-6  # covers the requested width on the low side
        assert (hi - tick) >= math.log1p(w) / math.log(1.0001) - 1e-6


def test_snap_w_at_floor_is_one_spacing():
    for s in (10, 50, 60, 200):
        w = sigma_floor(s)
        assert snap_range(0, w, s) == (-s, s)


def test_snap_w_at_floor_nonmultiple():
    # tick 7, s=10: floor 0, ceil 10, n=1 -> (-10, 20)
    assert snap_range(7, sigma_floor(10), 10) == (-10, 20)


def test_half_width_of():
    assert half_width_of(-100, 100) == pytest.approx(1.0001 ** 100 - 1)


# ------------------------------------------------------------------ 3. lazy rule, sigma
def _dec(tick, p, now=T0, step=0.001, cfg=PRIM, spacing=50):
    return decide(now, meta(spacing), tick, p, hourly_const(now, step=step), cfg)


def test_sigma_value_cap_floor():
    now = T0
    h = hourly_const(now, step=0.001)
    # returns alternate: first is +0.001 then -0.001 ... (47 returns): std ~0.002/2*... computed independently
    rets = [h[i + 1][1] - h[i][1] for i in range(47)]
    mu = sum(rets) / 47
    exp = math.sqrt(sum((r - mu) ** 2 for r in rets) / 47) * math.sqrt(24)
    assert lagged_sigma(h, now) == pytest.approx(exp)
    assert lagged_sigma(hourly_const(now, step=0.5), now) == 0.25          # cap
    assert lagged_sigma(hourly_const(now, step=0.5), now, cap=0.9) > 0.25
    # floor applied in decide: flat price -> half-width of exactly one spacing
    flat = [(now - (48 - i) * 3600, 1.0) for i in range(48)]
    d = decide(now, meta(50), 1000, None, flat, PRIM)
    assert d.sigma_daily == pytest.approx(sigma_floor(50))
    assert (d.tick_lower, d.tick_upper) == (950, 1050)
    assert d.action is Action.OPEN


def test_sigma_window_strictness():
    now = T0
    h = hourly_const(now, 60)
    base = lagged_sigma(h, now)
    assert lagged_sigma(h + [(now, 123.0), (now + 3600, -5.0)], now) == base          # ts == now excluded
    old = [(now - 48 * 3600 - 3600 * (i + 1), 77.0 * i) for i in range(20)]
    assert lagged_sigma(h + old, now) == base                                          # older than lag excluded
    assert lagged_sigma(list(reversed(h)), now) == base                                # order-insensitive


def test_insufficient_samples():
    now = T0
    h = hourly_const(now, 23)
    assert lagged_sigma(h, now) is None
    assert lagged_sigma(h, now, fallback=0.03) == 0.03
    assert lagged_sigma(h, now, fallback=0.9) == 0.25
    assert lagged_sigma(hourly_const(now, 24), now) is not None
    # decide: no fallback + position -> HOLD with reason; no position -> HOLD (cannot open); with fallback -> OPEN
    d = decide(now, meta(), 0, pos(-100, 100), h, PRIM)
    assert d.action is Action.HOLD and d.reason and (d.tick_lower, d.tick_upper) == (-100, 100)
    d = decide(now, meta(), 0, None, h, PRIM)
    assert d.action is Action.HOLD and d.tick_lower is None and "insufficient" in d.reason
    d = decide(now, meta(), 0, None, h, {**PRIM, "fallback_sigma": 0.03})
    assert d.action is Action.OPEN and d.sigma_daily == 0.03


def test_no_position_opens():
    d = _dec(-35412, None)
    assert d.action is Action.OPEN and d.tick_lower % 50 == 0 and d.tick_upper % 50 == 0
    assert d.tick_lower < -35412 < d.tick_upper and d.half_width > 0


def test_lazy_boundaries():
    p = pos(-1000, 1000)                      # centre 0, half 1000, lazy 0.5 -> hold iff |tick| <= 500
    assert _dec(0, p).action is Action.HOLD
    assert _dec(500, p).action is Action.HOLD
    assert _dec(-500, p).action is Action.HOLD
    assert _dec(501, p).action is Action.REMINT
    assert _dec(-501, p).action is Action.REMINT
    hold = _dec(300, p)
    assert (hold.tick_lower, hold.tick_upper) == (-1000, 1000)
    rem = _dec(501, p)
    assert rem.tick_lower < 501 < rem.tick_upper and rem.tick_lower != -1000
    # asymmetric (odd) bounds
    q = pos(-1000, 1100)                      # centre 50, half 1050 -> |tick-50| <= 525
    assert _dec(575, q).action is Action.HOLD and _dec(576, q).action is Action.REMINT


def test_out_of_range_and_edges():
    p = pos(-1000, 1000)
    assert _dec(1000, p).action is Action.REMINT      # upper bound exclusive
    assert _dec(5000, p).action is Action.REMINT
    assert _dec(-1001, p).action is Action.REMINT
    assert _dec(-1000, p).action is Action.REMINT     # inside but beyond lazy threshold
    big = pos(-1000, 1000)
    assert _dec(999, big, cfg={**PRIM, "lazy_frac": 1.0}).action is Action.HOLD   # lazy 1.0 holds to the edge
    assert _dec(1000, big, cfg={**PRIM, "lazy_frac": 1.0}).action is Action.REMINT


def test_strict_arm_and_arms():
    strict = arm_config(CFG, "strict")
    assert strict["lazy_frac"] is None and strict["k"] == 1.0
    assert _dec(0, pos(-1000, 1000), cfg=strict).action is Action.REMINT
    assert _dec(0, None, cfg=strict).action is Action.OPEN
    assert arm_config(CFG, "k2")["k"] == 2.0 and arm_config(CFG, "k0.5")["k"] == 0.5
    assert arm_config(CFG, "k2")["lazy_frac"] == 0.5
    assert arm_config(CFG, "primary")["k"] == 1.0
    with pytest.raises(KeyError):
        arm_config(CFG, "nope")
    # whole-yaml cfg accepted by decide
    assert decide(T0, meta(), 0, None, hourly_const(T0), CFG).action is Action.OPEN
    # k scales the range
    w1, w2 = _dec(0, None, step=0.01), _dec(0, None, step=0.01, cfg=arm_config(CFG, "k2"))
    assert w2.tick_upper - w2.tick_lower > w1.tick_upper - w1.tick_lower


# ------------------------------------------------------------------ 4. is_check_time
def test_check_time_once_per_day():
    rng = random.Random(3)
    last, fired = None, []
    t = T0 - 5 * DAY + 123
    while t < T0 + 10 * DAY:
        if is_check_time(int(t), last):
            fired.append(int(t))
            last = int(t)
        t += rng.choice([1, 17, 300, 3600, 5000, 20000])
    days = [(f // DAY) for f in fired]
    assert len(days) == len(set(days))                  # at most once per UTC day
    assert days == list(range(days[0], days[0] + len(days)))   # and none missed
    for f in fired[1:]:
        assert f % DAY < 20000                           # fires right after 00:00 given the call spacing


def test_check_time_basic_and_gap():
    assert is_check_time(T0 + 5, None)
    assert not is_check_time(T0 + 3600, T0 + 5)
    assert not is_check_time(T0 + DAY - 1, T0 + 5)
    assert is_check_time(T0 + DAY, T0 + 5)
    assert is_check_time(T0 + DAY + 1, T0 + DAY - 10)   # last call before midnight
    # gap of 3 days: next call fires once, then not again
    last = T0 + 100
    now = T0 + 4 * DAY + 7000
    assert is_check_time(now, last)
    assert not is_check_time(now + 10, now)
    # exact boundary counts
    assert is_check_time(T0 + DAY, T0 + DAY - 1)
    # custom check time
    assert is_check_time(T0 + 5 * 3600, T0 + 4 * 3600, "04:30")
    assert not is_check_time(T0 + 5 * 3600, T0 + 4 * 3600 + 1800 + 1, "04:30")


# ------------------------------------------------------------------ 5. M1 replay
@pytest.mark.parametrize("key", list(STEMS))
def test_m1_replay(key, capsys):
    a, m, _ = fixtures_io.m1_pool(STEMS[key])
    res = schedule_on_m1(a, m, CFG)
    acts = [d.action for _, d in res]
    n_re = acts.count(Action.REMINT)
    sig = [round(d.sigma_daily, 4) for _, d in res]
    with capsys.disabled():
        print(f"\n[M1 replay] {key:6s} {STEMS[key]}: checks={len(res)} reminted={n_re} (ref {REF_REMINTS[key]}) "
              f"sigma_daily={sig} actions={[x.value for x in acts]}")
    assert len(res) == 5
    assert acts[0] is Action.OPEN and Action.OPEN not in acts[1:]
    assert abs(n_re - REF_REMINTS[key]) <= 2
    pm = pool_meta_from_m1(a, m)
    for t, d in res:
        assert t % DAY == 0
        assert d.tick_lower % pm.tick_spacing == 0 and d.tick_upper % pm.tick_spacing == 0
        assert d.sigma_daily <= 0.25
    # causality of the schedule: truncating the arrays at the last check time reproduces the same decisions
    last_t = res[-1][0]
    t_after = a["ts"][a["ts"] > last_t][0]
    cut = {k: v[a["ts"] <= t_after] for k, v in a.items()}
    assert [(t, d) for t, d in schedule_on_m1(cut, m, CFG)] == res


def test_m1_meta_takes_fee_and_spacing_from_the_pool_not_a_tier_table():
    """M4a C28 (owner): no 'standard tier' table. The M1 cache carries the pool's on-chain fee / tickSpacing (sidecar
    read with eth_call); a non-standard tier works; a cache without them is refused rather than guessed."""
    a, m, _ = fixtures_io.m1_pool(STEMS[next(iter(STEMS))])
    assert m["tick_spacing"] > 0 and pool_meta_from_m1(a, m).tick_spacing == m["tick_spacing"]
    odd = pool_meta_from_m1(a, {**m, "fee_pips": 50000, "tick_spacing": 1000})
    assert (odd.fee, odd.tick_spacing) == (50000, 1000)
    with pytest.raises(ValueError):
        pool_meta_from_m1(a, {k: v for k, v in m.items() if k != "tick_spacing"})
    assert pool_meta_from_m1(a, {**m, "fee_pips": 0}).fee == 0              # a 0 tier is a value, not "missing"
    with pytest.raises(ValueError):
        pool_meta_from_m1(a, {k: v for k, v in m.items() if k != "fee_pips"})


def test_m1_sidecar_is_identity_checked_and_authoritative():
    """C28 review: the on-chain sidecar must be for the same pool (full address), maps fee -> fee_pips, and wins over
    conflicting cached values; a missing entry leaves no spacing (refused downstream), a foreign entry is an error."""
    meta = {"pool": "0xAbC" + "0" * 37, "fee_pips": 2500, "tick_spacing": 60}
    side = {"pool": "0xabc" + "0" * 37, "fee": 10000, "tick_spacing": 200}
    got = fixtures_io.apply_onchain_sidecar(meta, side)
    assert (got["fee_pips"], got["tick_spacing"]) == (10000, 200)              # conflicting cache values lose
    assert "tick_spacing" not in fixtures_io.apply_onchain_sidecar(meta, None)   # missing entry: nothing guessed
    with pytest.raises(ValueError):
        fixtures_io.apply_onchain_sidecar(meta, {**side, "pool": "0x" + "11" * 20})
    for stem in STEMS.values():                                                  # every recorded fixture maps cleanly
        _, m, _ = fixtures_io.m1_pool(stem)
        assert m["tick_spacing"] > 0 and m["fee_pips"] > 0


def test_slot_primary_override_applies_to_the_primary_arm_of_that_slot_only():
    """M4a C17: strategy.yaml `slot_primary: {satellite: {lazy_frac: 1.0}}` -> the satellite's primary arm holds to the
    range edge; main's primary and every shadow arm keep their own lazy_frac."""
    from types import SimpleNamespace
    from lpbot.paper.engine import PaperEngine
    from lpbot.paper.engine import _utc_ts
    eng = SimpleNamespace(_arm_cfg={a: arm_config(CFG, a) for a in ("primary", "strict", "k2")},
                          _slot_primary={"satellite": (_utc_ts("2026-10-17T01:30:00Z"), {"lazy_frac": 1.0})},
                          sigma_fallback={"p": 0.05})
    t1 = _utc_ts("2026-10-18T00:00:00Z")
    rc = lambda s, a, t=t1: PaperEngine.range_cfg(eng, s, a, "p", t)          # noqa: E731
    # effective only from `since`: a restart's causal replay keeps the earlier decisions
    assert rc("satellite", "primary", _utc_ts("2026-10-17T00:00:00Z"))["lazy_frac"] == 0.5
    import datetime as _dt
    assert _utc_ts(_dt.datetime(2026, 10, 17, 1, 30)) == _utc_ts("2026-10-17T01:30:00+00:00")   # YAML naive = UTC
    assert rc("satellite", "primary")["lazy_frac"] == 1.0 and rc("satellite", "primary")["fallback_sigma"] == 0.05
    assert rc("main", "primary")["lazy_frac"] == 0.5
    assert rc("satellite", "strict")["lazy_frac"] is None and rc("satellite", "k2")["lazy_frac"] == 0.5
    big = pos(-1000, 1000)
    assert _dec(999, big, cfg=rc("satellite", "primary")).action is Action.HOLD
    assert _dec(999, big, cfg=rc("main", "primary")).action is Action.REMINT
