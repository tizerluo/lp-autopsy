"""P1-T2: management rules, gated engine integration, and paper-only settlement."""
from copy import deepcopy
from dataclasses import asdict
import math
import pickle

import pytest

from lpbot.paper.management import config_for_slot, divergence_loss_per_hour, estimate_payback, usd_stop_line
from lpbot.paper import BookKey, PaperEngine
from lpbot.paper.management import PositionManagement
from lpbot.types import FullSnapshot, PoolMeta, PoolState, TokenMeta
from lpbot.v3math import Q96, get_sqrt_ratio_at_tick


def managed_engine(tmp_path, *, rules=None, arms=("primary",), scales=None, backups=0, cadence=None):
    from dataclasses import replace
    import yaml
    from test_c100_mint_exit_cap import T0, POOL, engine, iso

    seed, _, _ = engine(tmp_path, fee=500, liquidity=200000, state="pending")
    pools = [POOL] + ["bsc:0x" + f"{i + 30:02x}" * 20 for i in range(backups)]
    source = seed.source
    metas = {key: replace(source.pool, address=key.split(":")[1]) for key in pools}
    source.pools = lambda: pools
    source.meta = lambda key: metas[key]
    strategy = seed.strategy_cfg
    strategy["management"] = {"since": iso(T0), "remint": {"payback_max_h": None}, **(rules or {})}
    seed.targets_cfg["slots"]["main"]["backups"] = pools[1:]
    seed.risk_cfg["caps"]["max_exit_cost_bps_at_mint"] = 10000
    for name, value in (("strategy", strategy), ("risk", seed.risk_cfg), ("targets", seed.targets_cfg)):
        (seed.cfg_dir / f"{name}.yaml").write_text(yaml.safe_dump(value))
    eng = PaperEngine(seed.cfg_dir, source, scales=scales or {"k1000": 1000}, arms=arms,
                      sigma_fallback={pool: .01 for pool in pools}, apply_static_caps=False, check_every=cadence)
    eng.ledger.slippage_cap_bps = 1000
    return eng


def primary(eng, pool=None, arm="primary", scale="k1000"):
    return eng._book("main", pool or eng.active_pool("main"), arm, scale)


def move(eng, tick, ts, pool=None):
    pool = pool or eng.active_pool("main")
    ctx = eng.ctx[pool]
    ctx.rp.tick, ctx.rp.sqrt_price_x96 = tick, get_sqrt_ratio_at_tick(tick)
    if eng._management is not None:
        eng._management.on_pool_event(pool, ts, eng.u_pair(pool, ts))


def connect_usdt(eng):
    from test_c100_mint_exit_cap import T0, POOL
    usdt = TokenMeta("0x" + "99" * 20, "USDT", 18)
    native = eng.ctx[POOL].meta.token1
    meta = PoolMeta("bsc", "0x" + "77" * 20, "uni_v3", usdt, native, 500, 10, 0)
    snap = FullSnapshot(PoolState(1, T0, Q96, 0, 10 ** 25, 0, 0, 0), {word: 0 for word in range(-4, 5)}, {})
    connector = eng._pool_ctx(f"bsc:{meta.address}", meta, snap)
    eng.ctx[connector.key] = connector
    eng.chains_cfg["bsc"]["usd_ref_pool"] = meta.address
    eng.chains_cfg["bsc"]["stables"].append(usdt.address)
    return connector


def test_management_slot_overrides_merge_without_mutating_global_config():
    raw = {"since": "2026-10-23T00:00:00Z", "remint": {"payback_max_h": 6},
           "slots": {"satellite": {"remint": {"oor_wait_s": 7200}, "usd_stop": {"enabled": True}}}}
    before = deepcopy(raw)
    main, meme = config_for_slot(raw, "main"), config_for_slot(raw, "satellite")
    assert main["remint"] == {"oor_wait_s": 1800, "in_range_lazy_frac": None,
                               "payback_max_h": 6, "payback_window_h": 24}
    assert meme["remint"]["oor_wait_s"] == 7200 and meme["remint"]["payback_max_h"] == 6
    assert meme["usd_stop"] == {"enabled": True, "x": 0.10, "z": 0.20, "a": 0.10, "confirm_checks": 2}
    assert raw == before
    assert config_for_slot({"since":raw['since'],"slots": {"main": {"since": None}}}, "main")["since"] == raw['since']


def test_design_c_takes_higher_stop_and_does_not_activate_trailing_line_early():
    assert usd_stop_line(100, 150, 0.10, 0.20, 0.10) == (120.0, True)
    assert usd_stop_line(100, 120, 0.10, 0.20, 0.30) == (90.0, False)
    assert usd_stop_line(100, 120, 0.10, 0.20, 0.10) == (96.0, True)
    assert usd_stop_line(100, 90, 0.10, 0.20, 0.10) == (90.0, False)
    assert usd_stop_line(100, 110, 0.10, 0.20, 0.10)[1] is True


def test_divergence_approximation_scales_with_capital_variance_and_range_width():
    value = divergence_loss_per_hour(1000, 0.10, -200, 200)
    assert value == pytest.approx(1000 * 0.10 ** 2 / (192 * (1 - math.exp(-400 * math.log(1.0001) / 4))))
    assert divergence_loss_per_hour(2000, 0.10, -200, 200) == pytest.approx(2 * value)
    assert divergence_loss_per_hour(1000, 0.20, -200, 200) == pytest.approx(4 * value)
    assert divergence_loss_per_hour(1000, 0.10, -400, 400) < value
    assert divergence_loss_per_hour(1000, 0, -200, 200) == 0
    assert divergence_loss_per_hour(1000, None, -200, 200) is None
    assert divergence_loss_per_hour(1000, 0.10, -887272, 887272) == pytest.approx(1000 * 0.10 ** 2 / 192)


def test_payback_estimate_uses_actual_in_range_hours_and_refuses_nonpositive_or_unknown_net():
    args = dict(fees_usd=20, in_range_seconds=2 * 3600, notional=1000, sigma_daily=0,
                tick_lower=-200, tick_upper=200, cost_usd=5)
    result = estimate_payback(**args)
    assert (result.fee_per_hour, result.net_per_hour, result.hours) == (10, 10, 0.5)
    assert estimate_payback(**{**args, "sigma_daily": 0.2}).net_per_hour < 0
    assert estimate_payback(**{**args, "sigma_daily": 0.2}).hours is None
    assert estimate_payback(**{**args, "in_range_seconds": 0}).hours is None
    assert estimate_payback(**{**args, "cost_usd": None}).hours is None


@pytest.mark.parametrize("quote_idx", [0, 1])
@pytest.mark.parametrize("cap", [175, None])
def test_remint_cost_estimate_matches_actual_ledger_cost_and_does_not_mutate(tmp_path, quote_idx, cap):
    from test_c100_mint_exit_cap import AT, POOL, engine

    eng, book, ctx = engine(tmp_path, liquidity=200000, quote_idx=quote_idx)
    prices = eng.u_pair(POOL, AT)
    before = asdict(book), pickle.dumps(ctx.rp.__dict__), deepcopy(eng.ledger.entries)
    cost = eng.ledger.remint_cost_usd(book, ctx, -200, 200, *prices, max_usd=cap, ts=AT)
    assert cost is not None
    assert (asdict(book), pickle.dumps(ctx.rp.__dict__), eng.ledger.entries) == before
    old_cost = book.swap_cost + book.gas
    assert eng.ledger.deploy(book, ctx, AT, -200, 200, *prices, max_usd=cap).kind == "remint"
    assert book.swap_cost + book.gas - old_cost == cost


def cash_case(tmp_path):
    from test_c100_mint_exit_cap import AT, POOL, engine

    eng, book, ctx = engine(tmp_path, liquidity=200000)
    usdt = TokenMeta("0x" + "99" * 20, "USDT", 18)
    native = ctx.meta.token1
    meta = PoolMeta("bsc", "0x" + "77" * 20, "uni_v3", usdt, native, 500, 10, 0)
    snap = FullSnapshot(PoolState(1, AT, Q96, 0, 10 ** 25, 0, 0, 0), {word: 0 for word in range(-4, 5)}, {})
    connector = eng._pool_ctx(f"bsc:{meta.address}", meta, snap)
    eng.ctx[connector.key] = connector
    eng.chains_cfg["bsc"]["usd_ref_pool"] = meta.address
    eng.chains_cfg["bsc"]["stables"].append(usdt.address)
    prices = eng.u_pair(POOL, AT)
    eng.ledger.exit(book, ctx, AT, *prices, trigger="usd_stop")
    return eng, book, ctx, usdt, connector, prices


def test_paper_usdt_cash_has_exact_conversion_cost_and_no_remaining_quote_exposure(tmp_path):
    from test_c100_mint_exit_cap import AT, POOL

    eng, book, ctx, usdt, connector, prices = cash_case(tmp_path)
    before = eng.ledger.valuation(book, ctx, AT, *prices).equity
    entry = eng.ledger.settle_to_usdt(book, ctx, AT, usdt, connector, *prices, "usd_stop")
    after = eng.ledger.valuation(book, ctx, AT, *prices).equity
    assert entry.kind == "settle_usdt" and entry.data["trigger"] == "usd_stop"
    assert entry.data["connector_pool"] == connector.key
    assert before - after == pytest.approx(entry.data["swap_cost_usd"] + entry.data["gas_usd"])
    assert book.cash.token == usdt and book.cash.amount == entry.data["amount_out"]
    assert (book.loose0, book.loose1) == (0, 0)
    ctx.rp.tick, ctx.rp.sqrt_price_x96 = 10000, get_sqrt_ratio_at_tick(10000)
    assert eng.ledger.valuation(book, ctx, AT + 1, *eng.u_pair(POOL, AT + 1)).equity == after


def test_usdt_restore_is_exact_and_charged_before_reentry(tmp_path):
    from test_c100_mint_exit_cap import AT

    eng, book, ctx, usdt, connector, prices = cash_case(tmp_path)
    eng.ledger.settle_to_usdt(book, ctx, AT, usdt, connector, *prices, "usd_stop")
    before = eng.ledger.valuation(book, ctx, AT, *prices).equity
    restored = eng.ledger.restore_quote(book, ctx, AT + 1, connector, *prices)
    assert restored.kind == "restore_quote" and book.cash is None
    assert before - eng.ledger.valuation(book, ctx, AT + 1, *prices).equity == pytest.approx(
        restored.data["swap_cost_usd"] + restored.data["gas_usd"])
    assert eng.ledger.deploy(book, ctx, AT + 1, -200, 200, *prices).kind == "reenter"


def test_unquotable_usdt_exit_retains_native_and_unquotable_restore_retains_cash(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import AT

    eng, book, ctx, usdt, connector, prices = cash_case(tmp_path)
    before = asdict(book)
    original = connector.rp.quote

    def broken(*args, **kwargs):
        raise ValueError("synthetic conversion failure")

    monkeypatch.setattr(connector.rp, "quote", broken)
    rejected = eng.ledger.settle_to_usdt(book, ctx, AT, usdt, connector, *prices, "usd_stop")
    assert rejected.kind == "settle_usdt_rejected" and rejected.data["unsold"]["amount"] > 0
    assert asdict(book) == before
    monkeypatch.setattr(connector.rp, "quote", original)
    eng.ledger.settle_to_usdt(book, ctx, AT, usdt, connector, *prices, "usd_stop")
    before = asdict(book)
    monkeypatch.setattr(connector.rp, "quote", broken)
    rejected = eng.ledger.restore_quote(book, ctx, AT + 1, connector, *prices)
    assert rejected.kind == "restore_quote_rejected" and rejected.data["unsold"]["amount"] > 0
    assert asdict(book) == before


def test_five_minute_cadence_deduplicates_daily_and_custom_slot_interval(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, cadence=600)
    eng.run_until(T0 + 1800)
    assert [row["ts"] for row in eng.management_stats.samples if row["kind"] == "checks"] == [T0 + s for s in range(0, 1801, 300)]
    assert eng.management_stats.counts["checks"] == 7
    other = managed_engine(tmp_path / "other", rules={"slots": {"main": {"check_every_s": 700}}}, cadence=600)
    other.run_until(T0 + 1800)
    assert [row["ts"] - T0 for row in other.management_stats.samples if row["kind"] == "checks"] == [0, 600, 700, 1200, 1400, 1800]


def test_continuous_oor_wait_boundary_and_transient_return_reset(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, rules={"remint": {"oor_wait_s": 600, "payback_max_h": None}})
    eng.run_until(T0)
    book = primary(eng)
    move(eng, 1000, T0 + 1)
    eng._management.check_slot("main", T0 + 600)
    assert book.n_remint == 0 and eng.decisions[-1]["trigger"] == "wait"
    # A brief return between management samples must reset the continuous clock.
    move(eng, 0, T0 + 601)
    move(eng, 1000, T0 + 602)
    eng._management.check_slot("main", T0 + 1201)
    assert book.n_remint == 0
    episode = eng._management.episodes[book.key]
    eng._management.check_slot("main", T0 + 1202)
    assert book.n_remint == 1 and eng._management.episodes[book.key] is episode
    assert eng.management_stats.counts["refused_wait"] == 2
    assert eng.management_stats.counts["acted_remints"] == 1


@pytest.mark.parametrize("lazy,remints", [(None, 0), (.1, 1)])
def test_optional_early_remint_applies_same_gate_to_all_arms(tmp_path, lazy, remints):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, arms=("primary", "strict"), rules={
        "remint": {"in_range_lazy_frac": lazy, "oor_wait_s": 0, "payback_max_h": None}})
    eng.run_until(T0)
    # Both arms are still inside their original ranges.
    move(eng, 30, T0 + 1)
    eng._management.check_slot("main", T0 + 300)
    assert [primary(eng, arm=arm).n_remint for arm in eng.arms] == [remints, remints]


@pytest.mark.parametrize("fees,limit,accepted", [(0, 24, False), (100, .00001, False), (100, 24, True), (0, None, True)])
def test_engine_payback_gate_refuses_unprofitable_or_slow_and_null_skips_whole_test(tmp_path, fees, limit, accepted):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, rules={"remint": {"oor_wait_s": 0, "payback_max_h": limit}})
    eng.run_until(T0)
    book = primary(eng)
    assert book.state == "open"  # Initial entry bypasses payback even without a fee history.
    book.fees_usd += fees
    move(eng, 1000, T0 + 3600)
    eng._management.check_slot("main", T0 + 3600)
    assert book.n_remint == int(accepted)
    if not accepted:
        assert eng.decisions[-1]["trigger"] == "payback"
        assert eng.management_stats.counts["refused_payback"] == 1
    elif limit is not None:
        assert eng.decisions[-1]["payback"]["fee_per_hour"] == pytest.approx(fees)
        assert eng.decisions[-1]["payback"]["hours"] <= limit


def test_managed_initial_wallet_counts_exact_entry_cost_against_episode_baseline(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path)
    eng.run_until(T0)
    book = primary(eng)
    ep = eng._management.episodes[book.key]
    assert ep.baseline == pytest.approx(1000)
    assert ep.fees_at_entry == ep.gas_at_entry == 0
    value = eng._management.episode_value(book, eng.ctx[book.key.pool], eng.u_pair(book.key.pool, T0), ep)
    assert ep.baseline - value == pytest.approx(book.swap_cost + book.gas)
    assert book.swap_cost > 0 and book.gas > 0
    assert eng.ledger.entries[0].data["trigger"] == "management_open"


def test_usd_stop_two_distinct_checks_exits_every_book_and_cools_pool_72h(tmp_path):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, arms=("primary", "strict"), scales={"k1000": 1000, "dust": 50},
                         rules={"usd_stop": {"enabled": True}})
    eng.run_until(T0)
    primary(eng).gas += 150
    eng._management.check_slot("main", T0 + 300)
    eng._management.check_slot("main", T0 + 300)
    assert primary(eng).state == "open"
    assert eng._management.episodes[primary(eng).key].confirmations == 1
    eng._management.check_slot("main", T0 + 600)
    assert all(book.state == "idle" for book in eng.ledger.books.values())
    assert eng.ks.cooldown_until(POOL) == T0 + 600 + 72 * 3600
    assert eng.management_stats.counts["usd_stop"] == 1
    assert len([e for e in eng.ledger.entries if e.kind == "exit" and e.data["trigger"] == "usd_stop"]) == 4
    assert eng.decisions[-1]["action"] == "blocked"


def test_shadow_and_dust_cannot_trigger_primary_stop_and_recovery_resets_confirmation(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, arms=("primary", "strict"), scales={"k1000": 1000, "dust": 50},
                         rules={"usd_stop": {"enabled": True}})
    eng.run_until(T0)
    primary(eng, arm="strict").gas += 500
    primary(eng, scale="dust").gas += 500
    eng._management.check_slot("main", T0 + 300)
    eng._management.check_slot("main", T0 + 600)
    assert primary(eng).state == "open" and not eng.management_stats.counts["usd_stop"]
    primary(eng).gas += 150
    eng._management.check_slot("main", T0 + 900)
    primary(eng).fees_usd += 200
    eng._management.check_slot("main", T0 + 1200)
    assert eng._management.episodes[primary(eng).key].confirmations == 0


def test_usd_stop_peak_activation_uses_higher_line(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, rules={"usd_stop": {"enabled": True, "a": .3}})
    eng.run_until(T0)
    book = primary(eng)
    book.fees_usd += 200
    eng._management.check_slot("main", T0 + 300)
    book.gas += 250
    eng._management.check_slot("main", T0 + 600)
    eng._management.check_slot("main", T0 + 900)
    assert book.state == "open"  # Peak < 1300: the ~960 peak line has not activated.
    book.fees_usd += 400
    eng._management.check_slot("main", T0 + 1200)
    book.gas += 300
    eng._management.check_slot("main", T0 + 1500)
    eng._management.check_slot("main", T0 + 1800)
    event = next(ev for ev in eng.kill_log if ev.trigger == "usd_stop")
    assert event.threshold > 1000 * .9 and event.value < event.threshold
    assert book.state == "idle"


def test_exit_reenter_starts_new_episode_without_prior_fee_gas_and_bypasses_remint_gates(tmp_path):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"remint": {"oor_wait_s": 999999, "payback_max_h": 0}})
    eng.run_until(T0)
    book = primary(eng)
    old_ep = eng._management.episodes[book.key]
    book.fees_usd += 123
    book.gas += 200
    eng._exit_pool(POOL, T0 + 100, "test_exit")
    baseline = eng.ledger.holdings(book, eng.ctx[POOL], *eng.u_pair(POOL, T0 + 300))
    old_gas, old_fees = book.gas, book.fees_usd
    eng._management.check_slot("main", T0 + 300)
    ep = eng._management.episodes[book.key]
    assert book.state == "open" and ep is not old_ep
    assert ep.baseline == baseline and ep.gas_at_entry == old_gas and ep.fees_at_entry == old_fees
    assert ep.peak < baseline and eng.decisions[-1]["trigger"] == "management_reenter"


def test_slot_line_holds_all_members_arms_scales_and_blocks_every_entry_switch_path(tmp_path):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, arms=("primary", "strict"), scales={"k1000": 1000, "dust": 50}, backups=1,
                         rules={"slot_ledger_line": {"enabled": True}})
    eng.run_until(T0)
    line = eng._management.lines["main"]
    # The continuous slot offset includes losses of previously active pools.
    eng._slot_off["main"] = -250
    eng._management.check_slot("main", T0 + 300)
    assert line.principal == pytest.approx(1000) and line.held and eng.ks.is_held("main")
    assert all(book.state == "idle" for book in eng.ledger.books.values())
    assert eng.management_stats.counts["slot_line"] == 1
    assert any(ev.slot == "main" and ev.trigger == "slot_line" for ev in eng.kill_log)
    backup = eng.members["main"][1]
    for reason in ("rotate", "decay", "weekly", "kill_exit", "owner"):
        eng.switch_slot("main", backup, T0 + 301, reason)
        assert eng.active_pool("main") == POOL
    eng._switch_after_kill(eng.slot_by_name["main"], T0 + 302)
    assert not eng._eligible("main", backup, T0 + 302)
    eng._on_check(T0 + 86400)
    from lpbot.paper.engine import ROTATION_DEFAULTS
    eng.rotation["main"] = {**ROTATION_DEFAULTS, "enabled": True}
    eng._on_rotate(T0 + 86400)
    eng._on_week(T0 + 86400)
    assert all(book.state == "idle" for book in eng.ledger.books.values())
    with pytest.raises(PermissionError):
        eng.ks.resume_slot("main", "strategy")
    # Kill evaluation does not release the owner hold.
    from lpbot.risk import Observations
    eng.ks.evaluate(T0 + 86400, Observations())
    assert eng.ks.is_held("main")


def test_owner_resume_disarms_until_equity_recovers_then_rearms_with_original_principal(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, rules={"slot_ledger_line": {"enabled": True}})
    eng.run_until(T0)
    book = primary(eng)
    line = eng._management.lines["main"]
    book.gas += 250
    eng._management.check_slot("main", T0 + 300)
    assert line.held
    eng.now = T0 + 301
    eng.resume_slot("main")
    assert not line.held and not line.armed and not eng.ks.is_held("main")
    eng._management.check_slot("main", T0 + 600)
    assert book.state == "open" and not line.armed
    book.fees_usd += 400
    eng._management.check_slot("main", T0 + 900)
    assert line.armed and line.principal == pytest.approx(1000)
    book.gas += 500
    eng._management.check_slot("main", T0 + 1200)
    assert line.held and eng.management_stats.counts["slot_line"] == 2
    kinds = [entry.data["trigger"] for entry in eng.ledger.entries if entry.kind == "management_state"]
    assert kinds == ["slot_line", "slot_line_disarmed", "slot_line_rearmed", "slot_line"]
    assert {row["action"] for row in eng.decisions} >= {"slot_line_disarmed", "slot_line_rearmed"}


def test_original_slot_principal_survives_switch_and_equity_offset_is_used(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, backups=1, rules={"slot_ledger_line": {"enabled": True}})
    eng.run_until(T0)
    original = eng._management.lines["main"].principal
    primary(eng).gas += 50
    backup = eng.members["main"][1]
    before = eng._slot_equity("main", "k1000", "primary", T0 + 1)
    eng.switch_slot("main", backup, T0 + 1, "owner")
    assert eng.active_pool("main") == backup and eng._management.lines["main"].principal == original
    assert eng._slot_equity("main", "k1000", "primary", T0 + 1) <= before
    eng._slot_off["main"] -= 250
    eng._management.check_slot("main", T0 + 300)
    assert eng.ks.is_held("main") and all(book.state == "idle" for book in eng.ledger.books.values())


def test_slot_line_precedes_same_tick_rotation_even_if_daily_not_on_management_grid(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path, backups=1, cadence=600, rules={
        "check_every_s": 700, "slot_ledger_line": {"enabled": True}})
    eng.run_until(T0)
    primary(eng).gas += 250
    # No scheduled management tick at 600, but the daily/test cadence check must precede rotation.
    def scores(*args):
        pytest.fail("held slot reached rotation scoring")
    from lpbot.paper.engine import ROTATION_DEFAULTS
    eng.rotation["main"] = {**ROTATION_DEFAULTS, "enabled": True}
    monkeypatch.setattr(eng, "_rotation_scores", scores)
    eng._on_rotate(T0 + 600)
    assert eng.ks.is_held("main")


def test_paper_engine_usdt_settlement_restore_and_new_episode_baseline(tmp_path):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    connector = connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    ep_old = eng._management.episodes[book.key]
    eng._exit_pool(POOL, T0 + 100, "usd_stop")
    assert book.state == "idle" and book.cash is not None
    settlement = eng.ledger.entries[-1]
    assert settlement.kind == "settle_usdt" and settlement.data["swap_cost_usd"] > 0
    baseline, old_gas = book.cash.usd, book.gas
    eng._management.check_slot("main", T0 + 300)
    assert book.state == "open" and book.cash is None
    ep = eng._management.episodes[book.key]
    assert ep is not ep_old and ep.baseline == baseline and ep.gas_at_entry == old_gas
    entry_cost = book.gas - old_gas + sum(entry.data.get("swap_cost_usd", 0) for entry in eng.ledger.entries[-2:])
    assert baseline - ep.peak == pytest.approx(entry_cost)
    assert [entry.kind for entry in eng.ledger.entries][-2:] == ["restore_quote", "reenter"]
    assert any(row["trigger"] == "cash_restore" for row in eng.decisions)


def test_paper_engine_conversion_failure_still_exits_and_reverse_failure_refuses_entry(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    connector = connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    original = connector.rp.quote
    def broken(*args, **kwargs):
        raise ValueError("synthetic missing quote")
    monkeypatch.setattr(connector.rp, "quote", broken)
    eng._exit_pool(POOL, T0 + 100, "usd_stop")
    assert book.state == "idle" and book.cash is None and book.loose1 > 0
    assert eng.ledger.entries[-1].data["unsold"]["amount"] > 0
    assert eng.management_stats.counts["cash_settle_failed"] == 1
    monkeypatch.setattr(connector.rp, "quote", original)
    usdt, _ = eng._management._cash_context(eng.ctx[POOL])
    eng.ledger.settle_to_usdt(book, eng.ctx[POOL], T0 + 101, usdt, connector, *eng.u_pair(POOL, T0 + 101), "retry")
    monkeypatch.setattr(connector.rp, "quote", broken)
    before = asdict(book)
    eng._management.check_slot("main", T0 + 300)
    assert asdict(book) == before and eng.decisions[-1]["trigger"] == "cash_restore"


def test_management_diagnostics_keep_bounded_samples_and_full_lifetime_counts(tmp_path):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path)
    eng.run_until(T0 + 1001 * 300)
    stats = eng.management_stats
    assert stats.counts["checks"] == 1002 and stats.counts["holds"] == 1001
    assert stats.total == 2003 and stats.dropped == 1003 and len(stats.samples) == 1000
    assert stats.samples[-1]["ts"] == T0 + 1001 * 300


@pytest.mark.parametrize("mode", ["missing", "null", "future"])
def test_disabled_and_pre_since_match_master_bc994ae_fingerprint_on_existing_rotation_scenario(tmp_path, mode):
    import hashlib
    import yaml
    from test_c100_mint_exit_cap import iso
    from test_rotation import _cfg, _src, PA, PB, T0, DAY
    cfg = _cfg(tmp_path)
    strategy = yaml.safe_load((cfg / "strategy.yaml").read_text())
    if mode == "missing":
        strategy.pop("management", None)
    else:
        strategy["management"] = {"since": None if mode == "null" else iso(T0 + 3 * DAY),
                                  "check_every_s": 300, "usd_stop": {"enabled": True},
                                  "slot_ledger_line": {"enabled": True}, "exit_asset": {"satellite": "usdt"}}
    (cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy))
    eng = PaperEngine(cfg, _src(), scales={"k1000": 1000}, arms=["primary"], kill_every=3600,
                      sigma_fallback={PA: .007, PB: .007})
    eng.run_until(T0 + 2 * DAY)
    # Generated independently from git archive bc994ae src+config, on this existing 287-event scenario.
    assert hashlib.sha256(repr(eng.fingerprint()).encode()).hexdigest() == "48419baa721b17df6b54db63cd745549be1acc048029482ac0ed18ba1105564e"
    assert (len(eng.decisions), len(eng.ledger.entries), eng.n_events) == (6, 5, 287)


def test_active_replay_is_deterministic_across_run_boundaries(tmp_path):
    from test_c100_mint_exit_cap import T0
    whole = managed_engine(tmp_path / "whole", backups=1, rules={"usd_stop": {"enabled": True}})
    split = managed_engine(tmp_path / "split", backups=1, rules={"usd_stop": {"enabled": True}})
    whole.run_until(T0 + 3600)
    for ts in (T0 + 299, T0 + 300, T0 + 1700, T0 + 3600):
        split.run_until(ts)
    assert whole.fingerprint() == split.fingerprint()
    assert whole._management.episodes == split._management.episodes
    assert whole._management.trails == split._management.trails
    assert whole._management.lines == split._management.lines


def test_future_activation_keeps_original_episode_and_continuous_oor_history(tmp_path):
    from test_c100_mint_exit_cap import T0, iso
    eng = managed_engine(tmp_path, rules={"since": iso(T0 + 1800), "remint": {"payback_max_h": None, "oor_wait_s": 1200}})
    eng.run_until(T0)
    book = primary(eng)
    ep = eng._management.episodes[book.key]
    move(eng, 1000, T0 + 1)
    eng.run_until(T0 + 1799)
    assert not book.n_remint and not eng.management_stats.total
    eng.run_until(T0 + 1800)
    assert book.n_remint == 1 and eng._management.episodes[book.key] is ep
    assert ep.start == T0


def test_usd_stop_still_exits_under_existing_weekly_no_remint_risk_level(tmp_path):
    from test_c100_mint_exit_cap import T0
    from lpbot.types import KillEvent, KillLevel
    eng = managed_engine(tmp_path, rules={"usd_stop": {"enabled": True}})
    eng.run_until(T0)
    book = primary(eng)
    eng.ks._active[("slot:" + book.key.pool, "weekly")] = KillEvent(T0, book.key.pool, "weekly", KillLevel.NO_REMINT, .09, .08)
    book.gas += 150
    eng._management.check_slot("main", T0 + 300)
    eng._management.check_slot("main", T0 + 600)
    assert book.state == "idle" and eng.ks.cooldown_until(book.key.pool) == T0 + 600 + 72 * 3600


def test_usdt_already_is_quote_requires_no_conversion_or_extra_gas(tmp_path):
    from dataclasses import replace
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    ctx = eng.ctx[POOL]
    ctx.meta = replace(ctx.meta, token1=replace(ctx.meta.token1, symbol="USDT"))
    eng.run_until(T0)
    book = primary(eng)
    eng._exit_pool(POOL, T0 + 100, "usd_stop")
    settled = eng.ledger.entries[-1]
    assert settled.kind == "settle_usdt" and settled.data["swap_cost_usd"] == settled.data["gas_usd"] == 0
    eng._management.check_slot("main", T0 + 300)
    restored = eng.ledger.entries[-2]
    assert restored.kind == "restore_quote" and restored.data["swap_cost_usd"] == restored.data["gas_usd"] == 0


def test_reference_pool_event_updates_usd_peak_between_management_checks(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path)
    connector = connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    ep = eng._management.episodes[book.key]
    original = ep.peak
    monkeypatch.setattr(eng.source, "usd", lambda chain, token, ts: 2.0)
    eng._management.on_pool_event(connector.key, T0 + 1)
    assert ep.peak > 1.9 * original


def test_reentry_cap_or_pool_quote_failure_does_not_spend_usdt_cash(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    eng._exit_pool(POOL, T0 + 1, "usd_stop")
    before = asdict(book)
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 0)
    eng._management.check_slot("main", T0 + 300)
    assert asdict(book) == before
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 1000)
    def broken(*args, **kwargs):
        raise ValueError("entry leg unavailable")
    monkeypatch.setattr(eng.ctx[POOL].rp, "quote", broken)
    eng._management.check_slot("main", T0 + 600)
    assert asdict(book) == before


def test_cash_is_in_fingerprint_and_diagnostics_are_not(tmp_path):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    eng._exit_pool(POOL, T0 + 1, "usd_stop")
    before = deepcopy(eng.fingerprint())
    assert before["books"][tuple(primary(eng).key)]["cash"]["amount"] > 0
    eng._management.record("test_only", T0 + 2)
    assert eng.fingerprint() == before


def test_fee_window_uses_accrual_steps_and_exact_in_range_time_without_prorating():
    from lpbot.paper.management import BookTrail
    trail = BookTrail()
    for ts, mode, fees in ((0, "in", 0), (20, "in", 2), (55, "out", 7), (75, "in", 7), (100, "in", 12)):
        trail.observe(ts, mode, 70)
        trail.sample(ts, fees, 70)
    # Window (30,100]: 5 fees at 55 + 5 at 100, and 25+25 seconds in range.
    assert trail.statistics(100, 70, 12) == (10, 50)
    # The fee step at the left boundary is excluded; no artificial redistribution over OOR time.
    assert trail.statistics(100, 45, 12) == (5, 25)


def test_pending_wallet_quote_failure_leaves_no_deposit_or_open_position(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0
    eng = managed_engine(tmp_path)
    book = primary(eng)
    def broken(*args, **kwargs):
        raise ValueError("initial wallet rebalance unavailable")
    monkeypatch.setattr(eng.ctx[book.key.pool].rp, "quote", broken)
    eng.run_until(T0)
    assert book.state == "pending" and book.position is None
    assert (book.loose0, book.loose1, book.deposit0, book.deposit1) == (0, 0, None, None)
    assert not eng._management.episodes and eng._management.lines["main"].principal is None
    assert not eng.ledger.entries
    assert eng.decisions[-1]["execution_kind"] == "open_rejected"
    assert eng.management_stats.counts["refused_execution"] == 1


def test_dynamic_pool_registers_management_history_and_hold_blocks_its_initial_entry(tmp_path):
    from dataclasses import replace
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"slot_ledger_line": {"enabled": True}})
    eng.run_until(T0)
    key = "bsc:0x" + "44" * 20
    original = eng.source.meta
    eng.source.meta = lambda pool: replace(original(POOL), address=key.split(":")[1]) if pool == key else original(pool)
    assert eng.add_pool(key, "main", T0, sigma_seed=.01)
    book = primary(eng, pool=key)
    assert book.state == "open" and book.key in eng._management.episodes
    assert eng.retire_pool(key, T0)
    assert book.state == "idle" and eng._management.trails[book.key].mode == "idle"
    primary(eng).gas += 250
    eng.run_until(T0 + 300)
    key2 = "bsc:0x" + "55" * 20
    original2 = eng.source.meta
    eng.source.meta = lambda pool: replace(original2(POOL), address=key2.split(":")[1]) if pool == key2 else original2(pool)
    assert eng.add_pool(key2, "main", T0 + 300, sigma_seed=.01)
    assert primary(eng, pool=key2).state == "pending" and eng.decisions[-1]["trigger"] == "slot_line"


def test_real_replayed_fee_events_populate_payback_window_and_incremental_replay_matches(tmp_path):
    import yaml
    from test_c100_mint_exit_cap import iso
    from test_rotation import _cfg, _src, PA, PB, T0, DAY
    cfg = _cfg(tmp_path)
    strategy = yaml.safe_load((cfg / "strategy.yaml").read_text())
    strategy["management"] = {"since": iso(T0), "remint": {"oor_wait_s": 0, "payback_max_h": 24},
                              "usd_stop": {"enabled": True}, "slot_ledger_line": {"enabled": True}}
    (cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy))
    def new():
        return PaperEngine(cfg, _src(), scales={"k1000": 1000}, arms=["primary"], kill_every=3600,
                           sigma_fallback={PA: .007, PB: .007})
    whole, split = new(), new()
    whole.run_until(T0 + DAY)
    split.run_until(T0 + DAY // 2)
    split.run_until(T0 + DAY)
    assert whole.fingerprint() == split.fingerprint()
    for key, book in whole.ledger.books.items():
        assert book.fees_usd > 0
        trail = whole._management.trails[key]
        assert len(trail.fees) > 1 and trail.fees[-1][1] == book.fees_usd
        assert trail.statistics(whole.now, 86400, book.fees_usd)[0] == pytest.approx(book.fees_usd)
    assert all(not ctx.rp.n_unmatched for ctx in whole.ctx.values())


def test_capped_reentry_excludes_uninvested_wallet_from_stop_but_includes_it_in_slot_equity(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"usd_stop": {"enabled": True}, "slot_ledger_line": {"enabled": True}})
    eng.run_until(T0)
    book = primary(eng)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 200)
    eng._management.check_slot("main", T0 + 300)
    ep = eng._management.episodes[book.key]
    assert ep.baseline == pytest.approx(200)
    assert ep.wallet1 > 700 * 10 ** 18 and book.loose1 >= ep.wallet1
    assert eng._slot_equity("main", "k1000", "primary", T0 + 300) > 900
    # Idle wallet money must not dilute a loss on the $200 deployed episode.
    book.gas += 25
    eng._management.check_slot("main", T0 + 600)
    eng._management.check_slot("main", T0 + 900)
    assert book.state == "idle" and eng.management_stats.counts["usd_stop"] == 1
    assert not eng.ks.is_held("main") and eng._management.lines["main"].principal == pytest.approx(1000)


def test_remint_preserves_episode_and_does_not_sweep_entry_wallet_surplus(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"remint": {"oor_wait_s": 0, "payback_max_h": None}})
    eng.run_until(T0)
    book = primary(eng)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 200)
    eng._management.check_slot("main", T0 + 300)
    ep = eng._management.episodes[book.key]
    wallet = ep.wallet0, ep.wallet1
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 1000)
    move(eng, 1000, T0 + 301)
    eng._management.check_slot("main", T0 + 600)
    assert eng._management.episodes[book.key] is ep and ep.baseline == pytest.approx(200)
    assert (ep.wallet0, ep.wallet1) == wallet and book.loose1 >= wallet[1]
    invested = eng._management.invested_book(book)
    assert eng.ledger.holdings(invested, eng.ctx[POOL], *eng.u_pair(POOL, T0 + 600)) < 250
    assert book.n_remint == 1 and eng.ledger.entries[-1].data["episode_wallet1"] == wallet[1]


def test_capped_usdt_reentry_baseline_includes_restore_cost_and_excludes_unused_quote(tmp_path, monkeypatch):
    from test_c100_mint_exit_cap import T0, POOL
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    before = book.cash.usd
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 200)
    eng._management.check_slot("main", T0 + 300)
    ep = eng._management.episodes[book.key]
    restored, entry = eng.ledger.entries[-2:]
    assert ep.baseline == pytest.approx(200 + restored.data["swap_cost_usd"])
    assert ep.baseline == pytest.approx(before - ep.wallet1 * eng.u_pair(POOL, T0 + 300)[1])
    value = eng._management.episode_value(book, eng.ctx[POOL], eng.u_pair(POOL, T0 + 300), ep)
    assert ep.baseline - value == pytest.approx(sum(row.data["swap_cost_usd"] + row.data["gas_usd"] for row in (restored, entry)))
