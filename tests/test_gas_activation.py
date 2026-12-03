"""PAYBACK-FIX B: timestamped gas estimates match real synthetic ledger actions."""
from copy import deepcopy
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
import yaml

from lpbot.paper import PaperEngine
from lpbot.paper import management
from lpbot.paper.ledger import Ledger
from lpbot.paper.reference import simulate_schedule

from test_c100_mint_exit_cap import AT, POOL, T0, engine, iso
from test_p1_management import cash_case, connect_usdt, managed_engine, move, primary


def schedule(eng, since=AT):
    old = eng.ledger
    ledger = Ledger(old.gas_usd, old.slippage_cap_bps, old.kill_extra_bps,
                    gas_since=since, gas_usd_by_chain={"bsc": .05})
    ledger.books, ledger.entries, ledger.by_pos_id = old.books, old.entries, old.by_pos_id
    eng.ledger = ledger
    return ledger


@pytest.mark.parametrize("since,chain,ts,expected", [
    (None, "bsc", AT, .10), (AT, "bsc", None, .10), (AT, "bsc", AT - 1, .10),
    (AT, "bsc", AT, .05), (AT, "bsc", AT + 1, .05),
    (AT, "robinhood", AT, .10), (AT, "unknown", AT, .10),
])
def test_gas_for_activation_boundary_and_empty_copy(since, chain, ts, expected):
    ledger = Ledger(gas_since=since, gas_usd_by_chain={"bsc": .05})
    ctx = SimpleNamespace(meta=SimpleNamespace(chain=chain))
    assert ledger.gas_for(ctx, ts) == expected
    empty = ledger.empty_copy()
    assert empty.gas_for(ctx, ts) == expected
    assert empty.gas_usd == ledger.gas_usd == .10
    assert empty.books == {} and empty.entries == [] and empty.by_pos_id == {}


@pytest.mark.parametrize("since,expected", [(None, .10), (iso(AT + 1), .10), (iso(AT), .05)])
def test_paper_engine_wires_strategy_gas_schedule(tmp_path, since, expected):
    seed, _, _ = engine(tmp_path, state="pending")
    path = seed.cfg_dir / "strategy.yaml"
    strategy = yaml.safe_load(path.read_text())
    strategy.update(gas_since=since, gas_usd_per_rebalance_by_chain={"bsc": .05})
    path.write_text(yaml.safe_dump(strategy))
    eng = PaperEngine(seed.cfg_dir, seed.source, scales={"k1000": 1000}, arms=["primary"], apply_static_caps=False)
    assert eng.ledger.gas_for(eng.ctx[POOL], AT) == expected


@pytest.mark.parametrize("quote_idx", [0, 1])
@pytest.mark.parametrize("since,ts,gas", [(None, AT, .10), (AT, AT - 1, .10), (AT, AT, .05)])
def test_real_remint_estimate_equals_actual_swap_plus_scheduled_gas(tmp_path, quote_idx, since, ts, gas):
    eng, book, ctx = engine(tmp_path, liquidity=200000, quote_idx=quote_idx)
    ledger = schedule(eng, since)
    prices = eng.u_pair(POOL, ts)
    before = asdict(book), deepcopy(ledger.entries)
    cost = ledger.remint_cost_usd(book, ctx, -200, 200, *prices, ts=ts)
    assert (asdict(book), ledger.entries) == before
    assert cost is not None
    old_cost, old_gas = book.swap_cost + book.gas, book.gas
    entry = ledger.deploy(book, ctx, ts, -200, 200, *prices)
    assert entry.kind == "remint" and entry.data["swap"] is not None
    assert entry.data["gas_usd"] == gas
    assert book.gas - old_gas == pytest.approx(gas)
    assert book.swap_cost + book.gas - old_cost == pytest.approx(cost)
    assert cost == pytest.approx(entry.data["swap_cost_usd"] + gas)


@pytest.mark.parametrize("ts,gas", [(AT - 1, .10), (AT, .05)])
def test_wallet_preview_empty_copy_and_actual_exit_keep_schedule(tmp_path, ts, gas):
    eng, book, ctx = engine(tmp_path, liquidity=200000, state="pending")
    ledger = schedule(eng)
    prices = eng.u_pair(POOL, ts)
    plan = ledger.plan_open_wallet(ctx, ts, -200, 200, *prices, capital=1000)
    assert plan.reason is None and plan.swap is not None
    # This is management's dry wallet path: copied ledger, real quote, then remove the virtual probe.
    dry = ledger.empty_copy()
    probe = dry.add_book(book.key, book.capital)
    dry_entry = dry.open_wallet(probe, ctx, ts, -200, 200, *prices, capital=1000, plan=plan)
    assert dry_entry.data["gas_usd"] == probe.gas == gas
    ctx.rp.remove_virtual(probe.pos_id)
    assert book.state == "pending" and book.gas == 0 and not ledger.entries
    entry = ledger.open_wallet(book, ctx, ts, -200, 200, *prices, capital=1000, plan=plan)
    assert entry.data["gas_usd"] == book.gas == gas
    old_gas = book.gas
    exited = ledger.exit(book, ctx, ts + 1, *prices)
    exit_gas = .05 if ts + 1 >= AT else .10
    assert exited.kind == "exit" and exited.data["gas_usd"] == exit_gas
    assert book.gas - old_gas == pytest.approx(exit_gas)


@pytest.mark.parametrize("since,gas", [(AT + 2, .10), (AT + 1, .05)])
def test_real_cash_settlement_restore_and_reentry_use_scheduled_gas(tmp_path, since, gas):
    eng, book, ctx, usdt, connector, prices = cash_case(tmp_path)
    ledger = schedule(eng, since)
    ts = AT + 1
    old_gas = book.gas
    settled = ledger.settle_to_usdt(book, ctx, ts, usdt, connector, *prices, "test")
    assert settled.kind == "settle_usdt" and settled.data["gas_usd"] == gas
    assert book.gas - old_gas == pytest.approx(gas)
    old_gas = book.gas
    restored = ledger.restore_quote(book, ctx, ts, connector, *prices)
    assert restored.kind == "restore_quote" and restored.data["gas_usd"] == gas
    assert book.gas - old_gas == pytest.approx(gas)
    old_gas = book.gas
    reentered = ledger.deploy(book, ctx, ts, -200, 200, *prices)
    assert reentered.kind == "reenter" and reentered.data["gas_usd"] == gas
    assert book.gas - old_gas == pytest.approx(gas)


@pytest.mark.parametrize("cash", [False, True])
@pytest.mark.parametrize("target_chain,gas_saving", [("bsc", .10), ("robinhood", .05)])
def test_switch_cost_prices_source_conversion_and_target_entry_separately(tmp_path, cash, target_chain, gas_saving):
    eng = managed_engine(tmp_path, backups=1, rules={"exit_asset": {"main": "usdt"}})
    connect_usdt(eng)
    eng.run_until(T0)
    book = primary(eng)
    target = primary(eng, eng.members["main"][1])
    if cash:
        eng._exit_pool(POOL, T0 + 1, "test_exit")
        assert book.cash is not None and not book.loose0 and not book.loose1
    ctx = eng.ctx[target.key.pool]
    ctx.meta = replace(ctx.meta, chain=target_chain)
    ledger = schedule(eng)
    receipts = deepcopy(ledger.entries)
    old = eng._switch_cost(book, target, eng.u_pair(POOL, AT), eng.u_pair(target.key.pool, AT), AT - 1)
    new = eng._switch_cost(book, target, eng.u_pair(POOL, AT), eng.u_pair(target.key.pool, AT), AT)
    # Native path: source exit + target entry. Cash path: source conversion + target entry.
    assert old - new == pytest.approx(gas_saving)
    eng.now = AT
    assert eng._switch_cost(book, target, eng.u_pair(POOL, AT), eng.u_pair(target.key.pool, AT)) == new
    assert ledger.entries == receipts  # Pricing remains a read-only query.


@pytest.mark.parametrize("since,gas", [(AT + 1, .10), (AT, .05)])
def test_management_payback_cost_and_notional_use_same_gas_as_actual_remint(tmp_path, monkeypatch, since, gas):
    eng = managed_engine(tmp_path, rules={"remint": {"oor_wait_s": 0, "payback_max_h": 24}})
    ledger = schedule(eng, since)
    eng.run_until(T0)
    book, ctx = primary(eng), eng.ctx[POOL]
    book.fees_usd += 100
    move(eng, 1000, AT)
    captured = []
    original = management.estimate_payback

    def capture(**kwargs):
        captured.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(management, "estimate_payback", capture)
    invested = eng._management.invested_book(book)
    value = ledger.holdings(invested, ctx, *eng.u_pair(POOL, AT))
    old_gas = book.gas
    eng._management.check_slot("main", AT)
    assert book.n_remint == 1 and len(captured) == 1
    entry, decision = ledger.entries[-1], eng.decisions[-1]
    assert entry.kind == "remint" and entry.data["gas_usd"] == gas
    assert book.gas - old_gas == pytest.approx(gas)
    actual_cost = entry.data["swap_cost_usd"] + gas
    assert captured[0]["cost_usd"] == pytest.approx(actual_cost)
    assert captured[0]["notional"] == pytest.approx(value - entry.data["swap_cost_usd"])
    assert decision["payback"]["cost_usd"] == pytest.approx(actual_cost)


@pytest.mark.parametrize("chain,expected", [("bsc", .20), ("robinhood", .30)])
def test_pa2_reference_uses_action_time_between_swap_rows_and_keeps_first_open_free(chain, expected):
    ledger = Ledger(gas_since=AT, gas_usd_by_chain={"bsc": .05})
    ctx = SimpleNamespace(meta=SimpleNamespace(chain=chain))
    called = []

    def gas_at(ts):
        called.append(ts)
        return ledger.gas_for(ctx, ts)

    # Every remint lies between the two swap rows. The unchanged range makes swap cost zero.
    schedule_rows = [(ts, .9, 1.1) for ts in (AT - 20, AT - 1, AT, AT + 1)]
    result = simulate_schedule([AT - 20, AT + 20], [1., 1.], [0., 0.], [1e9, 1e9], [1., 1.],
                               1000, schedule_rows, .0005, gas_at)
    assert called == [AT - 1, AT, AT + 1]
    assert result["rebalances"] == 3
    assert result["costs"] == pytest.approx(expected)
