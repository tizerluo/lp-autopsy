"""E1 operator recovery/follower integration: real Sender/guard, synthetic RPC and signless broadcaster."""
from __future__ import annotations

import json

import pytest

from lpbot.exec import encode, wallet_cli
from lpbot.exec.sender import SendGuard, SendPaused, Sender
from lpbot.live.follower import LiveFollower
from lpbot.types import Call
from test_cap_returns_e2 import E2Chain, SignlessBroadcaster, WALLET
from test_exec_send import E18, NPM, USDT, usd


class RecoveryChain(E2Chain):
    pass  # Receipts bind to per-transaction metadata; no default wallet or token destination.


class RecoveryBroadcaster(SignlessBroadcaster):
    def broadcast(self, rpc, chain_id, call, gas, gas_price, pre_audit):
        decoded = encode.decode_calldata(call.data)
        assert decoded.kind == "approve" and decoded.args["amount"] == 0
        h = super().broadcast(rpc, chain_id, call, gas, gas_price, pre_audit)
        self.chain.allow[call.to.lower(), decoded.args["spender"]] = 0
        return h


def seed(state, *, paused=True):
    guard = SendGuard(state)
    guard.audit({"event": "allowance_scope", "chain": "bsc", "wallet": WALLET,
                 "pairs": [{"token": USDT, "spender": NPM}]})
    if paused:
        guard.pause("operator investigation")
    return guard


def configure_cli(monkeypatch, chain, broadcaster):
    from lpbot.chain import snapshot
    from lpbot.exec import keystore, pricing, sender as module
    reads = []
    monkeypatch.setattr(wallet_cli, "_rpc", lambda chain_name, url: reads.append((chain_name, url)) or chain)
    monkeypatch.setattr(snapshot, "pool_meta", lambda *args: object())
    monkeypatch.setattr(pricing, "OnchainUsd", lambda *args: usd)
    monkeypatch.setattr(module, "OnchainosBroadcaster", lambda *args: broadcaster)
    monkeypatch.setattr(module, "ImpersonatedBroadcaster", lambda *args: broadcaster)
    monkeypatch.setattr(keystore.WalletRecord, "load", staticmethod(lambda path: object()))
    monkeypatch.setattr(keystore, "load_key", lambda record: broadcaster)
    return reads


def recovery_args(command, state, signer="onchainos"):
    return [command, "--state", str(state), "--note", "verified by operator", "--chain", "bsc", "--armed",
            "--signer", signer, "--onchainos-address", WALLET, "--record", str(state / "public-wallet.json"),
            "--rpc-url", "http://127.0.0.1:18545"]


@pytest.mark.parametrize("signer", ["onchainos", "impersonate", "local"])
def test_cli_revoke_uses_real_sender_and_retains_pause_and_inflight(tmp_path, monkeypatch, capsys, signer):
    state = tmp_path / "live"
    guard = seed(state)
    marker = state / "inflight.json"
    marker.write_text('{"action":"open","detail":"https://rpc.invalid/DO_NOT_EMIT_CREDENTIAL"}')
    original = marker.read_bytes()
    chain = RecoveryChain()
    chain.allow[USDT, NPM] = 5 * E18
    broadcaster = RecoveryBroadcaster(chain)
    configure_cli(monkeypatch, chain, broadcaster)

    assert wallet_cli.main(recovery_args("send-revoke", state, signer)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "revoked" and report["revoked_transactions"] == 1 and report["paused"]
    assert report["inflight_present"] and report["position_reconciliation_required"]
    assert "manually" in report["notice"] and "DO_NOT_EMIT_CREDENTIAL" not in json.dumps(report)
    assert marker.read_bytes() == original and guard.paused()
    assert chain.allow[USDT, NPM] == 0 and len(broadcaster.calls) == 1
    assert not guard.pending_residuals() and not guard.residual_unknown()


def test_cli_resume_clears_pending_allowance_before_unpausing(tmp_path, monkeypatch, capsys):
    state = tmp_path / "live"
    guard = seed(state)
    chain = RecoveryChain()
    chain.allow[USDT, NPM] = 7 * E18
    broadcaster = RecoveryBroadcaster(chain)
    configure_cli(monkeypatch, chain, broadcaster)

    assert wallet_cli.main(recovery_args("send-resume", state)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["action"] == "resumed" and report["revoked_transactions"] == 1 and not report["paused"]
    assert chain.allow[USDT, NPM] == 0 and not guard.paused()
    events = [row["event"] for row in guard.records()]
    assert events.index("residual_cleared") < events.index("resume")


def test_cli_bare_legacy_resume_stays_offline_but_a_declared_pair_requires_sender(tmp_path, monkeypatch, capsys):
    state = tmp_path / "live"
    guard = SendGuard(state)
    guard.pause("legacy operator pause")
    monkeypatch.setattr(wallet_cli, "_rpc", lambda *args: pytest.fail("must validate connection flags before RPC"))
    assert wallet_cli.main(["send-resume", "--state", str(state), "--note", "checked"]) == 0
    assert capsys.readouterr().out.strip() == "resumed" and not guard.paused()
    guard = seed(state)
    with pytest.raises(SystemExit, match="residual recovery requires"):
        wallet_cli.main(["send-resume", "--state", str(state), "--note", "checked"])
    assert guard.paused()


def test_cli_hashless_broadcast_needs_explicit_bound_settlement_before_revoke(tmp_path, monkeypatch, capsys):
    state = tmp_path / "live"
    guard = seed(state)
    chain = RecoveryChain()
    chain.allow[USDT, NPM] = 9 * E18
    broadcaster = RecoveryBroadcaster(chain)
    configure_cli(monkeypatch, chain, broadcaster)
    guard.audit({"event": "broadcast", "chain": "bsc", "wallet": WALLET, "bid": "unknown-send", "kind": "approve",
                 "to": USDT, "spend_usd": 1, "gas_price": 10**9, "tx_hash": None})
    h = "0x" + "ef" * 32
    chain.remember_transaction(h, WALLET, Call(USDT, encode.enc_approve(NPM, 9 * E18)))
    chain.mine(h, [])
    with pytest.raises(SendPaused, match="not confirmed settled"):
        wallet_cli.main(recovery_args("send-revoke", state))
    assert broadcaster.calls == [] and chain.allow[USDT, NPM] == 9 * E18

    args = recovery_args("send-revoke", state) + ["--settled-tx", f"unknown-send={h}"]
    assert wallet_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["paused"]
    assert len(broadcaster.calls) == 1 and chain.allow[USDT, NPM] == 0 and not guard.in_flight()
    assert any(row.get("event") == "mined" and row.get("tx_hash") == h for row in guard.records())


def test_cli_conflicting_settled_hashes_are_refused_before_rpc(tmp_path, monkeypatch):
    state = tmp_path / "live"
    guard = seed(state)
    monkeypatch.setattr(wallet_cli, "_rpc", lambda *args: pytest.fail("conflicting evidence must not reach RPC"))
    args = recovery_args("send-revoke", state) + ["--settled-tx", "same=" + "0x" + "11" * 32,
                                                   "--settled-tx", "same=" + "0x" + "22" * 32]
    with pytest.raises(SystemExit, match="one consistent transaction hash"):
        wallet_cli.main(args)
    assert guard.paused()


def make_follower(state, paper):
    chain = RecoveryChain()
    broadcaster = RecoveryBroadcaster(chain)
    sender = Sender(chain, "bsc", broadcaster, SendGuard(state), usd, armed=True)
    follower = LiveFollower(paper, state, chain, {}, usd, {}, 90, sender, clock=lambda: 1_800_000_000)
    return follower, broadcaster


def test_follower_restart_records_pending_without_reading_or_disclosing_marker_contents(tmp_path):
    state, paper = tmp_path / "live", tmp_path / "paper"
    guard = seed(state)
    marker = state / "inflight.json"
    marker.write_text('malformed marker https://rpc.invalid/DO_NOT_EMIT_CREDENTIAL')
    original = marker.read_bytes()
    follower, broadcaster = make_follower(state, paper)

    assert follower.step(armed=True)["action"] == "paused"
    assert follower.step(armed=True)["action"] == "paused"
    pending = [r for r in guard.records() if r.get("event") == "residual_pending"]
    assert len(pending) == 1 and pending[0]["reason"] == "follower_inflight_unknown" and pending[0]["unknown"]
    assert pending[0]["pairs"] == [{"token": USDT, "spender": NPM}]
    assert marker.read_bytes() == original and broadcaster.calls == []
    alerts = (state / "live_alerts.log").read_text()
    assert "DO_NOT_EMIT_CREDENTIAL" not in alerts and "https://" not in alerts and "malformed marker" not in alerts
    assert sum(json.loads(line)["kind"] == "residual_pending" for line in alerts.splitlines()) == 1


def test_follower_unsettled_action_records_pending_and_projects_error_alert(tmp_path, monkeypatch):
    from lpbot.chain.rpc import RpcError
    from lpbot.live import follower as module
    state, paper = tmp_path / "live", tmp_path / "paper"
    # A normal active plan has persisted its declaration but has not paused yet.
    guard = seed(state, paused=False)
    follower, broadcaster = make_follower(state, paper)
    pool = "bsc:" + "0x" + "dd" * 20
    follower.metas = {pool: object()}
    follower.target = lambda: {"id": "target-1", "pool": pool, "active": pool, "ts": 1_800_000_000,
                               "wall": 1_800_000_000, "kind": "open", "tick_lower": -100, "tick_upper": 100}
    follower.verify_current = lambda current: None
    follower._balances = lambda meta: {USDT: 50 * E18, "native": E18}
    follower._book_partial = lambda *args: None
    monkeypatch.setattr(module, "price", lambda *args: (1, 0))

    def interrupted(*args):
        guard.audit({"event": "broadcast", "chain": "bsc", "wallet": WALLET, "bid": "interrupted",
                     "kind": "approve", "to": USDT, "tx_hash": None, "spend_usd": 1})
        raise RpcError("https://rpc.invalid/DO_NOT_EMIT_CREDENTIAL original failure detail")

    follower._execute = interrupted
    out = follower.step(armed=True)
    assert not out["executed"] and out["broadcasts"] == 1 and guard.paused()
    pending = [r for r in guard.records() if r.get("event") == "residual_pending"]
    assert pending and pending[-1]["reason"] == "plan_interrupted"
    assert guard.residual_unknown() and (state / "inflight.json").exists() and broadcaster.calls == []
    alerts = (state / "live_alerts.log").read_text()
    assert "https://" not in alerts and "DO_NOT_EMIT_CREDENTIAL" not in alerts and "original failure detail" not in alerts
    assert json.loads(alerts.splitlines()[-1])["error_class"] == "RpcError"
