"""P1-T2 R2: execute the gated wallet plan and price mixed exit assets honestly."""
from copy import deepcopy
from dataclasses import asdict, replace
import math
import pickle

import pytest

from lpbot.accounting import PoolReplayer
from lpbot.paper.ledger import Ledger
from lpbot.risk.gates import price_impact_bps
from lpbot.types import FullSnapshot, PoolState
from lpbot.v3math import Q96, get_sqrt_ratio_at_tick

from test_c100_mint_exit_cap import POOL, T0, iso
from test_p1_management import connect_usdt, managed_engine, primary


def wallet_case(tmp_path, decimals=(0, 0), quote_idx=1, capital=200, depth=1):
    eng = managed_engine(tmp_path)
    book, ctx = primary(eng), eng.ctx[POOL]
    tokens = [replace(ctx.meta.token0, decimals=decimals[0]), replace(ctx.meta.token1, decimals=decimals[1])]
    if quote_idx == 0:
        tokens.reverse()
    meta = replace(ctx.meta, token0=tokens[0], token1=tokens[1], tick_spacing=10)
    tick = round(math.log(10 ** (meta.token1.decimals - meta.token0.decimals)) / math.log(1.0001))
    sp = get_sqrt_ratio_at_tick(tick)
    liquidity = round(20000 * depth / ((sp / Q96) * 10 ** -meta.token1.decimals))
    word = (tick // 10) >> 8
    snap = FullSnapshot(PoolState(1, T0, sp, tick, liquidity, 0, 0, 0), {w: 0 for w in range(word - 5, word + 6)}, {})
    ctx.meta, ctx.quote_idx, ctx.rp = meta, quote_idx, PoolReplayer(meta, snap)
    book.capital = capital
    eng.risk_cfg["caps"].update(max_share_of_inrange_liquidity=.005, max_exit_cost_bps_at_mint=100,
                                mint_exit_cost_new_position_since=iso(T0))
    return eng, book, ctx


def minted_depth_bps(ctx, amounts, prices):
    """Independent check of C100's fee-stripped risky-leg impact, on actual minted integer amounts."""
    ri = 1 - ctx.quote_idx
    z = ri == 0
    result = ctx.rp.quote(z, amounts[ri])
    consumed, out = (result.amount0, -result.amount1) if z else (result.amount1, -result.amount0)
    assert consumed == amounts[ri]
    cost = (consumed * prices[ri] - out * prices[ctx.quote_idx]) / (consumed * prices[ri]) * 10000
    return price_impact_bps(cost, ctx.meta.fee) * consumed * prices[ri] / sum(a * u for a, u in zip(amounts, prices))


def test_r2_low_precision_wallet_open_rejects_reviewers_rounding_reproduction(tmp_path):
    eng, book, ctx = wallet_case(tmp_path)
    prices = eng.u_pair(POOL, T0)
    legacy = eng.ledger.mint_exit_cost_bps(book, ctx, -100, 100, *prices, max_usd=200, ts=T0)
    assert legacy == pytest.approx(98.5585975, abs=.001)
    # Reviewer's actual wallet path mints (97,97), whose depth-only exit exceeds 100bp.
    dry = Ledger(eng.ledger.gas_usd, eng.ledger.slippage_cap_bps)
    probe = dry.add_book(book.key, 200)
    assert dry.open_wallet(probe, ctx, T0, -100, 100, *prices, capital=200).kind == "open"
    assert ctx.rp.position_amounts(probe.pos_id) == (97, 97)
    assert minted_depth_bps(ctx, (97, 97), prices) == pytest.approx(100.643105, abs=.001)
    ctx.rp.remove_virtual(probe.pos_id)
    eng._check_pool("main", POOL, T0)
    assert book.state == "pending" and eng.decisions[-1]["outcome"] == "refused: cap"


def test_r2_unsold_risk_with_partial_usdt_cash_does_not_get_priced_as_all_cash(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path, backups=1, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    ctx = eng.ctx[POOL]
    def broken(*args, **kwargs):
        raise ValueError("risk leg remains unsold")
    monkeypatch.setattr(ctx.rp, "quote", broken)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    assert book.state == "idle" and book.cash is not None and book.loose0 > 0 and book.loose1 == 0
    unsold_usd = book.loose0 * eng.u_pair(POOL, T0 + 1)[0]
    target = primary(eng, eng.members["main"][1])
    cost = eng._switch_cost(book, target, eng.u_pair(POOL, T0 + 1), eng.u_pair(target.key.pool, T0 + 1), T0 + 1)
    assert cost >= unsold_usd


@pytest.mark.parametrize("decimals", [(0, 0), (0, 6), (6, 0), (6, 18), (18, 6)])
@pytest.mark.parametrize("quote_idx", [0, 1])
@pytest.mark.parametrize("capital", [100, 200])
@pytest.mark.parametrize("threshold", [100, 300])
def test_r2_accepted_wallet_plan_is_actual_mint_below_c100_with_no_second_quote(tmp_path, monkeypatch, decimals, quote_idx, capital, threshold):
    eng, book, ctx = wallet_case(tmp_path, decimals, quote_idx, capital, depth=10)
    eng.risk_cfg["caps"]["max_exit_cost_bps_at_mint"] = threshold
    prices = eng.u_pair(POOL, T0)
    planned = []
    original_plan, original_open = eng.ledger.plan_open_wallet, eng.ledger.open_wallet
    before = asdict(book), pickle.dumps(ctx.rp.__dict__), deepcopy(eng.ledger.entries)

    def plan(*args, **kwargs):
        result = original_plan(*args, **kwargs)
        assert (asdict(book), pickle.dumps(ctx.rp.__dict__), eng.ledger.entries) == before
        planned.append(result)
        return result

    def execute(*args, **kwargs):
        assert len(planned) == 1 and kwargs["plan"] is planned[0]
        def no_more_quotes(*args, **kwargs):
            pytest.fail("execution repeated a swap quote instead of committing the gated plan")
        with monkeypatch.context() as patch:
            patch.setattr(ctx.rp, "quote", no_more_quotes)
            return original_open(*args, **kwargs)

    monkeypatch.setattr(eng.ledger, "plan_open_wallet", plan)
    monkeypatch.setattr(eng.ledger, "open_wallet", execute)
    eng._check_pool("main", POOL, T0)
    if book.state == "pending":
        assert len(planned) == 1 and eng.ledger.wallet_open_exit_cost_bps(ctx, planned[0]) > threshold
        assert eng.decisions[-1]["outcome"] == "refused: cap"
        assert (asdict(book), pickle.dumps(ctx.rp.__dict__)) == before[:2]
        assert threshold == 100  # The 300bp cases exercise successful low-precision execution, too.
        return
    assert book.state == "open"
    actual = ctx.rp.position_amounts(book.pos_id)
    assert actual == planned[0].minted
    observed = minted_depth_bps(ctx, actual, prices)
    assert observed <= threshold + 1e-9
    assert eng.ledger.wallet_open_exit_cost_bps(ctx, planned[0]) == pytest.approx(observed)


def test_r2_wallet_gate_uses_share_capped_amount_and_rejection_is_read_only(tmp_path):
    eng, book, ctx = wallet_case(tmp_path, capital=1000)
    prices = eng.u_pair(POOL, T0)
    old_plan = eng.ledger.plan_open_wallet(ctx, T0, -100, 100, *prices, capital=200)
    assert old_plan.minted == (97, 97)
    before = asdict(book), pickle.dumps(ctx.rp.__dict__)
    eng._check_pool("main", POOL, T0)
    assert eng.decisions[-1]["outcome"] == "refused: cap"
    assert (asdict(book), pickle.dumps(ctx.rp.__dict__)) == before


@pytest.mark.parametrize("failure", ["error", "partial"])
def test_r2_cash_switch_does_not_convert_or_enter_unsold_risk_value(tmp_path, monkeypatch, failure):
    eng = managed_engine(tmp_path, backups=1, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book, ctx = primary(eng), eng.ctx[POOL]
    quote = ctx.rp.quote
    def broken(z, amount, **kwargs):
        if failure == "error":
            raise ValueError("unsold")
        return quote(z, max(1, amount // 2), **kwargs)
    monkeypatch.setattr(ctx.rp, "quote", broken)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    unsold = book.loose0 * eng.u_pair(POOL, T0 + 1)[0]
    assert book.cash is not None and unsold > 400
    target = primary(eng, eng.members["main"][1])
    calls = []
    def conversion(chain, source, dest, value, ts, **kwargs):
        calls.append((source, dest, value, ts))
        return 0.0
    monkeypatch.setattr(eng, "_convert_cost", conversion)
    before = asdict(book), deepcopy(eng.fingerprint())
    cost = eng._switch_cost(book, target, eng.u_pair(POOL, T0 + 1), eng.u_pair(target.key.pool, T0 + 1), T0 + 1)
    assert cost >= unsold
    assert len(calls) == 1 and calls[0][0] == book.cash.token.address
    assert calls[0][2] == book.cash.usd and calls[0][3] == T0 + 1
    assert (asdict(book), eng.fingerprint()) == before


def test_r2_cash_and_native_quote_convert_as_separate_real_balances(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path, backups=1, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book, ctx = primary(eng), eng.ctx[POOL]
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    assert book.cash is not None
    book.loose1 = 100 * 10 ** ctx.meta.token1.decimals
    target = primary(eng, eng.members["main"][1])
    target_ctx = eng.ctx[target.key.pool]
    # A third quote denomination forces BOTH balances through the unchanged conversion-cost policy.
    token = replace(target_ctx.meta.token1, address="0x" + "88" * 20)
    target_ctx.meta = replace(target_ctx.meta, token1=token)
    calls = []
    def conversion(chain, source, dest, value, ts, **kwargs):
        calls.append((source, dest, value))
        return 1.0
    monkeypatch.setattr(eng, "_convert_cost", conversion)
    cost = eng._switch_cost(book, target, eng.u_pair(POOL, T0 + 1), eng.u_pair(target.key.pool, T0 + 1), T0 + 1)
    assert [call[:2] for call in calls] == [(ctx.meta.token1.address, token.address),
                                          (book.cash.token.address, token.address)]
    assert [call[2] for call in calls] == pytest.approx([100.0, book.cash.usd])
    assert cost > 2 + 2 * eng.ledger.gas_usd


def test_r2_cash_switch_keeps_connection_quote_failure_ten_bp_fallback(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path, backups=1, rules={"exit_asset": {"main": "usdt"}})
    connector = connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    assert book.cash is not None and not book.loose0 and not book.loose1
    target = primary(eng, eng.members["main"][1])
    def broken(*args, **kwargs):
        raise ValueError("connection unavailable")
    monkeypatch.setattr(connector.rp, "quote", broken)
    cost = eng._switch_cost(book, target, eng.u_pair(POOL, T0 + 1), eng.u_pair(target.key.pool, T0 + 1), T0 + 1)
    fallback = eng.quote_conversion_fallbacks[-1]
    assert fallback["value_usd"] == book.cash.usd
    assert cost >= book.cash.usd * 10 / 10000 + eng.ledger.gas_usd


def test_r2_pure_cash_switch_retains_previous_cost_and_entry_sizing(tmp_path):
    from lpbot.paper.ledger import _plan_rebalance
    eng = managed_engine(tmp_path, backups=1, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    assert book.cash is not None and not book.loose0 and not book.loose1
    target = primary(eng, eng.members["main"][1])
    ctx = eng.ctx[target.key.pool]
    prices = eng.u_pair(ctx.key, T0 + 1)
    expected = eng._convert_cost(ctx.meta.chain, book.cash.token.address, ctx.meta.token1.address,
                                 book.cash.usd, T0 + 1) + eng.ledger.gas_usd
    plan, ok = _plan_rebalance(ctx, 0, int(book.cash.usd / prices[1]), target.position.tick_lower,
                               target.position.tick_upper, *prices, ts=T0 + 1)
    assert ok
    expected += (0 if plan is None else plan.cost_usd) + eng.ledger.gas_usd
    assert eng._switch_cost(book, target, eng.u_pair(POOL, T0 + 1), prices, T0 + 1) == expected


def test_r2_mixed_cash_switch_unquotable_target_entry_is_full_value_fail_safe(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path, backups=1, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    ctx = eng.ctx[POOL]
    def broken(*args, **kwargs):
        raise ValueError("unquotable leg")
    monkeypatch.setattr(ctx.rp, "quote", broken)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    target = primary(eng, eng.members["main"][1])
    monkeypatch.setattr(eng.ctx[target.key.pool].rp, "quote", broken)
    prices = eng.u_pair(POOL, T0 + 1)
    value = eng.ledger.holdings(book, ctx, *prices)
    assert eng._switch_cost(book, target, prices, eng.u_pair(target.key.pool, T0 + 1), T0 + 1) >= value
