"""E1 R3: strict receipt evidence stays distinct from ordinary cap-accounting records.

All outcomes use the local in-memory Sender fixtures; no RPC client, Keychain or
network is used. Receipt mutation is local to this module's Chain subclass.
"""
from __future__ import annotations

import copy

import pytest

from lpbot.exec import encode
from lpbot.exec.sender import SendFailed, SendPaused
from test_exec_send import E18, _mint_plan
from test_residual_allowance import Chain, PAIRS, revokes, sender


MISSING = object()
BROKEN_RECEIPTS = [
    ("from", MISSING, "missing_from"),
    ("to", MISSING, "missing_to"),
    ("transactionHash", MISSING, "missing_hash"),
    ("from", None, "null_from"),
    ("to", None, "null_to"),
    ("transactionHash", None, "null_hash"),
    ("from", 42, "integer_from"),
    ("to", ["not-an-address"], "list_to"),
    ("transactionHash", {"hash": "not-a-hash"}, "object_hash"),
    ("status", "0x2", "status_2"),
    ("status", None, "null_status"),
    ("status", True, "boolean_status"),
    ("blockNumber", "-0x1", "negative_block"),
    ("blockNumber", None, "null_block"),
    ("blockNumber", True, "boolean_block"),
    ("gasUsed", "-0x1", "negative_gas"),
    ("gasUsed", "0x0", "zero_gas"),
    ("gasUsed", "0x1000000", "gas_over_signed_limit"),
    ("gasUsed", None, "null_gas"),
    ("gasUsed", True, "boolean_gas"),
    ("effectiveGasPrice", "-0x1", "negative_gas_price"),
    ("effectiveGasPrice", "0x0", "zero_gas_price"),
    ("effectiveGasPrice", None, "null_gas_price"),
    ("receipt", None, "null_receipt"),
    ("receipt", ["not-a-receipt"], "list_receipt"),
]


class BrokenReceiptChain(Chain):
    def __init__(self, field, value):
        super().__init__()
        self.field, self.value = field, value
        self.good_receipt = None

    def settle(self, tx_hash, status=1):
        super().settle(tx_hash, status)
        call, _ = self.submitted[tx_hash]
        if encode.kind_of(call.data) != "mint":
            return
        self.good_receipt = copy.deepcopy(self.receipts[tx_hash])
        if self.field == "receipt":
            self.receipts[tx_hash] = copy.deepcopy(self.value)
        elif self.value is MISSING:
            self.receipts[tx_hash].pop(self.field)
        else:
            self.receipts[tx_hash][self.field] = copy.deepcopy(self.value)


def _proofs(guard, attempts):
    records = guard.records()
    proofs = {row["tx_hash"]: row for row in records if row.get("event") == "receipt_bound"}
    broadcasts = {row["tx_hash"]: row for row in records if row.get("event") == "broadcast" and row.get("tx_hash")}
    for attempt in attempts:
        tx_hash = attempt["tx_hash"]
        assert tx_hash in proofs, "a successful call needs durable strict receipt evidence"
        proof = proofs[tx_hash]
        assert proof["version"] == 1 and proof["bid"] == broadcasts[tx_hash]["bid"]
        assert proof["chain"] == "bsc" and proof["wallet"] == broadcasts[tx_hash]["wallet"]
        assert proof["to"] == attempt["call"].to.lower()
        assert type(proof["status"]) is int and proof["status"] in (0, 1)
        assert type(proof["block"]) is int and proof["block"] >= 0
        assert type(proof["gas_used"]) is int and proof["gas_used"] > 0
        assert type(proof["gas_price"]) is int and proof["gas_price"] > 0
    return proofs


@pytest.mark.parametrize("field,value,label", BROKEN_RECEIPTS, ids=[case[2] for case in BROKEN_RECEIPTS])
def test_bad_mint_receipt_stays_unknown_without_mined_or_revoke(tmp_path, field, value, label):
    chain = BrokenReceiptChain(field, value)
    s, _, guard = sender(tmp_path, chain=chain)
    failure = None
    try:
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    except Exception as error:  # older code used raw parse errors; the state contract is what matters here
        failure = error
    assert failure is not None, f"{label} was accepted as a settled mint receipt"
    assert len(s.signer.attempts) == 3 and not revokes(s)
    mint_hash = s.signer.attempts[-1]["tx_hash"]
    records = guard.records()
    assert not any(row["event"] == "mined" and row.get("tx_hash") == mint_hash for row in records)
    assert not any(row["event"] == "receipt_bound" and row.get("tx_hash") == mint_hash for row in records)
    assert guard.paused() and "residuals=state_unknown" in guard.paused()
    assert guard.residual_unknown() and any(row["event"] == "residual_pending" for row in records)
    # Several old parse-error branches already stopped conservatively. The new
    # durable proof contract for the two successful approvals is also required.
    _proofs(guard, s.signer.attempts[:2])

    chain.receipts[mint_hash] = copy.deepcopy(chain.good_receipt)
    fresh, _, recovered = sender(tmp_path, chain=chain)
    fresh.revoke_pending("valid receipt now proves the submitted mint settled")
    assert all(chain.allow.get(pair, 0) == 0 for pair in PAIRS)
    assert len(revokes(fresh)) == 2 and all(attempt["paused"] for attempt in revokes(fresh))
    assert recovered.paused() and not recovered.residual_unknown()
    _proofs(recovered, [s.signer.attempts[-1], *fresh.signer.attempts])


def test_ordinary_reconciliation_cannot_settle_unknown_across_fresh_senders(tmp_path):
    s, chain, guard = sender(tmp_path, failure="wrong_sender")
    with pytest.raises(SendFailed):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    mint_hash = s.signer.attempts[-1]["tx_hash"]
    assert len(chain.sent) == 3 and not revokes(s) and guard.residual_unknown()
    gross = sum(row["spend_usd"] for row in guard.records() if row["event"] == "broadcast")

    accounting, _, accounting_guard = sender(tmp_path, chain=chain)
    assert accounting.spent_today() == pytest.approx(gross)
    # Ordinary E2 reconciliation may book this receipt for its unchanged ledger
    # formula. It must not mint a strict identity-bound recovery proof.
    assert any(row["event"] == "mined" and row.get("tx_hash") == mint_hash for row in accounting_guard.records())
    assert not any(row["event"] == "receipt_bound" and row.get("tx_hash") == mint_hash
                   for row in accounting_guard.records())
    assert accounting_guard.residual_unknown() and not accounting_guard.in_flight()

    recovery, _, recovered = sender(tmp_path, chain=chain)
    before = len(chain.sent)
    with pytest.raises(SendPaused):
        recovery.revoke_pending("ordinary mined accounting is insufficient identity evidence")
    assert len(chain.sent) == before and not revokes(recovery)
    assert recovered.residual_unknown() and recovered.paused()
    with pytest.raises(SendPaused):
        recovered.resume("direct guard resume cannot bypass unknown recovery")

    chain.receipts[mint_hash]["from"] = s.wallet
    final, _, final_guard = sender(tmp_path, chain=chain)
    final.revoke_pending("strict wallet-bound receipt is now available")
    assert all(chain.allow.get(pair, 0) == 0 for pair in PAIRS)
    assert not final_guard.residual_unknown() and final_guard.paused()
    _proofs(final_guard, [s.signer.attempts[-1], *final.signer.attempts])


@pytest.mark.parametrize("receipt_failure", ["missing", "wrong_sender"])
def test_legacy_ordinary_mined_record_without_bound_proof_is_revalidated(tmp_path, receipt_failure):
    s, chain, guard = sender(tmp_path, failure="wrong_sender")
    with pytest.raises(SendFailed):
        s.execute(_mint_plan(s.wallet, E18, E18 // 1000))
    mint_hash = s.signer.attempts[-1]["tx_hash"]
    broadcast = next(row for row in guard.records() if row["event"] == "broadcast" and row.get("tx_hash") == mint_hash)
    good = copy.deepcopy(chain.receipts[mint_hash])
    good["from"] = s.wallet
    # Simulate an earlier version's ordinary resolve_in_flight record. There is
    # intentionally no receipt_bound event, despite the completed cap ledger.
    guard.audit({"event": "mined", "tx_hash": mint_hash, "bid": broadcast["bid"], "status": 1,
                 "block": int(good["blockNumber"], 16), "gas_used": 150_000, "gas_usd": 0.09, "late": True})
    if receipt_failure == "missing":
        chain.receipts[mint_hash] = None
    fresh, _, recovered = sender(tmp_path, chain=chain)
    assert not recovered.in_flight()
    before = len(chain.sent)
    with pytest.raises(SendPaused):
        fresh.revoke_pending("old mined record lacks strict recovery proof")
    assert len(chain.sent) == before and not revokes(fresh)
    assert recovered.paused() and recovered.residual_unknown()

    chain.receipts[mint_hash] = good
    final, _, final_guard = sender(tmp_path, chain=chain)
    final.revoke_pending("legacy record rechecked against a fully bound receipt")
    assert all(chain.allow.get(pair, 0) == 0 for pair in PAIRS)
    assert not final_guard.residual_unknown() and final_guard.paused()
    _proofs(final_guard, [s.signer.attempts[-1], *final.signer.attempts])
