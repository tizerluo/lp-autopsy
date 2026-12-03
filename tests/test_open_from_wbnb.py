"""E6: USDT-booked slot capital held in WBNB can fund a USDT-quoted open.

Reuses the unchanged C43 environment. Prices are synthetic calibrations of the
reported balances; every balance, quote and send stays in memory.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest
from eth_abi import encode as abi_encode

import lpbot.live.follower as F
import test_cross_quote_open as C43
from lpbot.exec import encode
from lpbot.exec.sender import Caps, CapExceeded, SendGuard, Sender
from lpbot.exec.txbuild import build_swap as REAL_BUILD_SWAP
from lpbot.live import recon
from lpbot.types import PoolMeta, TokenMeta
from test_cross_quote_open import B, E18, FXU, NOW, REF, U, X, env  # noqa: F401 - unchanged offline fixture
from test_residual_allowance import Chain as ResidualChain
from test_residual_allowance import NOW as RECEIPT_NOW
from test_residual_allowance import Signer


SLOT_B = 118_323_236_970_360_551
SLOT_U = 52_181_561_321_810_926
SLOT_X = 35_000_000_000_000_000
WALLET_B = 118_380_000_000_000_000
WALLET_U = 222_478_000_000_000_000
LO, HI = -35000, -34750
D = "0x" + "44" * 20
DU = PoolMeta("bsc", "0x" + "37" * 20, "pcs_v3", TokenMeta(D, "USDC", 18), TokenMeta(U, "USDT", 18), 500, 10, 0)


def _state(env, monkeypatch):
    f, s, wallet = env
    monkeypatch.setitem(C43.PX, B, 728.0)
    monkeypatch.setitem(C43.PX, X, 32.65)
    from lpbot.v3math import get_sqrt_ratio_at_tick
    monkeypatch.setattr(F, "price", lambda rpc, meta: (get_sqrt_ratio_at_tick(-34875), -34875))
    wallet.update({U: WALLET_U, B: WALLET_B, X: SLOT_X})
    book = f.book()
    book.update(quote=U, loose={U: SLOT_U, B: SLOT_B, X: SLOT_X})
    f._write("live_book.json", book)
    f.rpc = SimpleNamespace(call=lambda method, params: hex(10 ** 16))
    return f, s, wallet


def _conversions(sender):
    return [plan for plan in sender.plans if plan.kind == "swap" and plan.pool != FXU.address]


def _value(plan):
    return (plan.a0 * C43.PX[U] + plan.a1 * C43.PX[X]) / E18


def _two_sources(env, monkeypatch, *, book_d=30 * E18, book_b=SLOT_B):
    f, s, wallet = _state(env, monkeypatch)
    monkeypatch.setitem(C43.PX, D, 1.0)
    wallet[D] = 100 * E18  # the excess belongs to the owner, not this slot
    book = f.book()
    book["quote"], book["loose"][D], book["loose"][B] = D, book_d, book_b
    f._write("live_book.json", book)
    f.funding_pools = (REF, DU)  # source order comes from the book, not pool iteration order
    return f, s, wallet


def test_reported_wbnb_capital_converts_then_ratios_and_mints_at_the_target_ticks(env, monkeypatch):
    f, s, wallet = _state(env, monkeypatch)
    before, book = f._balances(FXU), copy.deepcopy(f.book())
    txs, token_id = f.open_at(FXU, LO, HI)
    conversion, ratio, mint = s.plans
    assert token_id == 4242 and [tx["kind"] for tx in txs] == ["swap", "swap", "mint"]
    assert (conversion.pool, conversion.t_in, conversion.t_out, conversion.amount) == (REF.address, B, U, SLOT_B)
    quoted = C43.quote(f.rpc, f.cfg, REF, False, SLOT_B)
    held = SLOT_U / E18 + SLOT_X * C43.PX[X] / E18
    deployable = (held + quoted / E18) * (1 - f.slip / 1e4)
    assert 86.5 < deployable < 87.0
    assert (ratio.pool, ratio.t_in, ratio.t_out) == (FXU.address, U, X)
    assert ratio.amount == C43.to_half(FXU, 0, LO, HI, SLOT_U + quoted, SLOT_X)[1]
    assert (mint.pool, mint.lo, mint.hi) == (FXU.address, LO, HI)
    assert 86.5 < _value(mint) < 87.5
    assert wallet[B] == WALLET_B - SLOT_B
    assert wallet[U] == WALLET_U - SLOT_U and wallet[X] == 0
    # The book debits WBNB conversion input, while both owner surpluses remain outside the slot.
    after = f._balances(FXU)
    applied = recon.book_apply(book, "open", before, after, C43.PX[B] / E18, NOW,
                               {U: mint.a0, X: mint.a1}, {token: C43.usd("bsc", token) for token in (U, B, X)}, None)
    assert applied["loose"].get(B, 0) == applied["loose"].get(U, 0) == applied["loose"].get(X, 0) == 0


@pytest.mark.parametrize("failure", ["no_pool", "no_source_price", "below_min_swap"])
def test_unusable_wbnb_source_refuses_before_any_broadcast(env, monkeypatch, failure):
    f, s, wallet = _state(env, monkeypatch)
    if failure == "no_pool":
        f.funding_pools = ()
    elif failure == "no_source_price":
        f.usd = lambda chain, token: None if token.lower() == B else C43.usd(chain, token)
    else:
        book = f.book()
        book["loose"][B] = int(0.99 / C43.PX[B] * E18)
        f._write("live_book.json", book)
    balances = dict(wallet)
    with pytest.raises(RuntimeError, match="slot holds .* deployable"):
        f.open_at(FXU, LO, HI)
    assert not s.plans and dict(wallet) == balances
    assert not [row for row in s.guard.records() if row["event"] == "broadcast"]


@pytest.mark.parametrize("limiting", ["book", "wallet"])
def test_wbnb_conversion_is_capped_by_both_slot_book_and_live_wallet(env, monkeypatch, limiting):
    f, s, wallet = _state(env, monkeypatch)
    wallet[B] = 2 * SLOT_B if limiting == "book" else SLOT_B * 3 // 4
    available = min(SLOT_B, wallet[B])
    before = wallet[B]
    f.open_at(FXU, LO, HI)
    assert _conversions(s)[0].amount == available
    assert wallet[B] == before - available
    assert all(plan.amount <= available for plan in _conversions(s))


def test_book_quote_precedes_wrapped_native_and_combined_sources_stay_inside_one_budget(env, monkeypatch):
    f, s, wallet = _two_sources(env, monkeypatch)
    f.open_at(FXU, LO, HI)
    first, second = _conversions(s)
    assert [(plan.pool, plan.t_in, plan.t_out) for plan in (first, second)] == [(DU.address, D, U), (REF.address, B, U)]
    assert first.amount == 30 * E18 and wallet[D] == 70 * E18
    held = SLOT_U / E18 + SLOT_X * C43.PX[X] / E18
    spent = first.amount * C43.usd("bsc", D) + second.amount * C43.usd("bsc", B)
    assert spent <= f.budget - held + 1e-9
    assert spent == pytest.approx(f.budget - held)
    assert second.amount <= SLOT_B and wallet[B] == WALLET_B - second.amount
    assert 89.0 < _value(s.plans[-1]) <= 90


def test_duplicate_book_quote_and_wrapped_source_is_planned_only_once(env, monkeypatch):
    f, s, wallet = _state(env, monkeypatch)
    book = f.book()
    book["quote"] = B
    f._write("live_book.json", book)
    f.open_at(FXU, LO, HI)
    conversions = _conversions(s)
    assert len(conversions) == 1 and conversions[0].amount == SLOT_B
    assert wallet[B] == WALLET_B - SLOT_B


def test_source_usd_is_read_once_and_shared_with_the_conversion_plan(env, monkeypatch):
    f, s, wallet = _state(env, monkeypatch)
    reads = []

    def moving_price(chain, token):
        if token.lower() == B:
            reads.append(token)
            return (728.0 if len(reads) == 1 else 7280.0) / E18
        return C43.usd(chain, token)

    f.usd = moving_price
    f.open_at(FXU, LO, HI)
    assert reads == [B]
    assert _conversions(s)[0].amount == SLOT_B and wallet[B] == WALLET_B - SLOT_B


def test_first_book_balance_capture_tracks_wrapped_native_even_when_it_is_not_a_pool_leg(env, monkeypatch):
    f, _, wallet = _state(env, monkeypatch)
    (f.dir / "live_book.json").unlink()
    balances = f._balances(FXU)
    assert set(balances) == {U, B, X, "native"}
    assert balances[B] == wallet[B]


@pytest.mark.parametrize("cap", ["per_tx", "per_day"])
def test_existing_sender_caps_refuse_before_wbnb_conversion(env, monkeypatch, cap):
    f, s, wallet = _state(env, monkeypatch)
    if cap == "per_tx":
        s.guard.caps = Caps(per_tx_usd=80)
    else:
        s.guard.audit({"event": "broadcast", "spend_usd": 30.0, "tx_hash": "0xold"})
    before = dict(wallet)
    with pytest.raises(CapExceeded):
        f.open_at(FXU, LO, HI)
    assert not s.plans and dict(wallet) == before


def test_all_sources_are_planned_before_the_deployable_gate_can_allow_any_send(env, monkeypatch):
    f, s, wallet = _two_sources(env, monkeypatch, book_b=int(10 / 728.0 * E18))
    planned, conversion = [], f._conversion

    def spy(*args, **kwargs):
        result = conversion(*args, **kwargs)
        planned.append((args[1], result[0]))
        return result

    f._conversion = spy
    before = dict(wallet)
    with pytest.raises(RuntimeError, match="slot holds .* deployable"):
        f.open_at(FXU, LO, HI)
    assert [fund for fund, _ in planned] == [D, B] and all(result for _, result in planned)
    assert not s.plans and dict(wallet) == before


def test_real_sender_records_and_clears_the_planned_wbnb_router_allowance(env, monkeypatch, tmp_path):
    f, fake_sender, _ = _state(env, monkeypatch)
    f.open_at(FXU, LO, HI)
    conversion = _conversions(fake_sender)[0]
    amount_out = C43.quote(f.rpc, f.cfg, REF, False, conversion.amount)

    class ConversionChain(ResidualChain):
        def eth_call(self, to, data, block="latest", **kwargs):
            if encode.kind_of(data) == "swap":
                return "0x" + abi_encode(["uint256"], [amount_out]).hex()
            return super().eth_call(to, data, block, **kwargs)

    chain = ConversionChain()
    guard = SendGuard(tmp_path / "real-sender", Caps(receipt_timeout_s=0), clock=lambda: RECEIPT_NOW)
    signer = Signer(chain, guard)
    real = Sender(chain, "bsc", signer, guard, C43.usd, armed=True, sleep=lambda _: None)
    real.native_usd_per_wei = lambda: C43.PX[B] / E18
    plan = REAL_BUILD_SWAP(REF, f.cfg, real.wallet, False, conversion.amount, amount_out, f.slip)
    result = real.execute(plan)
    router = f.cfg["bsc"]["router"].lower()
    scopes = [row for row in guard.records() if row["event"] == "allowance_scope"]
    assert any({"token": B, "spender": router} in row["pairs"] for row in scopes)
    assert [(encode.decode_calldata(item["call"].data).kind) for item in signer.attempts] == ["approve", "swap", "approve"]
    assert encode.decode_calldata(signer.attempts[-1]["call"].data).args["amount"] == 0
    assert real.allowance(B, router) == 0
    assert not guard.paused() and not guard.pending_residuals()
    assert [entry["kind"] for entry in result] == ["approve", "swap"]
    assert all(entry["status"] == 1 for entry in result)
