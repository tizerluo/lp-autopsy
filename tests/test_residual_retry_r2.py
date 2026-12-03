"""E1 R2: a known zero-send refusal must not strand an otherwise retryable action."""
from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest
from eth_abi import encode as abi_encode

from lpbot.chain.rpc import RpcError
from lpbot.exec import encode
from lpbot.exec.sender import Caps, CapExceeded, SendRefused
from lpbot.live.follower import LiveFollower
from lpbot.types import Call, TxPlan
from test_residual_allowance import Chain, NOW, PAIRS, assert_zero, sender
from test_exec_send import E18, NPM, USDT, WBNB, _mint_plan, usd


@pytest.mark.parametrize("failure", ["preflight", "estimate_gas"])
def test_first_call_refusal_with_zero_allowances_leaves_sender_retryable(tmp_path, failure):
    s, chain, guard = sender(tmp_path)
    original = chain.call

    def reject_estimate(method, params):
        if method == "eth_estimateGas":
            raise RpcError("synthetic estimateGas refusal before broadcast")
        return original(method, params)

    if failure == "preflight":
        chain.preflight_revert = True
    else:
        chain.call = reject_estimate
    plan = _mint_plan(s.wallet, E18, E18 // 1000)
    with pytest.raises(SendRefused, match="preflight|estimateGas"):
        s.execute(plan)
    assert not chain.sent and not s.signer.attempts
    assert guard.paused() is None
    assert not guard.pending_residuals() and not guard.residual_unknown()
    cleared = {(r["token"], r["spender"]) for r in guard.records() if r["event"] == "residual_cleared"}
    assert cleared == PAIRS and not any(r["event"] == "pause" for r in guard.records())

    chain.preflight_revert, chain.call = False, original
    assert len(s.execute(plan)) == 3
    assert_zero(chain)
    assert not guard.paused()


def test_plan_cap_refusal_with_zero_allowances_needs_no_operator_resume(tmp_path):
    s, chain, guard = sender(tmp_path, caps=Caps(per_day_usd=0, receipt_timeout_s=0))
    plan = _mint_plan(s.wallet, E18, E18 // 1000)
    with pytest.raises(CapExceeded, match="daily"):
        s.execute(plan)
    assert not chain.sent and not s.signer.attempts
    assert guard.paused() is None and not guard.pending_residuals()
    assert not guard.residual_unknown()
    assert {(r["token"], r["spender"]) for r in guard.records() if r["event"] == "residual_cleared"} == PAIRS
    guard.caps = dataclasses.replace(guard.caps, per_day_usd=100)
    assert len(s.execute(plan)) == 3
    assert_zero(chain)
    assert not guard.paused()


class DecreaseChain(Chain):
    def __init__(self):
        super().__init__()
        self.reject_decrease = True

    def eth_call(self, to, data, block="latest", **kwargs):
        if encode.kind_of(data) == "decrease":
            if self.reject_decrease:
                raise RpcError("execution reverted: Price slippage check")
            return "0x" + abi_encode(["uint256", "uint256"], [1, 1]).hex()
        return super().eth_call(to, data, block, **kwargs)


def test_follower_retries_zero_broadcast_decrease_refusal_107_seconds_later(tmp_path, monkeypatch):
    """Replay the 10-21 failure shape through actual follower -> Sender, without mocking the send guard."""
    from lpbot.live import follower as module
    state, paper = tmp_path / "live", tmp_path / "paper"
    paper.mkdir()
    chain = DecreaseChain()
    s, _, guard = sender(state, chain=chain)
    clock = [NOW]
    pool = "bsc:" + "0x" + "dd" * 20
    target = {"id": "retry-decrease", "pool": pool, "active": pool, "wall": NOW, "ts": NOW,
              "kind": "remint", "tick_lower": -50, "tick_upper": 150, "flat": False, "halted": False}
    (paper / "live_target.json").write_text(json.dumps(target))
    follower = LiveFollower(paper, state, chain, {}, usd, {pool: SimpleNamespace(chain="bsc")}, 90, s,
                            clock=lambda: clock[0])
    follower._save({"pool": pool, "token_id": 7, "tick_lower": -100, "tick_upper": 100})
    follower.verify_current = lambda cur: None
    follower._balances = lambda meta: {USDT: E18, "native": E18}
    follower.book = lambda: {}
    follower._u_native = lambda ch: usd(ch, WBNB)
    follower._u = lambda meta: {}
    follower._pos_tokens = lambda meta, cur: {}
    monkeypatch.setattr(module, "price", lambda *args: (1, 0))
    monkeypatch.setattr(module.recon, "book_apply", lambda *args: {})
    plan = TxPlan("bsc", (Call(NPM, encode.enc_decrease(7, 1, 0, 0, 2**40)),), "rebalance",
                  {"wallet": s.wallet})

    def execute(action, meta, tgt, cur):
        assert action == "rebalance"
        txs = s.execute(plan)
        return txs, {**cur, "tick_lower": -50, "tick_upper": 150}

    follower._execute = execute
    first = follower.step(armed=True)
    assert first["action"] == "rebalance" and not first["executed"] and first["broadcasts"] == 0
    assert not (state / "inflight.json").exists() and not chain.sent
    assert guard.paused() is None and not guard.pending_residuals() and not guard.residual_unknown()
    assert follower.current()["tick_lower"] == -100

    clock[0] += 107
    chain.reject_decrease = False
    retry = follower.step(armed=True)
    assert retry["action"] == "rebalance" and retry["executed"]
    assert len(chain.sent) == 1 and not guard.paused()
    assert not (state / "inflight.json").exists() and follower.current()["tick_lower"] == -50
    assert not any(r["event"] in ("pause", "resume", "residual_pending") for r in guard.records())
