"""C101: local-quote coverage, causal policy, and diagnostic-only legacy replay."""
from __future__ import annotations

from collections import Counter, deque
from copy import deepcopy
from dataclasses import asdict, replace
import json
import pickle
from types import MethodType

import pytest

from lpbot.accounting import PoolReplayer, TickMap
from lpbot.accounting.replay import QuoteCoverageError
from lpbot.paper.ledger import UNQUOTABLE_EXIT_BPS, _plan_rebalance, _quote_leg
from lpbot.paper.engine import QUOTE_DIAGNOSTIC_SAMPLE_LIMIT
from lpbot.types import FullSnapshot, PoolMeta, PoolState, TickInfo, TokenMeta
from lpbot.v3math import Q96, get_sqrt_ratio_at_tick

from test_c100_mint_exit_cap import AT, E18, POOL, T0, act, engine, iso


def astra(tmp_path, coverage_since, *, cliff=False):
    eng, book, ctx = engine(tmp_path, state="pending")
    eng.risk_cfg["caps"]["quote_coverage_since"] = None if coverage_since is None else iso(coverage_since)
    bitmap = {word: 0 for word in range(-18, 18)}
    ticks = {}
    if cliff:
        bitmap[-1] = 1 << 255  # tick -200, spacing 200
        ticks[-200] = TickInfo(ctx.rp.liquidity, ctx.rp.liquidity, 0, 0, True)
    else:
        bitmap.pop(-1)
    snap = FullSnapshot(ctx.rp.state, bitmap, ticks)
    ctx.rp.ticks = TickMap.from_snapshot(snap, ctx.meta.tick_spacing)
    return eng, book, ctx


@pytest.mark.parametrize("since,refused", [(None, False), (AT + 1, False), (AT, True), (AT - 1, True)])
def test_astra_missing_word_opens_before_since_and_refuses_from_since(tmp_path, since, refused):
    eng, book, ctx = astra(tmp_path, since)
    # The call time is AT, while engine.now is still T0: gating must use the actual decision timestamp.
    assert eng.now == T0
    cost = eng.ledger.mint_exit_cost_bps(book, ctx, -200, 200, *eng.u_pair(POOL, AT), max_usd=1000, ts=AT)
    if refused:
        assert cost == UNQUOTABLE_EXIT_BPS
    else:
        assert 80 < cost < 82
    decision = act(eng, book, ctx)
    assert decision["outcome"] == ("refused: cap" if refused else "open")
    assert eng.quote_coverage_misses
    assert all(row == {"ts": AT, "pool": POOL, "consumer": "ledger.mint_exit_cost_bps.exit",
                       "words": [-1], "enforced": refused} for row in eng.quote_coverage_misses)


@pytest.mark.parametrize("since", [None, AT])
def test_astra_recorded_cliff_refuses_even_without_the_coverage_guard(tmp_path, since):
    eng, book, ctx = astra(tmp_path, since, cliff=True)
    assert act(eng, book, ctx)["outcome"] == "refused: cap"
    assert not eng.quote_coverage_misses


def replayer(*, spacing=1, tick=100, words=(0,), fee=500):
    meta = PoolMeta("bsc", "0x" + "11" * 20, "uni_v3", TokenMeta("0x" + "22" * 20, "A", 18),
                    TokenMeta("0x" + "33" * 20, "B", 18), fee, spacing, 0)
    snap = FullSnapshot(PoolState(100, 0, get_sqrt_ratio_at_tick(tick), tick, 10 ** 18, 0, 0, 0),
                        {word: 0 for word in words}, {})
    return PoolReplayer(meta, snap)


@pytest.mark.parametrize("z", [False, True])
def test_fully_covered_quote_is_bit_identical_and_does_not_mutate(z):
    rp = replayer()
    before = pickle.dumps(rp.__dict__)
    old = rp._simulate(z, 10 ** 12, None)
    misses = []
    checked = rp.quote(z, 10 ** 12, require_coverage=True, coverage_check=lambda words: misses.append(words))
    assert asdict(checked) == asdict(old)
    assert pickle.dumps(rp.__dict__) == before and not misses


def test_exact_last_tick_is_covered_but_the_next_lookup_is_not():
    rp = replayer()
    # An up swap can stop at tick 255 after reading word 0, without looking up word 1.
    limited = rp._simulate(False, 10 ** 18, get_sqrt_ratio_at_tick(255))
    amount = limited.amount1
    exact = rp.quote(False, amount, require_coverage=True)
    assert exact.tick == 255 and exact.sqrt_price_x96 == get_sqrt_ratio_at_tick(255)
    legacy = rp.quote(False, amount + 1)
    assert legacy.tick == 255  # one more wei reads word 1 even though the final tick has not moved
    with pytest.raises(QuoteCoverageError) as error:
        rp.quote(False, amount + 1, require_coverage=True)
    assert error.value.words == (1,)


def test_downward_exact_boundary_includes_the_resulting_tick_word():
    rp = replayer()
    limited = rp._simulate(True, 10 ** 18, Q96)
    result = rp.quote(True, limited.amount0)
    assert result.sqrt_price_x96 == Q96 and result.tick == -1
    with pytest.raises(QuoteCoverageError) as error:
        rp.quote(True, limited.amount0, require_coverage=True)
    assert error.value.words == (-1,)


def test_forward_lookahead_can_touch_an_uncovered_word_without_moving_price():
    rp = replayer(tick=255)
    result = rp.quote(False, 1)
    assert result.tick == 255 and result.sqrt_price_x96 == rp.sqrt_price_x96
    with pytest.raises(QuoteCoverageError) as error:
        rp.quote(False, 1, require_coverage=True)
    assert error.value.words == (1,)


def test_covered_endpoints_do_not_hide_a_gap_in_the_path():
    rp = replayer(words=(0, 2))
    result = rp.quote(False, 3 * 10 ** 16)
    assert result.tick >> 8 == 2
    with pytest.raises(QuoteCoverageError) as error:
        rp.quote(False, 3 * 10 ** 16, require_coverage=True)
    assert error.value.words == (1,)


def test_extension_allows_the_same_quote_and_drops_the_diagnostic(tmp_path):
    eng, book, ctx = astra(tmp_path, AT)
    assert act(eng, book, ctx)["outcome"] == "refused: cap"
    before = len(eng.quote_coverage_misses)
    assert ctx.rp.ticks.extend({-1: 0}, {}) == [-1]
    assert act(eng, book, ctx)["outcome"] == "open"
    assert len(eng.quote_coverage_misses) == before


def test_null_diagnostic_does_not_change_any_decision_or_fingerprint(tmp_path):
    actual, book, ctx = astra(tmp_path / "actual", None)
    legacy, old_book, old_ctx = astra(tmp_path / "legacy", None)

    def legacy_quote(self, z, amount, limit=None, **unused):
        return self._simulate(z, amount, limit)

    old_ctx.rp.quote = MethodType(legacy_quote, old_ctx.rp)
    assert act(actual, book, ctx) == act(legacy, old_book, old_ctx)
    assert actual.quote_coverage_misses and not legacy.quote_coverage_misses
    assert actual.fingerprint() == legacy.fingerprint()
    assert json.dumps(actual.decisions, sort_keys=True) == json.dumps(legacy.decisions, sort_keys=True)


def test_all_ledger_consumers_fail_safe_and_label_diagnostics(tmp_path):
    eng, book, ctx = astra(tmp_path, AT)
    # Create an old position holding only risky tokens at tick 0, without invoking any quote.
    eng.ledger.open_initial(book, ctx, T0, 200, 400, *eng.u_pair(POOL, AT))
    u = eng.u_pair(POOL, AT)
    assert _quote_leg(ctx, True, 100 * E18, ts=AT) is None
    assert eng.ledger.exit_cost_bps(book, ctx, *u, ts=AT) == UNQUOTABLE_EXIT_BPS
    assert _plan_rebalance(ctx, *eng.ledger.amounts(book, ctx), -200, 200, *u, ts=AT) == (None, False)
    assert eng.ledger.mint_exit_cost_bps(book, ctx, -200, 200, *u, max_usd=1000, ts=AT) == UNQUOTABLE_EXIT_BPS
    before = asdict(book)
    assert eng.ledger.deploy(book, ctx, AT, -200, 200, *u).kind == "remint_rejected"
    assert asdict(book.position) == before["position"]
    exit_entry = eng.ledger.exit(book, ctx, AT, *u)
    assert exit_entry.data["unsold"] is not None and exit_entry.data["swap"] is None
    consumers = {row["consumer"] for row in eng.quote_coverage_misses}
    assert consumers >= {"ledger._quote_leg", "ledger.exit_cost_bps", "ledger._plan_rebalance",
                         "ledger.mint_exit_cost_bps.rebalance", "ledger.deploy.rebalance", "ledger.exit"}


@pytest.mark.parametrize("since,killed", [(None, False), (AT, True)])
def test_local_kill_estimate_can_create_a_new_kill_but_is_diagnostic_only_when_off(tmp_path, since, killed):
    eng, book, ctx = astra(tmp_path, since)
    # Keep the legacy gross exit cost below 150bp; the missing-word guard makes it 10000bp only after since.
    eng.ledger.open_initial(book, ctx, T0, -200, 200, *eng.u_pair(POOL, AT))
    eng._on_kill(AT)
    events = [row for row in eng.kill_log if row.trigger == "exit_quote_bps_no_remint"]
    assert bool(events) is killed
    assert any(row["consumer"] == "engine.kill.local_exit" and row["ts"] == AT for row in eng.quote_coverage_misses)
    if killed:
        eng._on_kill(AT + 3600)
        assert any(row.trigger == "exit_quote_bps_exit_after_s" for row in eng.kill_log)


def test_switch_exit_and_entry_propagate_the_quote_refusal(tmp_path):
    from test_rotation import PA, PB, _eng, _src

    eng = _eng(tmp_path, _src())
    eng.risk_cfg["caps"]["quote_coverage_since"] = iso(eng.start_ts)
    eng.run_until(eng.start_ts)
    old = eng._book("satellite", PA, "primary", "k1000")
    new = eng._book("satellite", PB, "primary", "k1000")
    for pool in (PA, PB):
        eng.ctx[pool].rp.ticks.covered_words = frozenset()
    uo, un = eng.u_pair(PA, eng.now), eng.u_pair(PB, eng.now)
    cost = eng._switch_cost(old, new, uo, un, eng.now)
    assert cost >= eng.ledger.holdings(old, eng.ctx[PA], *uo)
    assert {row["consumer"] for row in eng.quote_coverage_misses} >= {"engine.switch.exit", "engine.switch.entry"}


def test_newly_registered_pool_inherits_the_guard_and_diagnostic(tmp_path):
    from test_rotation import PD, _eng, _src

    eng = _eng(tmp_path, _src(pd_start=T0))
    eng.risk_cfg["caps"]["quote_coverage_since"] = iso(eng.now)
    assert eng.add_pool(PD, "satellite", eng.now, sigma_seed=0.007)
    ctx = eng.ctx[PD]
    ctx.rp.ticks.covered_words = frozenset()
    assert _quote_leg(ctx, True, E18, ts=eng.now) is None
    assert eng.quote_coverage_misses[-1]["pool"] == PD
    assert eng.quote_coverage_misses[-1]["enforced"] is True


def test_real_event_apply_is_unchanged_and_never_calls_the_quote_guard(monkeypatch):
    from test_wp6_paper import RUNS, _fresh_engine, _source

    run = RUNS[0]
    old, checked = (_fresh_engine(run.name) for _ in range(2))
    checked.risk_cfg["caps"]["quote_coverage_since"] = iso(checked.start_ts)
    source = _source(run.name)
    events = []
    for pool in old.tracked:
        events.extend((event.ts, pool, event) for event in source.events_until(
            pool, source.span()[1], after=old._cursor[pool]))
        def forbidden_quote(*args, **kwargs):
            pytest.fail("real-event apply must not invoke a local quote or its guard")
        monkeypatch.setattr(checked.ctx[pool].rp, "quote", forbidden_quote)
    assert events
    for _, pool, event in sorted(events, key=lambda row: (row[0], row[1], row[2].block, row[2].log_index))[:200]:
        old._apply_event(pool, event)
        checked._apply_event(pool, event)
    assert checked.fingerprint() == old.fingerprint()
    for pool in old.tracked:
        a, b = old.ctx[pool].rp, checked.ctx[pool].rp
        assert (a.n_matched, a.n_unmatched, a.ticks.untracked_updates, a.ticks.bitmap, a.ticks.liquidity_net) == (
            b.n_matched, b.n_unmatched, b.ticks.untracked_updates, b.ticks.bitmap, b.ticks.liquidity_net)
    assert not checked.quote_coverage_misses


@pytest.mark.parametrize("since", [None, AT])
@pytest.mark.parametrize("failure,reason", [
    ("exception", "quote_error:ValueError"), ("partial", "partial_fill"), ("invalid_output", "invalid_output"),
    ("tiny", "non_positive_amount"), ("price", "non_positive_input_price"),
])
def test_connector_failure_diagnostic_keeps_ten_bp_with_null_or_enabled_since(tmp_path, monkeypatch, since, failure, reason):
    eng, book, ctx = engine(tmp_path, state="pending")
    eng.risk_cfg["caps"]["quote_coverage_since"] = None if since is None else iso(since)
    eng.chains_cfg["bsc"]["usd_ref_pool"] = ctx.meta.address
    source_pool, target_pool = "bsc:0x" + "44" * 20, "bsc:0x" + "55" * 20
    value = 1e-30 if failure == "tiny" else 1000.0
    original = ctx.rp.quote

    def quote(z, amount, **kwargs):
        if failure == "exception":
            raise ValueError("synthetic quote failed")
        result = original(z, amount, **kwargs)
        if failure == "partial":
            return replace(result, **{"amount0" if z else "amount1": amount - 1})
        return replace(result, **{"amount1" if z else "amount0": 1})

    if failure in ("exception", "partial", "invalid_output"):
        monkeypatch.setattr(ctx.rp, "quote", quote)
    elif failure == "price":
        monkeypatch.setattr(eng, "u_pair", lambda *args: (0.0, 1e-18))
    before = deepcopy(eng.fingerprint())
    result = eng._convert_cost("bsc", ctx.meta.token0.address, ctx.meta.token1.address, value, AT,
                               pool=source_pool, target_pool=target_pool)
    assert result == value * 10 / 1e4
    assert list(eng.quote_conversion_fallbacks) == [{
        "ts": AT, "pool": source_pool, "target_pool": target_pool, "connector_pool": POOL, "reason": reason,
        "quote_in": ctx.meta.token0.address, "quote_out": ctx.meta.token1.address, "value_usd": value,
        "fallback_bps": 10.0,
    }]
    assert not eng.quote_coverage_misses
    assert eng.fingerprint() == before
    json.dumps(list(eng.quote_conversion_fallbacks))


def test_coverage_miss_and_actual_conversion_fallback_are_separate_diagnostics(tmp_path):
    eng, book, ctx = engine(tmp_path, state="pending")
    eng.chains_cfg["bsc"]["usd_ref_pool"] = ctx.meta.address
    ctx.rp.ticks.covered_words = frozenset()
    tokens = ctx.meta.token0.address, ctx.meta.token1.address
    # With null, a short bitmap is diagnosed but the old successful quote is still used: no 10bp fallback occurred.
    u0, u1 = eng.u_pair(POOL, AT)
    expected = ctx.rp._simulate(True, int(1000.0 / u0), None)
    old_cost = max(0.0, expected.amount0 * u0 + expected.amount1 * u1)
    assert eng._convert_cost("bsc", *tokens, 1000.0, AT, pool=POOL) == old_cost
    assert len(eng.quote_coverage_misses) == 1 and not eng.quote_coverage_misses[0]["enforced"]
    assert not eng.quote_conversion_fallbacks
    eng.risk_cfg["caps"]["quote_coverage_since"] = iso(AT)
    assert eng._convert_cost("bsc", *tokens, 1000.0, AT, pool=POOL) == 1.0
    assert len(eng.quote_coverage_misses) == 2 and eng.quote_coverage_misses[-1]["enforced"]
    assert len(eng.quote_conversion_fallbacks) == 1
    assert eng.quote_conversion_fallbacks[0]["reason"] == "quote_error:QuoteCoverageError"


@pytest.mark.parametrize("case", ["success", "no_connector", "unrelated_pair", "zero_value"])
def test_nonfailed_connector_paths_do_not_increment_conversion_failure_diagnostic(tmp_path, case):
    eng, book, ctx = engine(tmp_path, state="pending")
    eng.chains_cfg["bsc"]["usd_ref_pool"] = ctx.meta.address
    token_in, token_out = ctx.meta.token0.address, ctx.meta.token1.address
    value = 1000.0
    if case == "no_connector":
        eng.chains_cfg["bsc"].pop("usd_ref_pool")
    elif case == "unrelated_pair":
        token_in = "0x" + "66" * 20
    elif case == "zero_value":
        value = 0.0
    result = eng._convert_cost("bsc", token_in, token_out, value, AT)
    if case == "success":
        u0, u1 = eng.u_pair(POOL, AT)
        quoted = ctx.rp._simulate(True, int(value / u0), None)
        assert result == max(0.0, quoted.amount0 * u0 + quoted.amount1 * u1)
    else:
        assert result == value * 10 / 1e4
    assert not eng.quote_conversion_fallbacks


def test_switch_passes_source_target_and_time_to_conversion_failure_diagnostic(tmp_path, monkeypatch):
    from test_rotation import PA, PB, _eng, _src

    eng = _eng(tmp_path, _src())
    eng.run_until(eng.start_ts)
    eng.chains_cfg["bsc"]["usd_ref_pool"] = eng.ctx[PA].meta.address
    eng.ctx[PA].quote_idx = 1  # source quote = PA token1, target quote = PB token0 (the same stable as PA token0)
    monkeypatch.setattr(eng, "u_pair", lambda *args: (1e-18, 1e-18))

    def failed_quote(*args, **kwargs):
        raise ValueError("connector cannot quote")

    monkeypatch.setattr(eng.ctx[PA].rp, "quote", failed_quote)
    old = eng._book("satellite", PA, "primary", "k1000")
    new = eng._book("satellite", PB, "primary", "k1000")
    prices = (1e-18, 1e-18), (1e-18, 1e-18)
    with monkeypatch.context() as patch:
        # The previous fallback policy is exactly 10bp, including when the kill-driven switch cannot quote the exit.
        patch.setattr(eng, "_convert_cost", lambda chain, q0, q1, value, ts, **kwargs: value * 10 / 1e4)
        before_cost = eng._switch_cost(old, new, *prices, AT)
    before = deepcopy(eng.fingerprint())
    assert eng._switch_cost(old, new, *prices, AT) == before_cost
    assert eng.fingerprint() == before
    assert len(eng.quote_conversion_fallbacks) == 1
    record = eng.quote_conversion_fallbacks[0]
    assert (record["ts"], record["pool"], record["target_pool"], record["connector_pool"]) == (AT, PA, PB, PA)
    assert record["reason"] == "quote_error:ValueError"


def test_null_diagnostics_keep_recent_samples_and_all_time_counts_without_changing_decisions(tmp_path, monkeypatch):
    eng, book, ctx = engine(tmp_path, state="pending")
    eng.risk_cfg["caps"]["quote_coverage_since"] = None
    eng.chains_cfg["bsc"]["usd_ref_pool"] = ctx.meta.address
    total = QUOTE_DIAGNOSTIC_SAMPLE_LIMIT + 7
    current = 0

    def failed_quote(*args, **kwargs):
        if current % 2:
            raise ValueError("synthetic value failure")
        raise KeyError("synthetic key failure")

    monkeypatch.setattr(ctx.rp, "quote", failed_quote)
    before = deepcopy(eng.fingerprint())
    before_decisions = deepcopy(eng.decisions)
    for current in range(total):
        consumer = "engine.kill.local_exit" if current % 2 else "ledger.mint_exit_cost_bps.exit"
        assert eng._quote_coverage_miss(POOL, AT + current, consumer, (-1,)) is False
        assert eng._convert_cost("bsc", ctx.meta.token0.address, ctx.meta.token1.address, 1000, AT + current,
                                 pool=POOL) == 1.0
    for samples, stats in ((eng.quote_coverage_misses, eng.quote_coverage_miss_stats),
                           (eng.quote_conversion_fallbacks, eng.quote_conversion_fallback_stats)):
        assert isinstance(samples, deque) and samples.maxlen == QUOTE_DIAGNOSTIC_SAMPLE_LIMIT
        assert samples is stats.samples
        assert len(samples) == QUOTE_DIAGNOSTIC_SAMPLE_LIMIT
        assert stats.total == total and stats.dropped == 7
        assert samples[0]["ts"] == AT + 7 and samples[-1]["ts"] == AT + total - 1
        assert sum(stats.counts.values()) == total
    assert eng.quote_coverage_miss_stats.counts == Counter(
        "engine.kill.local_exit" if index % 2 else "ledger.mint_exit_cost_bps.exit" for index in range(total))
    assert eng.quote_conversion_fallback_stats.counts == Counter(
        "quote_error:ValueError" if index % 2 else "quote_error:KeyError" for index in range(total))
    assert eng.fingerprint() == before and eng.decisions == before_decisions


def test_deepcopy_rebinds_coverage_callback_and_isolates_policy_and_diagnostics(tmp_path):
    original, old_book, old_ctx = astra(tmp_path, None)
    copied = deepcopy(original)
    ctx = copied.ctx[POOL]
    book = copied.ledger.books[old_book.key]
    assert old_ctx.quote_coverage_check.engine is original
    assert ctx.quote_coverage_check.engine is copied
    assert copied.quote_coverage_misses is copied.quote_coverage_miss_stats.samples
    assert copied.quote_conversion_fallbacks is copied.quote_conversion_fallback_stats.samples
    copied.risk_cfg["caps"]["quote_coverage_since"] = iso(AT)
    assert original.risk_cfg["caps"]["quote_coverage_since"] is None
    assert act(copied, book, ctx)["outcome"] == "refused: cap"
    assert not original.quote_coverage_misses and original.quote_coverage_miss_stats.total == 0
    assert copied.quote_coverage_miss_stats.total == 1 and copied.quote_coverage_misses[-1]["enforced"]
    assert act(original, old_book, old_ctx)["outcome"] == "open"
    assert original.quote_coverage_miss_stats.total == 1 and not original.quote_coverage_misses[-1]["enforced"]
    assert copied.quote_coverage_miss_stats.total == 1
    copied.chains_cfg["bsc"]["usd_ref_pool"] = ctx.meta.address
    assert copied._convert_cost("bsc", ctx.meta.token0.address, ctx.meta.token1.address, 1000, AT, pool=POOL) == 1.0
    assert copied.quote_conversion_fallback_stats.total == 1
    assert not original.quote_conversion_fallbacks and original.quote_conversion_fallback_stats.total == 0


def test_pool_context_pickle_roundtrip_preserves_callback_cycle_and_isolation(tmp_path):
    original, book, ctx = astra(tmp_path, None)
    restored = pickle.loads(pickle.dumps(ctx))
    engine_copy = restored.quote_coverage_check.engine
    assert engine_copy is not original and engine_copy.ctx[POOL] is restored
    assert engine_copy.quote_coverage_misses is engine_copy.quote_coverage_miss_stats.samples
    engine_copy.risk_cfg["caps"]["quote_coverage_since"] = iso(AT)
    assert _quote_leg(restored, True, 100 * E18, ts=AT) is None
    assert engine_copy.quote_coverage_miss_stats.total == 1
    assert engine_copy.quote_coverage_misses[-1]["enforced"] is True
    assert original.risk_cfg["caps"]["quote_coverage_since"] is None
    assert not original.quote_coverage_misses and original.quote_coverage_miss_stats.total == 0
