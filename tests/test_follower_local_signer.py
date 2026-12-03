"""Tests for `--signer local` (`encfile` encrypted keystore) integration in `lpbot.live.follower`."""
from __future__ import annotations

import pytest

from lpbot.exec.keystore import create_wallet
from lpbot.exec.sender import LocalKeyBroadcaster
from lpbot.live import follower as F
from lpbot.types import PoolMeta, TokenMeta


class _StubRpc:
    def call(self, method: str, params: list):
        if method == "eth_chainId":
            return "0x38"
        raise AssertionError(f"unexpected rpc call: {method}")


def _stub_meta(addr: str) -> PoolMeta:
    t0 = TokenMeta("0x" + "11" * 20, "USDT", 18)
    t1 = TokenMeta("0x" + "22" * 20, "WBNB", 18)
    return PoolMeta("bsc", addr, "pcs_v3", t0, t1, 500, 10, 0)


def test_follower_build_local_signer_with_encfile_keystore(tmp_path, monkeypatch):
    secrets_dir = tmp_path / "secrets"
    record_path = tmp_path / "wallet.record.json"
    rec = create_wallet(record_path, "test-local-1", backend="encfile", secrets_dir=secrets_dir)

    monkeypatch.setattr("lpbot.exec.wallet_cli._rpc", lambda chain, url: _StubRpc())
    monkeypatch.setattr("lpbot.chain.snapshot.pool_meta", lambda rpc, dex, addr: _stub_meta(addr))
    monkeypatch.setattr("lpbot.exec.pricing.OnchainUsd", lambda rpc, chains, metas: object())

    # 1. Dry-run reads public address from WalletRecord without needing --wallet
    dry = F.build(str(tmp_path / "paper"), str(tmp_path / "live"), None, False,
                  signer_kind="local", record=str(record_path))
    assert dry.wallet.lower() == rec.address.lower()
    assert dry.sender is None

    # 2. Armed mode decrypts encfile keystore into LocalKeyBroadcaster inside Sender
    armed = F.build(str(tmp_path / "paper"), str(tmp_path / "live2"), None, True,
                    signer_kind="local", record=str(record_path))
    assert armed.wallet.lower() == rec.address.lower()
    assert armed.sender is not None
    assert isinstance(armed.sender.signer, LocalKeyBroadcaster)
    assert armed.sender.wallet.lower() == rec.address.lower()


def test_follower_build_refuses_missing_wallet_or_record(tmp_path, monkeypatch):
    monkeypatch.delenv("LPBOT_WALLET_RECORD", raising=False)
    monkeypatch.delenv("LPBOT_WALLET_ADDRESS", raising=False)
    monkeypatch.setattr("lpbot.exec.wallet_cli._rpc", lambda chain, url: object())
    monkeypatch.setattr("lpbot.chain.snapshot.pool_meta", lambda rpc, dex, addr: _stub_meta(addr))
    monkeypatch.setattr("lpbot.exec.pricing.OnchainUsd", lambda rpc, chains, metas: object())

    with pytest.raises(SystemExit):
        F.build(str(tmp_path / "paper"), str(tmp_path / "live"), None, True, signer_kind="local")

    with pytest.raises(SystemExit):
        F.build(str(tmp_path / "paper"), str(tmp_path / "live"), None, False, signer_kind="onchainos")
