"""E1 residual cleanup through the real Sender, with isolated in-memory chain outcomes.

No RPC client, Keychain, external signer, or network is used. Each receipt belongs
to one submitted call, and reverted calls never acquire successful approve effects.
"""
from __future__ import annotations

import dataclasses
import json

import pytest
from coincurve import PrivateKey

from lpbot.chain import abi
from lpbot.chain.rpc import RpcError
from lpbot.exec import encode
from lpbot.exec.sender import Caps, CapExceeded, SendFailed, SendGuard, SendPaused, SendRefused, Sender
from lpbot.exec.txsign import address_of
from lpbot.types import Call
from test_exec_send import E18, NPM, ROUTER, USDT, WBNB, FakeChain, _mint_plan, usd


NOW = 1_793_145_600
PAIRS = {(USDT, NPM), (WBNB, NPM)}
PRIVATE = "https://private.invalid/TEST_ONLY_TOKEN_8119"


class Chain(FakeChain):
    def __init__(self):
        super().__init__()
        self.receipts = {}
        self.submitted = {}
        self.preflight_mint_revert = False
        self.sticky_token = None
        self.reads = []

    def call(self, method, params):
        self.reads.append((method, params))
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        if method == "eth_getBlockByNumber":
            block = int(params[0], 16)
            return {"timestamp": hex(NOW), "number": params[0], "hash": "0x" + format(block, "064x"),
                    "parentHash": "0x" + format(block - 1, "064x")}
        return super().call(method, params)

    def eth_call(self, to, data, block="latest", **kwargs):
        if self.preflight_mint_revert and encode.kind_of(data) == "mint":
            raise RpcError("execution reverted: synthetic mint preflight")
        return super().eth_call(to, data, block, **kwargs)

    def settle(self, tx_hash, status=1):
        call, wallet = self.submitted[tx_hash]
        block = 101 + len(self.receipts)
        self.receipts[tx_hash] = {"status": hex(status), "blockNumber": hex(block), "transactionHash": tx_hash,
                                  "blockHash": "0x" + format(block, "064x"), "transactionIndex": "0x0",
                                  "gasUsed": hex(150_000), "effectiveGasPrice": hex(self.gas_price),
                                  "from": wallet, "to": call.to, "logs": []}
        if status != 1:
            return
        decoded = encode.decode_calldata(call.data)
        if decoded.kind == "approve":
            amount = decoded.args["amount"]
            if amount == 0 and call.to.lower() == self.sticky_token:
                amount = 7
            self.allow[(call.to.lower(), decoded.args["spender"])] = amount
        elif decoded.kind == "mint":
            for token in (decoded.args["token0"], decoded.args["token1"]):
                pair = (token, NPM)
                self.allow[pair] = self.allow.get(pair, 0) // 10


class Signer:
    """Audits before its fake send; only known successful receipts apply chain effects."""

    def __init__(self, chain, guard, failure=None):
        self.address = address_of(PrivateKey(bytes.fromhex("43" * 32)))
        self.chain, self.guard, self.failure = chain, guard, failure
        self.attempts = []

    def broadcast(self, rpc, chain_id, call, gas, gas_price, pre_audit):
        tx_hash = "0x" + format(len(self.chain.sent) + 1, "064x")
        decoded = encode.decode_calldata(call.data)
        failure = self.failure if decoded.kind == "mint" else None
        pre_audit({"tx_hash": None if failure == "broadcast_no_hash" else tx_hash,
                   "nonce": len(self.chain.sent), "via": "offline-fake"})
        self.attempts.append({"call": call, "paused": bool(self.guard.paused()), "tx_hash": tx_hash})
        self.chain.sent.append(tx_hash)
        self.chain.submitted[tx_hash] = (call, self.address)
        if failure in ("broadcast", "broadcast_no_hash"):
            raise SendFailed(f"synthetic broadcast uncertainty {PRIVATE}")
        if failure == "signer_exception":
            raise OSError(f"synthetic signer transport failure {PRIVATE}")
        if failure != "no_receipt":
            self.chain.settle(tx_hash, status=0 if failure == "revert" else 1)
            if failure == "malformed_receipt":
                self.chain.receipts[tx_hash].pop("gasUsed")
            elif failure == "wrong_sender":
                self.chain.receipts[tx_hash]["from"] = "0x" + "ee" * 20
        return tx_hash


def sender(directory, *, chain=None, caps=None, failure=None):
    chain = chain or Chain()
    guard = SendGuard(directory, caps or Caps(receipt_timeout_s=0), clock=lambda: NOW)
    signer = Signer(chain, guard, failure)
    return Sender(chain, "bsc", signer, guard, usd, armed=True, sleep=lambda _: None), chain, guard


def scope(s, pairs=PAIRS):
    s.guard.audit({"event": "allowance_scope", "chain": s.chain, "wallet": s.wallet,
                   "pairs": [{"token": token, "spender": spender} for token, spender in sorted(pairs)]})


def revokes(s):
    return [attempt for attempt in s.signer.attempts
            if encode.decode_calldata(attempt["call"].data).kind == "approve"
            and encode.decode_calldata(attempt["call"].data).args["amount"] == 0]


def assert_zero(chain):
    assert all(chain.allow.get(pair, 0) == 0 for pair in PAIRS)


@pytest.mark.parametrize("failure", ["revert", "preflight", "caps"])
def test_known_midplan_failure_cleans_all_declared_pairs_while_remaining_paused(tmp_path, failure):
    caps = Caps(per_day_usd=0.31, receipt_timeout_s=0) if failure == "caps" else Caps(receipt_timeout_s=0)
    s, chain, guard = sender(tmp_path, caps=caps, failure="revert" if failure == "revert" else None)
    chain.preflight_mint_revert = failure == "preflight"
    # The initial principal is $0.10; the two mined approval gas reservations
    # consume $0.30 before the mint's per-call daily check in the caps case.
    plan = _mint_plan(s.wallet, E18 // 20, E18 // 12_000)
    expected = SendFailed if failure == "revert" else CapExceeded if failure == "caps" else SendRefused
    with pytest.raises(expected):
        s.execute(plan)
    assert_zero(chain)
    assert guard.paused() and "residuals=cleared" in guard.paused()
    assert len(revokes(s)) == 2 and all(item["paused"] for item in revokes(s))
    assert not guard.in_flight()
    records = guard.records()
    broadcasts = [row for row in records if row["event"] == "broadcast"]
    assert guard.spent_today() == pytest.approx(sum(row["spend_usd"] for row in broadcasts))
    assert all(row["gas_usd_max"] > 0 for row in broadcasts)
    if failure == "caps":
        assert guard.spent_today() > caps.per_day_usd  # only gas-only revokes cross the exhausted daily limit


def test_plan_cap_refusal_still_clears_existing_declared_allowances_when_day_is_full(tmp_path):
    s, chain, guard = sender(tmp_path, caps=Caps(per_day_usd=100, receipt_timeout_s=0))
    chain.allow.update({pair: 123 for pair in PAIRS})
    guard.audit({"event": "broadcast", "desc": "previously booked capital", "spend_usd": 100})
    with pytest.raises(CapExceeded):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    assert_zero(chain)
    assert len(s.signer.attempts) == len(revokes(s)) == 2
    assert all(item["paused"] for item in revokes(s))
    assert "residuals=cleared" in guard.paused()
    assert guard.spent_today() > 100


@pytest.mark.parametrize("failure", ["broadcast", "no_receipt", "broadcast_no_hash"])
def test_unknown_outcome_only_records_pending_until_receipt_is_resolved(tmp_path, failure):
    s, chain, guard = sender(tmp_path, failure=failure)
    with pytest.raises(SendFailed):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    assert len(s.signer.attempts) == 3 and not revokes(s)
    assert all(chain.allow.get(pair, 0) > 0 for pair in PAIRS)
    pending = [row for row in guard.records() if row["event"] == "residual_pending"]
    assert pending
    assert {(pair["token"], pair["spender"]) for pair in pending[-1]["pairs"]} == PAIRS
    assert "residuals=state_unknown" in guard.paused()
    # The structured residual record, rather than the original exception, is the
    # public alert payload. It must never carry the broadcaster's raw URL/text.
    assert PRIVATE not in json.dumps(pending)
    before = len(chain.sent)
    with pytest.raises(SendPaused):
        guard.resume("direct guard API must not bypass unresolved transactions")
    assert guard.paused()
    with pytest.raises((SendRefused, SendFailed)):
        s.revoke_pending("receipt still unknown")
    assert len(chain.sent) == before and not revokes(s)
    assert guard.in_flight()


@pytest.mark.parametrize("failure", ["signer_exception", "malformed_receipt", "wrong_sender"])
def test_unexpected_broadcast_or_unbound_receipt_never_permits_cleanup_sends(tmp_path, failure):
    s, chain, guard = sender(tmp_path, failure=failure)
    with pytest.raises((SendFailed, KeyError, ValueError)):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    assert len(s.signer.attempts) == 3 and not revokes(s)
    assert guard.paused() and "residuals=state_unknown" in guard.paused()
    tx_hash = s.signer.attempts[-1]["tx_hash"]
    assert any(row["event"] == "residual_pending" for row in guard.records())
    assert not any(row["event"] == "mined" and row.get("tx_hash") == tx_hash for row in guard.records())
    before = len(chain.sent)
    with pytest.raises(SendPaused):
        guard.resume("malformed evidence is still unresolved")
    assert len(chain.sent) == before


def test_restart_manual_revoke_resolves_preaudit_hash_even_without_sent_record(tmp_path):
    s, chain, guard = sender(tmp_path, failure="broadcast")
    with pytest.raises(SendFailed):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    unresolved = guard.in_flight()
    assert len(unresolved) == 1
    tx_hash = unresolved[0]["tx_hash"]
    assert not any(row["event"] == "sent" and row.get("tx_hash") == tx_hash for row in guard.records())
    assert any(row["event"] == "residual_pending" for row in guard.records())
    chain.settle(tx_hash, status=0)
    fresh, _, recovered_guard = sender(tmp_path, chain=chain)
    fresh.revoke_pending("confirmed the recorded broadcast reverted")
    assert_zero(chain)
    assert len(revokes(fresh)) == 2 and all(item["paused"] for item in revokes(fresh))
    assert not recovered_guard.in_flight()
    assert "residuals=cleared" in recovered_guard.paused()
    assert any(row["event"] == "mined" and row.get("tx_hash") == tx_hash for row in recovered_guard.records())


def test_restart_resume_requires_settled_mapping_for_hashless_broadcast_then_cleans_before_resume(tmp_path):
    s, chain, guard = sender(tmp_path, failure="broadcast_no_hash")
    with pytest.raises(SendFailed):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    assert any(row["event"] == "residual_pending" for row in guard.records())
    bid = guard.in_flight()[0]["bid"]
    tx_hash = s.signer.attempts[-1]["tx_hash"]
    chain.settle(tx_hash, status=0)
    fresh, _, recovered_guard = sender(tmp_path, chain=chain)
    before = len(chain.sent)
    with pytest.raises((SendRefused, SendFailed)):
        fresh.resume("missing broadcast hash is still unresolved")
    assert len(chain.sent) == before and recovered_guard.paused()
    fresh.revoke_pending("operator correlated the receipt", settled={bid: tx_hash})
    assert_zero(chain)
    assert recovered_guard.paused() and not recovered_guard.in_flight()
    assert all(item["paused"] for item in revokes(fresh))
    fresh.resume("receipt and zero allowances verified")
    assert not recovered_guard.paused()
    records = recovered_guard.records()
    resumed = max(index for index, row in enumerate(records) if row["event"] == "resume")
    assert all(index < resumed for index, row in enumerate(records) if row["event"] == "broadcast")


def test_sticky_allowance_keeps_pause_and_does_not_skip_other_declared_pairs(tmp_path):
    s, chain, guard = sender(tmp_path, failure="revert")
    chain.sticky_token = USDT
    with pytest.raises(SendFailed):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    assert chain.allow[(USDT, NPM)] == 7
    assert chain.allow[(WBNB, NPM)] == 0
    assert len(revokes(s)) == 2
    assert guard.paused() and "residuals=still_pending" in guard.paused()
    assert any(row["event"] == "residual_pending" for row in guard.records())
    before = len(chain.sent)
    with pytest.raises(SendPaused):
        s.send_call(Call(USDT, encode.enc_approve(NPM, 1)), {}, "ordinary send remains blocked", {(USDT, NPM, 1)})
    assert len(chain.sent) == before


@pytest.mark.parametrize("case", ["nonzero", "token", "spender", "calldata", "native_value"])
def test_revoke_only_rejects_broadening_even_with_forged_caller_allowlist(tmp_path, case):
    s, chain, guard = sender(tmp_path)
    scope(s, {(USDT, NPM)})
    chain.allow[(USDT, NPM)] = 99
    guard.pause("operator hold")
    call, pairs = Call(USDT, encode.enc_approve(NPM, 0)), {(USDT, NPM)}
    if case == "nonzero":
        call = Call(USDT, encode.enc_approve(NPM, 1))
    elif case == "token":
        call, pairs = Call(WBNB, encode.enc_approve(NPM, 0)), {(WBNB, NPM)}
    elif case == "spender":
        call, pairs = Call(USDT, encode.enc_approve(ROUTER, 0)), {(USDT, ROUTER)}
    elif case == "calldata":
        call = Call(NPM, encode.enc_burn(1))
    else:
        call = dataclasses.replace(call, value=1)
    with pytest.raises(SendRefused):
        s.revoke_call(call, pairs, desc="attempted scope expansion")
    assert not chain.sent and guard.paused() and chain.allow[(USDT, NPM)] == 99
    s.revoke_call(Call(USDT, encode.enc_approve(NPM, 0)), {(USDT, NPM)}, desc="legitimate revoke")
    assert chain.allow[(USDT, NPM)] == 0 and guard.paused()
    assert len(revokes(s)) == 1 and revokes(s)[0]["paused"]


@pytest.mark.parametrize("failure", ["preflight", "gas_price", "gas_usd"])
def test_revoke_bypasses_daily_cap_but_retains_preflight_and_gas_limits(tmp_path, failure):
    caps = Caps(per_tx_usd=0.01 if failure == "gas_usd" else 100, per_day_usd=0, receipt_timeout_s=0)
    s, chain, guard = sender(tmp_path, caps=caps)
    scope(s, {(USDT, NPM)})
    chain.allow[(USDT, NPM)] = 99
    guard.pause("operator hold")
    chain.preflight_revert = failure == "preflight"
    chain.gas_price = 50 * 10 ** 9 if failure == "gas_price" else 10 ** 9
    with pytest.raises(SendRefused):
        s.revoke_call(Call(USDT, encode.enc_approve(NPM, 0)), {(USDT, NPM)}, desc="bounded revoke")
    assert not chain.sent and guard.paused() and chain.allow[(USDT, NPM)] == 99
    chain.preflight_revert, chain.gas_price = False, 10 ** 9
    guard.caps = dataclasses.replace(caps, per_tx_usd=100)
    s.revoke_call(Call(USDT, encode.enc_approve(NPM, 0)), {(USDT, NPM)}, desc="limits now satisfied")
    assert chain.allow[(USDT, NPM)] == 0 and guard.paused()
    assert guard.spent_today() > caps.per_day_usd


def test_follower_crash_mark_is_durable_and_resume_cleans_before_new_plan(tmp_path):
    s, chain, guard = sender(tmp_path)
    scope(s)
    chain.allow.update({pair: 99 for pair in PAIRS})
    s.mark_residual_pending("follower_crash", PAIRS)
    assert any(row["event"] == "residual_pending" for row in guard.records())
    fresh, _, recovered_guard = sender(tmp_path, chain=chain)
    fresh.resume("all historical calls resolved and allowance cleanup approved")
    assert_zero(chain)
    assert not recovered_guard.paused()
    assert len(revokes(fresh)) == 2 and all(item["paused"] for item in revokes(fresh))
    fresh.execute(_mint_plan(fresh.wallet, E18, E18 // 1000))
    assert_zero(chain)


def test_restart_adopts_legacy_approval_receipt_before_manual_revoke(tmp_path):
    s, chain, guard = sender(tmp_path)
    tx_hash, bid = "0x" + "ab" * 32, "legacy-approval-bid"
    chain.allow[(USDT, NPM)] = E18
    # Pre-E1 records lack both wallet and spender. The receipt must bind the
    # transaction, token contract and Approval owner before recovering its scope.
    guard.audit({"event": "broadcast", "chain": "bsc", "kind": "approve", "to": USDT,
                 "desc": "old approve", "bid": bid, "tx_hash": tx_hash,
                 "gas_price": 10 ** 9, "spend_usd": 0.15})
    guard.audit({"event": "sent", "bid": bid, "tx_hash": tx_hash, "desc": "old approve"})
    guard.audit({"event": "mined", "bid": bid, "tx_hash": tx_hash, "status": 1, "block": 101,
                 "gas_used": 150_000, "gas_usd": 0.09})
    topic_address = lambda address: "0x" + address[2:].rjust(64, "0")
    chain.receipts[tx_hash] = {
        "transactionHash": tx_hash, "status": "0x1", "blockNumber": "0x65", "from": s.wallet, "to": USDT,
        "gasUsed": hex(150_000), "effectiveGasPrice": hex(10 ** 9),
        "logs": [{"address": USDT, "topics": [abi.topic("Approval(address,address,uint256)"),
                                                 topic_address(s.wallet), topic_address(NPM)],
                  "data": "0x" + format(E18, "064x")}],
    }
    guard.pause("legacy allowance must be checked")
    fresh, _, recovered_guard = sender(tmp_path, chain=chain)
    fresh.revoke_pending("verified legacy approval receipt")
    assert chain.allow[(USDT, NPM)] == 0
    assert len(revokes(fresh)) == 1 and revokes(fresh)[0]["paused"]
    assert recovered_guard.paused() and "residuals=cleared" in recovered_guard.paused()
    adopted = [row for row in recovered_guard.records() if row["event"] == "legacy_approval_adopted"]
    assert len(adopted) == 1 and adopted[0]["tx_hash"] == tx_hash
