"""PAYBACK-FIX: causal, bounded occupied-time fallback and activation parity."""
from copy import deepcopy
from dataclasses import replace

import pytest
import yaml

from lpbot.paper import PaperEngine
from lpbot.paper.management import BookTrail, HOUR
from test_c100_mint_exit_cap import POOL, T0, iso
from test_p1_management import managed_engine, move, primary


def trail_from(points, lookback=168 * HOUR):
    trail = BookTrail()
    for ts, mode, fees in points:
        trail.observe(ts, mode, lookback)
        trail.sample(ts, fees, lookback)
    return trail


def test_fallback_selects_recent_occupied_time_across_segments_and_exact_fee_steps():
    trail = trail_from([(0, "in", 0), (HOUR, "in", 4), (2 * HOUR, "out", 6),
                        (4 * HOUR, "in", 6), (5 * HOUR, "in", 16), (6 * HOUR, "out", 18),
                        (30 * HOUR, "out", 18)])
    assert trail.statistics(30 * HOUR, 24 * HOUR, 18) == (0, 0)
    # Newest three occupied hours: (1h,2h] and (4h,6h], with the gap carrying no time.
    assert trail.in_range_statistics(30 * HOUR, 3 * HOUR, 168 * HOUR) == (14, 3 * HOUR)
    # The 5h fee step is excluded when it falls exactly on the selected left boundary.
    assert trail.in_range_statistics(30 * HOUR, HOUR, 168 * HOUR) == (2, HOUR)
    # A boundary inside the step must not manufacture a prorated fraction of its USD fees.
    assert trail.in_range_statistics(30 * HOUR, HOUR / 2, 168 * HOUR) == (2, HOUR / 2)


def test_fallback_open_segment_and_future_fee_steps_are_causal():
    trail = trail_from([(0, "in", 0), (100, "in", 2), (200, "out", 7),
                        (300, "in", 7), (400, "in", 12)])
    assert trail.in_range_statistics(350, 100, 500) == (5, 100)
    assert trail.in_range_statistics(400, 150, 500) == (10, 150)


def test_fallback_open_segment_respects_query_lookback_even_with_wider_retention():
    trail = trail_from([(0, "in", 0), (100 * HOUR, "in", 10), (200 * HOUR, "in", 20)])
    assert trail.changed == 0 and not trail.segments
    assert list(trail.fees) == [(0, 0), (100 * HOUR, 10), (200 * HOUR, 20)]
    # Retained history and the unclosed segment exceed this query's 12h cap.
    # Include the whole 200h accrual step; do not stretch its occupancy to 24h.
    assert trail.in_range_statistics(200 * HOUR, 24 * HOUR, 12 * HOUR) == (10, 12 * HOUR)


def test_fallback_hard_lookback_and_bounded_retention_keep_one_fee_baseline():
    trail = BookTrail()
    for ts in range(0, 1001, 10):
        trail.observe(ts, "in" if ts % 20 == 0 else "out", 100)
        trail.sample(ts, ts, 100)
    assert all(end > 900 for _, end, _ in trail.segments)
    assert trail.fees[0] == (900, 900) and trail.fees[1][0] > 900
    assert len(trail.segments) <= 10 and len(trail.fees) <= 11
    # All retained fees lie in a 100s window; only 50 of those seconds were occupied.
    assert trail.in_range_statistics(1000, 1000, 100) == (100, 50)
    # Old occupancy cannot revive a sample beyond the maximum lookback.
    empty = trail_from([(0, "in", 0), (HOUR, "out", 10), (170 * HOUR, "out", 10)])
    assert empty.in_range_statistics(170 * HOUR, 24 * HOUR, 168 * HOUR) == (0, 0)


def fallback_engine(tmp_path, *, since=T0, remint=None, arms=("primary",), scales=None):
    return managed_engine(tmp_path, arms=arms, scales=scales, rules={
        "remint_fallback_since": None if since is None else iso(since),
        "remint": {"oor_wait_s": 0, "payback_max_h": 24, **(remint or {})},
    })


def old_fee_history(eng):
    eng.run_until(T0)
    for book in eng.ledger.books.values():
        book.fees_usd = 10
    move(eng, 1000, T0 + HOUR)


@pytest.mark.parametrize("seconds,window", [(0, "in_range_fallback"), (3599, "in_range_fallback"), (3600, "wall")])
def test_wall_occupancy_threshold_is_strict_and_fallback_uses_older_history(tmp_path, seconds, window):
    eng = fallback_engine(tmp_path)
    old_fee_history(eng)
    book = primary(eng)
    # At 30h the old hour has expired from the wall window. Return only long enough
    # to supply the exact threshold sample, then trigger an actual management remint.
    if seconds:
        move(eng, 0, T0 + 29 * HOUR - seconds)
        book.fees_usd += 10
        move(eng, 1000, T0 + 29 * HOUR)
    eng._management.check_slot("main", T0 + 30 * HOUR)
    row = eng.decisions[-1]
    assert row["trigger"] == "management_remint" and book.n_remint == 1
    estimate = row["payback"]
    assert estimate["window"] == window
    expected = seconds if window == "wall" else seconds + HOUR
    assert estimate["in_range_seconds"] == expected
    assert estimate["fee_per_hour"] == pytest.approx((10 if window == "wall" else book.fees_usd) * HOUR / expected)


def test_fallback_without_any_occupancy_keeps_payback_unknown_and_refuses(tmp_path):
    eng = fallback_engine(tmp_path)
    eng.run_until(T0)
    book = primary(eng)
    move(eng, 1000, T0)
    eng._management.check_slot("main", T0 + 30 * HOUR)
    assert not book.n_remint
    estimate = eng.decisions[-1]["payback"]
    assert estimate["window"] == "in_range_fallback" and estimate["in_range_seconds"] == 0
    assert estimate["fee_per_hour"] is None and estimate["hours"] is None


def test_fallback_after_lookback_expiry_refuses_even_with_old_fees(tmp_path):
    eng = fallback_engine(tmp_path)
    old_fee_history(eng)
    eng._management.check_slot("main", T0 + 170 * HOUR)
    assert primary(eng).n_remint == 0
    estimate = eng.decisions[-1]["payback"]
    assert estimate["window"] == "in_range_fallback" and estimate["in_range_seconds"] == 0
    assert estimate["hours"] is None


def test_activation_is_inclusive_and_reuses_passively_collected_history(tmp_path):
    at = T0 + 30 * HOUR
    eng = fallback_engine(tmp_path, since=at)
    old_fee_history(eng)
    book = primary(eng)
    eng._management.check_slot("main", at - 1)
    assert book.n_remint == 0
    before = eng.decisions[-1]["payback"]
    assert before["hours"] is None and "window" not in before and "in_range_seconds" not in before
    eng._management.check_slot("main", at)
    assert book.n_remint == 1
    after = eng.decisions[-1]["payback"]
    assert after["window"] == "in_range_fallback" and after["in_range_seconds"] == HOUR
    assert after["fee_per_hour"] == 10 and after["hours"] <= 24


def test_null_and_future_activation_preserve_full_legacy_fingerprint_and_diagnostics(tmp_path):
    plain = fallback_engine(tmp_path / "plain", since=None)
    future = fallback_engine(tmp_path / "future", since=T0 + 200 * HOUR)
    for eng in (plain, future):
        old_fee_history(eng)
        eng.run_until(T0 + 30 * HOUR)
    assert future.fingerprint() == plain.fingerprint()
    assert future.management_stats == plain.management_stats
    assert not plain._management.fallback_trails
    assert primary(future).key in future._management.fallback_trails
    assert not future._management.trails[primary(future).key].segments
    assert future._management.fallback_trails[primary(future).key].segments


def test_fallback_applies_to_both_managed_slots_arms_and_scales(tmp_path):
    seed = fallback_engine(tmp_path / "seed", arms=("primary", "strict"), scales={"dust": 90, "k1000": 1000})
    satellite = "bsc:0x" + "bb" * 20
    metas = {POOL: seed.source.pool, satellite: replace(seed.source.pool, address=satellite.split(":")[1])}
    seed.source.pools = lambda: list(metas)
    seed.source.meta = lambda pool: metas[pool]
    targets = deepcopy(seed.targets_cfg)
    targets["slots"]["main"]["cap_share"] = .5
    targets["slots"]["satellite"] = {"class": "meme", "cap_share": .5, "active": satellite, "backups": []}
    (seed.cfg_dir / "targets.yaml").write_text(yaml.safe_dump(targets))
    eng = PaperEngine(seed.cfg_dir, seed.source, arms=("primary", "strict"), scales={"dust": 90, "k1000": 1000},
                      sigma_fallback={pool: .01 for pool in metas}, apply_static_caps=False)
    eng.ledger.slippage_cap_bps = 1000
    eng.run_until(T0)
    for book in eng.ledger.books.values():
        book.fees_usd = 10
    for pool in metas:
        move(eng, 1000, T0 + HOUR, pool)
    for slot in ("main", "satellite"):
        eng._management.check_slot(slot, T0 + 30 * HOUR)
    rows = [row for row in eng.decisions if row["trigger"] == "management_remint"]
    assert len(rows) == 8
    assert {row["key"][0] for row in rows} == {"main", "satellite"}
    assert all(row["payback"]["window"] == "in_range_fallback" and row["payback"]["in_range_seconds"] == HOUR for row in rows)
    assert all(book.n_remint == 1 for book in eng.ledger.books.values())


def test_wide_no_payback_gate_stays_none_after_fallback_activation(tmp_path):
    from test_wide_shadow import engine, price, wide_books

    eng = engine(tmp_path)
    manager = eng._management
    manager.fallback_since["main"] = T0
    manager.config["main"]["remint"].update(payback_max_h=24)
    eng.run_until(T0)
    price(eng, 1500, T0 + HOUR)
    manager.check_slot("main", T0 + 26 * HOUR)
    rows = [row for row in eng.decisions if row["key"][2] in ("k6", "k10") and row["trigger"] == "management_remint"]
    assert len(rows) == 4 and all(row["payback"] is None for row in rows)
    assert all(book.n_remint == 1 for book in wide_books(eng))
    assert not any(key.arm in ("k6", "k10") for key in manager.fallback_trails)


def test_actual_swap_fee_history_and_incremental_replay_match(tmp_path):
    from test_rotation import _cfg, _src, PA, PB, T0 as start

    cfg = _cfg(tmp_path)
    strategy = yaml.safe_load((cfg / "strategy.yaml").read_text())
    strategy["management"] = {"since": iso(start), "remint_fallback_since": iso(start),
                              "remint": {"oor_wait_s": 0, "payback_max_h": 24}}
    (cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy))

    def new():
        return PaperEngine(cfg, _src(), scales={"k1000": 1000}, arms=["primary"], kill_every=HOUR,
                           sigma_fallback={PA: .007, PB: .007})

    whole, split = new(), new()
    whole.run_until(start + 36 * HOUR)
    split.run_until(start + 18 * HOUR)
    split.run_until(start + 36 * HOUR)
    assert whole.fingerprint() == split.fingerprint()
    assert whole.management_stats == split.management_stats
    for key, book in whole.ledger.books.items():
        trail = whole._management.fallback_trails[key]
        assert len(trail.fees) > 1 and trail.fees[-1][1] == book.fees_usd > 0
        fees, seconds = trail.in_range_statistics(whole.now, 24 * HOUR, 168 * HOUR)
        assert fees > 0 and 0 < seconds <= 24 * HOUR
    assert all(not ctx.rp.n_unmatched for ctx in whole.ctx.values())


def retirement_engine(tmp_path, fallback_since):
    from test_rotation import _cfg, _src, PA, PD, T0 as start, DAY

    cfg = _cfg(tmp_path, backups=(), rot={"enabled": False})
    strategy = yaml.safe_load((cfg / "strategy.yaml").read_text())
    strategy["management"] = {"since": iso(start), "remint_fallback_since": fallback_since}
    (cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy))
    chains = yaml.safe_load((cfg / "chains.yaml").read_text())
    chains["bsc"]["usd_ref_pool"] = PA.split(":")[1]
    (cfg / "chains.yaml").write_text(yaml.safe_dump(chains))
    return PaperEngine(cfg, _src(pd_start=start + DAY - HOUR), scales={"k1000": 1000, "dust": 50},
                       arms=["primary", "strict"], kill_every=HOUR,
                       sigma_fallback={PA: .007, PD: .007})


@pytest.mark.parametrize("delayed", [False, True])
def test_retired_dynamic_pool_releases_fallback_history_and_reference_events_cannot_recreate(tmp_path, monkeypatch, delayed):
    from lpbot.ops import PaperRunner
    from test_rotation import PA, PD, T0 as start, DAY

    since = iso(start + 12 * DAY if delayed else start)
    whole = retirement_engine(tmp_path / "whole", since)
    rebuilt = retirement_engine(tmp_path / "rebuilt", since)
    engines = [whole, rebuilt]
    if delayed:
        # Future activation must leave every legacy economic/control field and target unchanged.
        engines.append(retirement_engine(tmp_path / "legacy", None))

    def target(eng):
        runner = object.__new__(PaperRunner)
        runner.engine, runner.clock = eng, lambda: eng.now
        return runner.live_target()

    final = []
    for index, eng in enumerate(engines):
        manager = eng._management
        eng.run_until(start + DAY)
        assert eng.add_pool(PD, "satellite", eng.now, sigma_seed=.007)
        if index == 1:
            eng.run_until(start + DAY + 6 * HOUR)
        eng.run_until(start + 2 * DAY)
        keys = {key for key in eng.ledger.books if key.pool == PD}
        assert len(keys) == 4 and all(eng.ledger.books[key].fees_usd > 0 for key in keys)
        if manager.fallback_since["satellite"] is not None:
            assert all(len(manager.fallback_trails[key].fees) > 1 for key in keys)
        assert not eng.retire_pool(PA, eng.now)  # Failed retirement must preserve active history.
        active_keys = {key for key in manager.fallback_trails if key.pool == PA}
        assert eng.retire_pool(PD, eng.now)
        assert keys.isdisjoint(manager.fallback_trails)
        assert active_keys <= manager.fallback_trails.keys()
        # Retiring the new archive must leave the existing management and ledger lifecycle intact.
        assert keys <= manager.trails.keys() and keys <= manager.episodes.keys()
        assert all(eng.ledger.books[key].position is None for key in keys)
        assert PD in manager.by_pool and PD not in eng.tracked and PD not in eng.members["satellite"]
        assert not eng.add_pool(PD, "satellite", eng.now)
        before_books = {key: deepcopy(eng.ledger.books[key]) for key in keys}
        observed = []
        original = manager.observe

        def observe(book, ctx, ts, prices=None, *, sample=False):
            if book.key.pool == PD:
                observed.append((ts, sample))
            return original(book, ctx, ts, prices, sample=sample)

        with monkeypatch.context() as patch:
            patch.setattr(manager, "observe", observe)
            if index == 1:
                eng.run_until(start + 6 * DAY)
            eng.run_until(start + 11 * DAY)  # Nine days after retirement, beyond the seven-day lookback.
        assert observed and all(not sample for _, sample in observed)  # Actual reference-pool event path.
        assert max(ts for ts, _ in observed) > start + 9 * DAY
        assert keys.isdisjoint(manager.fallback_trails)
        assert keys <= manager.trails.keys() and keys <= manager.episodes.keys()
        assert all(eng.ledger.books[key] == before_books[key] for key in keys)
        assert all(key.pool not in eng.retired for key in manager.fallback_trails)
        assert all(not ctx.rp.n_unmatched for ctx in eng.ctx.values())
        final.append((eng.fingerprint(), target(eng), eng.management_stats))
    assert all(result == final[0] for result in final[1:])


@pytest.mark.parametrize("name,value", [("payback_min_in_range_s", -1), ("payback_min_in_range_s", float("nan")),
                                       ("payback_lookback_max_h", 0), ("payback_lookback_max_h", float("inf"))])
def test_invalid_fallback_parameters_rejected(tmp_path, name, value):
    with pytest.raises(ValueError, match=name):
        fallback_engine(tmp_path, remint={name: value})
