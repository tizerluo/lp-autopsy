"""C100: gate the prospective position's exact exit impact, with causal legacy replay."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import pickle
import shutil
from types import MethodType

import pytest
import yaml

from lpbot import config
from lpbot.paper import BookKey, PaperEngine
from lpbot.paper import ledger as ledger_module
from lpbot.risk import allowed_usd
from lpbot.risk.gates import price_impact_bps
from lpbot.types import FullSnapshot, KillLevel, PoolMeta, PoolState, TokenMeta
from lpbot.v3math import Q96, get_sqrt_ratio_at_tick

POOL = "bsc:0x" + "aa" * 20
RISKY, USD = "0x" + "11" * 20, "0x" + "22" * 20
T0 = 1791763200
AT = T0 + 3600
E18 = 10 ** 18
SINCE = "mint_exit_cost_new_position_since"


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class StaticSource:
    def __init__(self, fee, liquidity, quote_idx):
        tokens = [TokenMeta(RISKY, "RISK", 18), TokenMeta(USD, "USD", 18)]
        if quote_idx == 0:
            tokens.reverse()
        self.pool = PoolMeta("bsc", POOL.split(":")[1], "uni_v3", *tokens, fee, 200 if fee == 10000 else 50, 0)
        self.snap = FullSnapshot(PoolState(1, T0, Q96, 0, liquidity * E18, 0, 0, 0),
                                 {word: 0 for word in range(-4, 5)}, {})

    def pools(self):
        return [POOL]

    def meta(self, key):
        return self.pool

    def initial_snapshot(self, key):
        return self.snap

    def events_until(self, key, ts, after=None):
        return iter(())

    def usd(self, chain, token, ts):
        return 1.0


def engine(tmp_path, *, fee=10000, liquidity=30000, quote_idx=1, state="open", since=AT):
    cfg = tmp_path / "config"
    shutil.copytree(config.CONFIG_DIR, cfg)
    overrides = {
        "chains": {"bsc": {"wrapped_native": "0x" + "ee" * 20, "stables": [USD]}},
        "targets": {"slots": {"main": {"class": "meme", "cap_share": 1, "active": POOL, "backups": []}}},
    }
    for name in ("risk", "strategy"):
        overrides[name] = config.load(name, cfg)
    overrides["risk"]["anchors"] = {}
    overrides["risk"]["caps"][SINCE] = None if since is None else iso(since)
    # Isolate the exit-cost gate from the separate liquidity-share / swap-slippage gates.
    overrides["risk"]["caps"]["max_share_of_inrange_liquidity"] = 1.0
    overrides["strategy"]["rotation"] = {}
    for name, value in overrides.items():
        (cfg / f"{name}.yaml").write_text(yaml.safe_dump(value))
    eng = PaperEngine(cfg, StaticSource(fee, liquidity, quote_idx), scales={"k1000": 1000}, arms=["primary"],
                      sigma_fallback={POOL: 0.01}, apply_static_caps=False)
    eng.ledger.slippage_cap_bps = 1000
    book = eng.ledger.books[BookKey("main", POOL, "primary", "k1000")]
    ctx = eng.ctx[POOL]
    if state != "pending":
        # Mint in range, then move the price outside it until the old position is entirely risky tokens.
        old_tick = 300 if quote_idx == 1 else -300
        ctx.rp.tick, ctx.rp.sqrt_price_x96 = old_tick, get_sqrt_ratio_at_tick(old_tick)
        eng.ledger.open_initial(book, ctx, T0, old_tick - 100, old_tick + 100, *eng.u_pair(POOL, T0))
        ctx.rp.tick, ctx.rp.sqrt_price_x96 = 0, Q96
        if state == "idle":
            eng.ledger.exit(book, ctx, T0 + 1, *eng.u_pair(POOL, AT))
    return eng, book, ctx


def act(eng, book, ctx, t=AT, **cfg_overrides):
    u = eng.u_pair(POOL, t)
    cfg = {**eng.range_cfg("main", "primary", POOL, t), **cfg_overrides}
    eng._decide_and_act(book, ctx, t, u, KillLevel.NONE, cfg, 2 * ctx.rp.liquidity * u[1])
    return eng.decisions[-1]


@pytest.mark.parametrize("since,allowed", [(None, False), (AT + 1, False), (AT, True), (AT - 1, True)])
def test_one_percent_oor_remint_needs_new_position_and_fee_removal(tmp_path, since, allowed):
    eng, book, ctx = engine(tmp_path, since=since)
    assert eng.risk_cfg["caps"]["max_exit_cost_bps_at_mint"] == 100
    assert eng.ledger.exit_cost_bps(book, ctx, *eng.u_pair(POOL, AT)) > 100
    decision = act(eng, book, ctx)
    assert decision["action"] == "remint"
    assert decision["outcome"] == ("remint" if allowed else "refused: cap")
    assert book.n_remint == int(allowed)


def test_shallow_new_position_stays_refused_after_since(tmp_path):
    eng, book, ctx = engine(tmp_path, liquidity=20000)
    u = eng.u_pair(POOL, AT)
    impact = eng.ledger.mint_exit_cost_bps(book, ctx, -200, 200, *u, max_usd=1000)
    assert impact > 100
    assert act(eng, book, ctx)["outcome"] == "refused: cap"
    assert book.n_remint == 0


def test_liquidity_share_cap_sizes_the_exit_quote_before_the_gate(tmp_path):
    eng, book, ctx = engine(tmp_path, liquidity=20000)
    # The full-size prospective position fails, but the production 0.5% share cap deploys only $200.
    eng.risk_cfg["caps"]["max_share_of_inrange_liquidity"] = 0.005
    assert act(eng, book, ctx)["outcome"] == "remint"
    amounts = ctx.rp.position_amounts(book.pos_id)
    assert sum(amount * price for amount, price in zip(amounts, eng.u_pair(POOL, AT))) <= 200


@pytest.mark.parametrize("since", [None, AT])
def test_quarter_percent_in_range_remint_is_unchanged(tmp_path, since):
    eng, book, ctx = engine(tmp_path, fee=2500, liquidity=200000, since=since, state="pending")
    eng.ledger.open_initial(book, ctx, T0, -200, 200, *eng.u_pair(POOL, T0))
    decision = act(eng, book, ctx, lazy_frac=None)
    assert decision["action"] == decision["outcome"] == "remint"
    assert (decision["tick_lower"], decision["tick_upper"]) == (-100, 100)
    assert book.n_remint == 1


@pytest.mark.parametrize("state", ["pending", "open", "idle"])
@pytest.mark.parametrize("quote_idx", [0, 1])
def test_preview_quotes_exact_post_swap_minted_amounts_at_capped_size_without_mutation(
        tmp_path, monkeypatch, state, quote_idx):
    eng, book, ctx = engine(tmp_path, liquidity=200000, state=state, quote_idx=quote_idx)
    if state != "pending":
        book.loose0 += 20 * E18
        book.loose1 += 50 * E18
        book.fees_usd = 200  # accrued fees are never compounded
    u = eng.u_pair(POOL, AT)
    before = (asdict(book), pickle.dumps(ctx.rp.__dict__), deepcopy(eng.ledger.entries))
    calls = []
    original = ledger_module._quote_leg

    def quote(pool_ctx, z, amount, **kwargs):
        calls.append((z, amount))
        return original(pool_ctx, z, amount, **kwargs)

    monkeypatch.setattr(ledger_module, "_quote_leg", quote)
    impact = eng.ledger.mint_exit_cost_bps(book, ctx, -200, 200, *u, max_usd=175)
    preview_exit = calls[-1]
    monkeypatch.undo()
    assert (asdict(book), pickle.dumps(ctx.rp.__dict__), eng.ledger.entries) == before
    if state == "pending":
        eng.ledger.open_initial(book, ctx, AT, -200, 200, *u, capital=175)
    else:
        assert eng.ledger.deploy(book, ctx, AT, -200, 200, *u, max_usd=175).kind in ("remint", "reenter")
    amounts = ctx.rp.position_amounts(book.pos_id)
    ri = 1 - quote_idx
    assert preview_exit == (ri == 0, amounts[ri])
    result = ctx.rp.quote(ri == 0, amounts[ri])
    out = -(result.amount1 if ri == 0 else result.amount0)
    risky_value = amounts[ri] * u[ri]
    total = sum(amount * price for amount, price in zip(amounts, u))
    assert total <= 175
    leg_cost = (1 - out * u[quote_idx] / risky_value) * 1e4
    assert impact == pytest.approx(price_impact_bps(leg_cost, ctx.meta.fee) * risky_value / total)


@pytest.mark.parametrize("state", ["pending", "open", "idle"])
@pytest.mark.parametrize("failure", ["exception", "partial", "unknown_quote_side"])
def test_unquotable_prospective_position_refuses_without_touching_the_book(tmp_path, monkeypatch, state, failure):
    eng, book, ctx = engine(tmp_path, liquidity=200000, state=state)
    if failure == "unknown_quote_side":
        ctx.quote_idx = None
    else:
        original = ctx.rp.quote

        def broken_quote(z, amount, **kwargs):
            if failure == "exception":
                raise ValueError("no exit liquidity")
            result = original(z, amount, **kwargs)
            return replace(result, **{"amount0" if z else "amount1": amount - 1})

        monkeypatch.setattr(ctx.rp, "quote", broken_quote)
    before = asdict(book)
    assert act(eng, book, ctx)["outcome"] == "refused: cap"
    assert asdict(book) == before


def legacy_cap(self, book, ctx, u, inrange_usd, **unused):
    """The unmodified master 50c8a29 _dyn_cap, with new call arguments ignored."""
    caps = {"caps": {k: v for k, v in self.risk_cfg["caps"].items() if k not in ("slot_share", "chain_share")}}
    exit_bps = self.ledger.exit_cost_bps(book, ctx, *u) if book.position is not None else None
    usd, _ = allowed_usd(book.key.slot, book.capital, caps, None, ctx.meta.chain, inrange_usd, exit_bps)
    return usd


@pytest.mark.parametrize("mode", ["null", "missing", "future"])
def test_disabled_or_future_since_preserves_master_decisions_and_full_fingerprint(tmp_path, monkeypatch, mode):
    from test_rotation import T0 as START, _eng, _src

    expected = _eng(tmp_path / "master", _src())
    expected._dyn_cap = MethodType(legacy_cap, expected)
    actual = _eng(tmp_path / "actual", _src())
    if mode == "missing":
        actual.risk_cfg["caps"].pop(SINCE)
    elif mode == "future":
        actual.risk_cfg["caps"][SINCE] = iso(START + 4 * 86400)
    else:
        actual.risk_cfg["caps"][SINCE] = None   # explicit: the deployed config carries a real since (C100 deploy 10-22)

    def forbidden_preview(*args, **kwargs):
        raise AssertionError("disabled C100 must not even quote a new position")

    monkeypatch.setattr(actual.ledger, "mint_exit_cost_bps", forbidden_preview)
    expected.run_until(START + 3 * 86400)
    actual.run_until(START + 3 * 86400)
    assert any(d["action"] == "remint" for d in expected.decisions)
    assert json.dumps(actual.decisions, sort_keys=True) == json.dumps(expected.decisions, sort_keys=True)
    assert actual.fingerprint() == expected.fingerprint()
