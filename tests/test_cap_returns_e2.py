"""E2 real accounting paths with synthetic RPC/signless broadcaster; no keys, network or transactions."""
from __future__ import annotations

import pytest

from lpbot.chain.rpc import Rpc, RpcError
from lpbot.exec.sender import CapExceeded, Caps, SendGuard, Sender
from test_cap_returns import (ArchiveChain, Clock, DAY0, POOL, _exit_plan, _legacy_tx, _logs_of, _swap_plan, _xfer)
from test_exec_send import E18, USDT, WBNB, usd

WALLET = "0x" + "aa" * 20


def uint(n):
    return f"0x{n:064x}"


class E2Chain(ArchiveChain):
    def __init__(self):
        super().__init__()
        self.latest = {}
        self.latest_down = False
        self.archive_lie = None
        self.unsupported_hash = False
        self.wrong_header = False
        self.failed_receipts = {}
        self.receipt_reads = 0
        self.reads = []
        self.before_receipt = None

    def call(self, method, params):
        if method == "eth_getTransactionReceipt" and params[0] in self.failed_receipts:
            self.receipt_reads += 1
            if self.before_receipt:
                self.before_receipt()
            if self.failed_receipts[params[0]] == "error":
                raise RpcError("synthetic receipt failure")
            return None
        result = super().call(method, params)
        if method == "eth_getBlockByNumber" and self.wrong_header:
            return {**result, "hash": "0x" + "ff" * 32}
        return result

    def eth_call(self, to, data, block="latest", **kwargs):
        if data.startswith("0x70a08231"):
            self.reads.append(("node", block))
            if block == "latest":
                if self.latest_down:
                    raise RpcError("synthetic latest failure")
                if to.lower() in self.latest:
                    return uint(self.latest[to.lower()])
            if isinstance(block, dict) and self.unsupported_hash:
                raise RpcError("unsupported EIP-1898")
        return super().eth_call(to, data, block, **kwargs)

    def eth_call_archive(self, to, data, block):
        self.reads.append(("archive", block))
        if isinstance(block, dict) and self.unsupported_hash:
            raise RpcError("unsupported EIP-1898")
        n = int(block["blockHash"], 16) if isinstance(block, dict) else block
        if self.archive_lie is not None:
            return uint(self.archive_lie if n == 500 else 0)
        return super().eth_call_archive(to, data, block)


class SignlessBroadcaster:
    address = WALLET

    def __init__(self, chain):
        self.chain, self.calls = chain, []

    def broadcast(self, rpc, chain_id, call, gas, gas_price, pre_audit):
        # Synthetic receipt insertion only: never sign or call eth_sendRawTransaction, even on a fake RPC.
        h = uint(10000 + len(self.chain.transactions))
        pre_audit({"tx_hash": h, "nonce": len(self.calls)})
        self.calls.append(call)
        self.chain.remember_transaction(h, self.address, call)
        self.chain.mine(h, _logs_of(call, WALLET))
        return h


def sender(tmp_path, chain=None, clock=None):
    chain, clock = chain or E2Chain(), clock or Clock(DAY0 + 3600)
    chain.clock = clock
    guard = SendGuard(tmp_path / "audit", Caps(), clock=clock)
    return Sender(chain, "bsc", SignlessBroadcaster(chain), guard, usd, armed=True), chain, guard, clock


def own_tx(guard, chain, h="0xa", *, logged=100, actual=40, block=500, spend=190):
    chain.mine(h, [_xfer(USDT, POOL, WALLET, logged * E18)], block=block,
               effects=[_xfer(USDT, POOL, WALLET, actual * E18)])
    _legacy_tx(guard, h, "2026-10-19T00:50:00Z", spend=spend)


def returned(guard):
    return [r for r in guard.records() if r["event"] == "returned"]


def test_false_archive_original_190_40_100_counterexample(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc)
    rpc.pruned, rpc.archive_lie = True, 100 * E18
    assert s.reconcile_returns() == 1
    assert guard.returned_today() == pytest.approx(40)
    assert s.spent_today() == pytest.approx(150)
    with pytest.raises(CapExceeded, match="daily"):
        guard.check(100)  # 190 - 40 + 100 = 250, not the old erroneous 190 - 100 + 100 = 190
    history = [block for _, block in rpc.reads if block != "latest"]
    assert history and all(isinstance(b, dict) and b.get("requireCanonical") is True for b in history)
    assert {b["blockHash"] for b in history} == {uint(500), uint(499)}


def test_same_block_delta_allocated_in_transaction_order_once_across_restart(tmp_path):
    s, rpc, guard, clock = sender(tmp_path)
    # Mine in transaction order, but put the audit records in reverse order.
    rpc.mine("0xa", [_xfer(USDT, POOL, WALLET, 100 * E18)], block=500,
             effects=[_xfer(USDT, POOL, WALLET, 60 * E18)])
    rpc.mine("0xb", [_xfer(USDT, POOL, WALLET, 100 * E18)], block=500,
             effects=[_xfer(USDT, POOL, WALLET, 40 * E18)])
    for h in ["0xb", "0xa"]:
        _legacy_tx(guard, h, "2026-10-19T00:50:00Z", spend=0)
    assert s.reconcile_returns() == 2
    assert [(r["tx_hash"], r["returned_usd"]) for r in returned(guard)] == [("0xa", 100), ("0xb", 0)]
    restarted, _, _, _ = sender(tmp_path, rpc, clock)
    restarted._book_returns("0xb", rpc.call("eth_getTransactionReceipt", ["0xb"]), "2026-10-19")
    assert guard.returned_today() == pytest.approx(100)
    assert returned(guard)[-1]["allocations"][0]["already_allocated"] == str(100 * E18)


def test_receipt_block_hash_must_match_header(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc)
    rpc.wrong_header = True
    s.reconcile_returns()
    assert guard.returned_today() == 0
    assert returned(guard)[-1]["unverified"] == [USDT]
    assert rpc.reads == []


def test_legacy_same_block_credit_is_reserved_without_new_allocation_metadata(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc, h="0xa", actual=80, spend=0)
    own_tx(guard, rpc, h="0xb", actual=20, spend=0)
    guard.audit({"event": "mined", "tx_hash": "0xa", "block": 500, "status": 1})
    guard.audit({"event": "returned", "tx_hash": "0xa", "returned_usd": 80,
                 "transfers": [{"token": USDT, "amount": str(100 * E18)}], "unverified": [],
                 "short": [{"token": USDT, "verified": str(80 * E18)}]})
    assert s.reconcile_returns() == 1
    assert guard.returned_today() == pytest.approx(100)
    assert returned(guard)[-1]["returned_usd"] == pytest.approx(20)


def test_latest_token_balance_caps_correct_historical_increase(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc, actual=80)
    rpc.latest[USDT] = 25 * E18
    s.reconcile_returns()
    assert guard.returned_today() == pytest.approx(25)


def test_unreadable_latest_credits_zero_and_is_not_retried_immediately(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc)
    rpc.latest_down = True
    s.reconcile_returns()
    assert guard.returned_today() == 0 and returned(guard)[-1]["unverified"] == [USDT]
    reads = len(rpc.reads)
    assert s.spent_today() == 190 and len(rpc.reads) == reads


def test_nodes_without_hash_bound_reads_cannot_fall_back_to_numbers(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc)
    rpc.unsupported_hash = True
    s.reconcile_returns()
    assert guard.returned_today() == 0 and returned(guard)[-1]["unverified"] == [USDT]


@pytest.mark.parametrize("failure", ["missing", "error"])
def test_receipt_attempt_is_durable_bounded_and_survives_restart(tmp_path, failure):
    s, rpc, guard, clock = sender(tmp_path)
    own_tx(guard, rpc)
    rpc.failed_receipts["0xa"] = failure

    def check_durable_attempt_before_read():
        attempts = [r for r in guard.records() if r["event"] == "return_recheck_attempt"]
        assert attempts[-1]["attempt"] == rpc.receipt_reads
        assert attempts[-1]["ts"] == clock()

    rpc.before_receipt = check_durable_attempt_before_read
    assert s.spent_today() == 190
    assert rpc.receipt_reads == 1
    assert s.spent_today() == 190 and rpc.receipt_reads == 1
    for attempt in range(2, 5):
        clock.t += 601
        s, _, _, _ = sender(tmp_path, rpc, clock)
        assert s.spent_today() == 190
        assert rpc.receipt_reads == attempt
    clock.t += 601
    s, _, _, _ = sender(tmp_path, rpc, clock)
    assert s.spent_today() == 190 and rpc.receipt_reads == 4
    assert len([r for r in guard.records() if r["event"] == "return_recheck_failed"]) == 4


def test_receipt_rpc_error_does_not_block_actual_exit_execute(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc, spend=0)
    rpc.failed_receipts["0xa"] = "error"
    result = s.execute(_exit_plan(WALLET))
    assert result and len(s.signer.calls) == 1
    assert any(r["event"] == "return_recheck_failed" for r in guard.records())


def test_receipt_rpc_error_does_not_relax_cap_for_next_execute(tmp_path):
    s, rpc, guard, _ = sender(tmp_path)
    own_tx(guard, rpc)
    rpc.failed_receipts["0xa"] = "error"
    with pytest.raises(CapExceeded, match="daily"):
        s.execute(_swap_plan(WALLET, USDT, WBNB, 100 * E18))
    assert s.signer.calls == [] and guard.returned_today() == 0


def test_rpc_archive_preserves_eip1898_object(monkeypatch):
    from lpbot.chain import rpc as module
    payloads = []

    def post(url, payload):
        payloads.append(payload)
        return {"result": uint(40)}

    monkeypatch.setattr(module, "_post", post)
    rpc = Rpc("bsc", use_hyperrpc=False)
    ref = {"blockHash": uint(500), "requireCanonical": True}
    rpc.eth_call(USDT, "0x70a08231", ref)
    rpc.eth_call_archive(USDT, "0x70a08231", ref)
    assert len(payloads) == 2 and all(p["params"][1] == ref for p in payloads)
