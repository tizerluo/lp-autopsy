"""Send path: signing primitives, key storage, and every guard of exec.sender against a fake chain.
Offline: no network, no real keys (fresh throwaway keys / temp dirs; the Keychain test uses an `lpbot-test-` entry
and deletes it)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys

import pytest
from coincurve import PrivateKey
from eth_abi import encode as abi_encode

from lpbot.exec import encode
from lpbot.exec import keystore as KS
from lpbot.exec.sender import (Caps, CapExceeded, LocalKeyBroadcaster, OnchainosBroadcaster, SendFailed, SendGuard,
                               SendPaused, SendRefused, Sender, call_spend_usd, exact_approval_violations,
                               parse_tx_hash)
from lpbot.exec.txsign import address_of, rlp, sign_legacy
from lpbot.types import Call, TxPlan

USDT = "0x55d398326f99059ff775485246999027b3197955"
WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
NPM = "0x46a15b0b27311cedf172ab29e4f4766fbe7f4364"
ROUTER = "0x13f4ea83d0bd40e75c8222255bc855a974568dd4"
E18 = 10 ** 18
PRICES = {USDT: 1.0 / E18, WBNB: 600.0 / E18}


def usd(chain, token):
    return PRICES.get(token.lower())


# ----------------------------------------------------------------------------- signing primitives
def test_eip155_spec_vector():
    k = PrivateKey(bytes.fromhex("46" * 32))
    s = sign_legacy(k, nonce=9, gas_price=20 * 10 ** 9, gas=21000, to="0x" + "35" * 20, value=E18, data=b"", chain_id=1)
    assert s.raw == ("0xf86c098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a7640000"
                     "8025a028ef61340bd939bc2195fe537567866003e1a15d3c71ff63e1590620aa636276a067cbe9d8997f761a"
                     "ecb703304b3800ccf555c9f3dc64214b297fb1966a3b6d83")
    assert s.hash == "0x33469b22e9f636356c4160a87eb19df52b7412e8eac32a4a55ffe88ea8350788"
    assert address_of(k) == "0x9d8a62f656a8d1615c1294fd71e9cfb3e4855a4f"


def test_rlp_basics():
    assert rlp(b"") == b"\x80" and rlp(0) == b"\x80" and rlp(15) == b"\x0f" and rlp(1024) == b"\x82\x04\x00"
    assert rlp(b"dog") == b"\x83dog" and rlp([b"cat", b"dog"]) == b"\xc8\x83cat\x83dog" and rlp([]) == b"\xc0"
    assert rlp(b"a" * 56)[:2] == b"\xb8\x38"


# ----------------------------------------------------------------------------- key storage
def test_encfile_wallet_roundtrip_perms_and_no_plaintext(tmp_path):
    sd, rec_path = tmp_path / "secrets", tmp_path / "state" / "wallet.json"
    rec = KS.create_wallet(rec_path, "lpbot-unit", "encfile", sd)
    kf, pf = sd / "lpbot-lpbot-unit.key.enc", sd / "lpbot-lpbot-unit.pass"
    assert stat.S_IMODE(sd.stat().st_mode) == 0o700
    assert stat.S_IMODE(kf.stat().st_mode) == 0o600 and stat.S_IMODE(pf.stat().st_mode) == 0o600
    key = KS.load_key(rec)
    assert address_of(key) == rec.address
    hexkey = key.secret.hex()
    for f in [rec_path, kf] + list((tmp_path / "state").iterdir()):
        assert hexkey not in f.read_bytes().decode(errors="ignore")             # never in plaintext on disk
    assert set(json.loads(rec_path.read_text())) == {"address", "backend", "name", "created", "secrets_dir"}
    with pytest.raises(KS.KeyRefusal):
        KS.create_wallet(rec_path, "lpbot-unit", "encfile", sd)                 # never overwrites
    os.chmod(pf, 0o644)
    with pytest.raises(KS.KeyRefusal, match="mode 600"):
        KS.load_key(rec)
    os.chmod(pf, 0o600)
    bad = KS.WalletRecord("0x" + "11" * 20, "encfile", "lpbot-unit", rec.created, str(sd))
    with pytest.raises(KS.KeyRefusal, match="mismatch"):
        KS.load_key(bad)


def test_keystore_has_no_export_and_never_puts_the_key_on_argv():
    src = open(KS.__file__).read()
    assert "def export" not in src
    assert '"-w", hexkey' not in src and "-pass pass:" not in src                # argv-visible secrets


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("security"), reason="macOS Keychain only")
def test_keychain_wallet_roundtrip(tmp_path):
    name = f"lpbot-test-{os.getpid()}"
    try:
        rec = KS.create_wallet(tmp_path / "w.json", name, "keychain")
        assert address_of(KS.load_key(rec)) == rec.address
    finally:
        KS.delete_test_keychain_entry(name)
    r = subprocess.run(["security", "find-generic-password", "-s", KS.KEYCHAIN_SERVICE, "-a", name], capture_output=True)
    assert r.returncode != 0


# ----------------------------------------------------------------------------- fake chain
class FakeChain:
    """Minimal JSON-RPC for the sender: preflight eth_call outputs, gas, nonce, raw-tx sink, receipts, allowances."""

    def __init__(self, chain_id=56):
        self.chain = "bsc"
        self.chain_id = chain_id
        self.sent: list[str] = []
        self.receipt_status = 1
        self.no_receipt = False
        self.allow: dict[tuple[str, str], int] = {}
        self.preflight_revert = False
        self.gas_price = 10 ** 9
        self.sticky_allowance = False
        self.transactions: dict[str, dict] = {}

    def remember_transaction(self, tx_hash, wallet, call):
        """Bind the fake receipt to the transaction this broadcaster actually submitted."""
        self.transactions[tx_hash] = {"transactionHash": tx_hash, "from": wallet.lower(), "to": call.to.lower(),
                                      "status": hex(self.receipt_status), "effectiveGasPrice": hex(self.gas_price)}

    def head(self):
        return 100

    def call(self, method, params):
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_blockNumber":
            return hex(100)
        if method == "eth_estimateGas":
            return hex(200_000)
        if method == "eth_gasPrice":
            return hex(self.gas_price)
        if method == "eth_getTransactionCount":
            return hex(len(self.sent))
        if method == "eth_sendRawTransaction":
            self.sent.append(params[0])
            return "0x" + "00" * 32
        if method == "eth_getTransactionReceipt":
            if self.no_receipt or params[0] not in self.transactions:
                return None
            return {"blockNumber": hex(101), "gasUsed": hex(150_000), "logs": [],
                    **self.transactions[params[0]]}
        raise AssertionError(method)

    def eth_call(self, to, data, block="latest", *, from_=None, value=0, overrides=None):
        sel = data[:10]
        if sel == "0xdd62ed3e":                                             # allowance(owner, spender)
            sp = "0x" + data[-40:]
            return "0x" + hex(self.allow.get((to.lower(), sp), 0))[2:].rjust(64, "0")
        if self.preflight_revert:
            from lpbot.chain.rpc import RpcError
            raise RpcError("eth_call: {'message': 'execution reverted: STF'}")
        kind = encode.kind_of(data)
        if kind == "approve":
            a = encode.decode_calldata(data).args
            self.pending_approve = (to.lower(), a["spender"], a["amount"])
            return "0x" + "0" * 63 + "1"
        if kind == "mint":
            return "0x" + abi_encode(["uint256", "uint128", "uint256", "uint256"], [7, 10 ** 12, 1, 1]).hex()
        if kind == "swap":
            return "0x" + abi_encode(["uint256"], [10 ** 18]).hex()
        return "0x"


class Bcast(LocalKeyBroadcaster):
    """Local signer that also applies an approve's effect to the fake chain's allowance table once mined."""

    def __init__(self, key, fake):
        super().__init__(key)
        self.fake = fake

    def broadcast(self, rpc, chain_id, call, gas, gas_price, pre_audit):
        h = super().broadcast(rpc, chain_id, call, gas, gas_price, pre_audit)
        self.fake.remember_transaction(h, self.address, call)
        if self.fake.receipt_status != 1:
            return h                         # reverted approvals/mints have no state effect
        d = encode.decode_calldata(call.data)
        if d.kind == "approve":
            v = d.args["amount"] if not (self.fake.sticky_allowance and d.args["amount"] == 0) else 5
            self.fake.allow[(call.to.lower(), d.args["spender"])] = v
        elif d.kind == "mint":                                               # mint pulls less than desired
            for t, amt in ((d.args["token0"], d.args["amount0_desired"]), (d.args["token1"], d.args["amount1_desired"])):
                k = (t, NPM)
                if k in self.fake.allow:
                    self.fake.allow[k] = max(0, self.fake.allow[k] - amt * 9 // 10)
        return h


def _sender(tmp_path, fake=None, caps=None, **kw):
    fake = fake or FakeChain()
    key = PrivateKey(bytes.fromhex("42" * 32))
    g = SendGuard(tmp_path / "exec", caps or Caps())
    return Sender(fake, "bsc", Bcast(key, fake), g, usd, armed=True, sleep=lambda s: None, **kw), fake, g


def _mint_plan(wallet, usdt_amt, wbnb_amt):
    calls = [Call(USDT, encode.enc_approve(NPM, usdt_amt)), Call(WBNB, encode.enc_approve(NPM, wbnb_amt)),
             Call(NPM, encode.enc_mint(WBNB, USDT, 500, -100, 100, wbnb_amt, usdt_amt, 0, 0, wallet, 2 ** 40))]
    return TxPlan("bsc", tuple(calls), "open test", {
        "wallet": wallet, "approvals": [{"token": USDT, "spender": NPM, "amount": usdt_amt},
                                        {"token": WBNB, "spender": NPM, "amount": wbnb_amt}]})


# ----------------------------------------------------------------------------- sender guards
def test_unarmed_and_wrong_chain_refuse(tmp_path):
    key = PrivateKey(bytes.fromhex("42" * 32))
    with pytest.raises(SendRefused, match="armed"):
        Sender(FakeChain(), "bsc", key, SendGuard(tmp_path), usd)
    with pytest.raises(SendRefused, match="chain id"):
        Sender(FakeChain(chain_id=1), "bsc", key, SendGuard(tmp_path), usd, armed=True)


def test_plan_executes_with_hash_audited_before_broadcast_and_residual_reset(tmp_path):
    s, fake, g = _sender(tmp_path)
    out = s.execute(_mint_plan(s.wallet, 40 * E18, E18 // 20))            # $40 USDT + $30 WBNB
    assert [o["kind"] for o in out] == ["approve", "approve", "mint"] and all(o["status"] == 1 for o in out)
    recs = g.records()
    bc = [r for r in recs if r["event"] == "broadcast"]
    assert len(fake.sent) == 5 and len(bc) == 5                             # 3 plan txs + 2 approve(0) resets
    assert all(r["tx_hash"] and r["tx_hash"].startswith("0x") for r in bc)
    first_sent = next(i for i, r in enumerate(recs) if r["event"] == "sent")
    assert recs.index(bc[0]) < first_sent                                   # on record before it leaves
    assert {r["token"] for r in recs if r["event"] == "residual"} == {USDT, WBNB}
    assert fake.allow[(USDT, NPM)] == 0 and fake.allow[(WBNB, NPM)] == 0    # zero residual
    mint = next(r for r in bc if r["kind"] == "mint")
    assert mint["spend_usd"] == pytest.approx(70 + mint["gas_usd_max"]) and 0 < mint["gas_usd_max"] < 1
    assert g.spent_today() == pytest.approx(sum(r["spend_usd"] for r in bc))
    assert not g.paused()


def test_per_tx_cap_refuses_before_signing(tmp_path):
    s, fake, g = _sender(tmp_path)
    with pytest.raises(CapExceeded, match="approval worth"):
        s.execute(_mint_plan(s.wallet, 150 * E18, E18 // 100))             # approve of $150 > $100
    assert not fake.sent
    s2, fake2, g2 = _sender(tmp_path / "b")
    with pytest.raises(CapExceeded, match="plan step 2: tx spend"):
        s2.execute(_mint_plan(s2.wallet, 60 * E18, E18 // 12))              # approvals fit, the $110 mint does not
    assert not fake2.sent                                                    # refused before the first approval
    assert any(r.get("stage") == "plan_caps" for r in g2.records())


def test_daily_cap_accumulates_across_plans(tmp_path):
    s, fake, g = _sender(tmp_path, caps=Caps(per_tx_usd=100, per_day_usd=200))
    s.execute(_mint_plan(s.wallet, 50 * E18, E18 // 15))                   # $90 mint
    s.execute(_mint_plan(s.wallet, 50 * E18, E18 // 15))                   # $180 + gas
    n = len(fake.sent)
    assert g.spent_today() > 180
    with pytest.raises(CapExceeded, match="daily"):
        s.execute(_mint_plan(s.wallet, 50 * E18, E18 // 15))
    assert len(fake.sent) == n                                               # third plan never started


def test_exact_approval_rules(tmp_path):
    s, fake, g = _sender(tmp_path)
    w = s.wallet
    unlimited = TxPlan("bsc", (Call(USDT, encode.enc_approve(NPM, 2 ** 256 - 1)),), "x",
                       {"wallet": w, "approvals": [{"token": USDT, "spender": NPM, "amount": 2 ** 256 - 1}]})
    assert any("unlimited" in v for v in exact_approval_violations(unlimited))
    with pytest.raises(SendRefused, match="unlimited"):
        s.execute(unlimited)
    undeclared = TxPlan("bsc", (Call(USDT, encode.enc_approve(NPM, 5 * E18)),), "x", {"wallet": w, "approvals": []})
    with pytest.raises(SendRefused, match="declared"):
        s.execute(undeclared)
    wrong_amt = _mint_plan(w, 10 * E18, E18 // 100)
    wrong_amt.expected["approvals"][0]["amount"] = 11 * E18
    with pytest.raises(SendRefused):
        s.execute(wrong_amt)
    assert not fake.sent


def test_preflight_failure_and_unpriceable_tokens_refuse_without_sending(tmp_path):
    s, fake, g = _sender(tmp_path)
    fake.preflight_revert = True
    with pytest.raises(SendRefused, match="preflight"):
        s.execute(_mint_plan(s.wallet, 10 * E18, E18 // 100))
    assert not fake.sent and any(r["event"] == "refused" and r["stage"] == "preflight" for r in g.records())
    fake.preflight_revert = False
    meme = "0x" + "77" * 20
    with pytest.raises(SendRefused, match="no USD price"):
        call_spend_usd(Call(NPM, encode.enc_mint(meme, USDT, 500, -10, 10, 1, 1, 0, 0, s.wallet, 1)), usd, "bsc", 1e-15)
    with pytest.raises(SendRefused, match="not sendable"):
        call_spend_usd(Call(NPM, encode.enc_positions(1)), usd, "bsc", 1e-15)


def test_onchain_revert_pauses_everything_until_a_noted_resume(tmp_path):
    s, fake, g = _sender(tmp_path)
    fake.receipt_status = 0
    with pytest.raises(SendFailed, match="reverted"):
        s.execute(_mint_plan(s.wallet, 10 * E18, E18 // 100))
    assert "revert" in g.paused() and len(fake.sent) == 1
    fake.receipt_status = 1
    with pytest.raises(SendPaused):
        s.execute(_mint_plan(s.wallet, 10 * E18, E18 // 100))
    assert len(fake.sent) == 1
    with pytest.raises(ValueError):
        g.resume("  ")
    g.resume("checked: synthetic revert in unit test")
    assert not g.paused() and g.records()[-1]["event"] == "resume"
    s.execute(_mint_plan(s.wallet, 10 * E18, E18 // 100))


def test_missing_receipt_and_surviving_residual_pause(tmp_path):
    s, fake, g = _sender(tmp_path, caps=Caps(receipt_timeout_s=0))
    fake.no_receipt = True
    with pytest.raises(SendFailed, match="no receipt"):
        s.execute(_mint_plan(s.wallet, 10 * E18, E18 // 100))
    assert "no receipt" in g.paused()
    s2, fake2, g2 = _sender(tmp_path / "r")
    fake2.sticky_allowance = True                                            # approve(0) does not take
    with pytest.raises(SendFailed, match="residual"):
        s2.execute(_mint_plan(s2.wallet, 10 * E18, E18 // 100))
    assert "residual" in g2.paused()


def test_receipt_query_errors_are_retried_then_pause_without_further_sends(tmp_path):
    """Found on the anvil fork: a receipt lookup that raises must not escape unpaused (the residual reset in the
    plan's finally would then send more transactions on an unknown state)."""
    from lpbot.chain.rpc import RpcError
    s, fake, g = _sender(tmp_path, caps=Caps(receipt_timeout_s=0))
    orig = fake.call

    def call(method, params):
        if method == "eth_getTransactionReceipt":
            raise RpcError("eth_getTransactionReceipt: fork transport error")
        return orig(method, params)
    fake.call = call
    with pytest.raises(SendFailed, match="no receipt"):
        s.execute(_mint_plan(s.wallet, 10 * E18, E18 // 100))
    assert len(fake.sent) == 1 and "no receipt" in g.paused()                 # first approve only, then pause
    assert any(r["event"] == "receipt_query_error" for r in g.records())


def test_gas_price_cap(tmp_path):
    s, fake, g = _sender(tmp_path)
    fake.gas_price = 50 * 10 ** 9
    with pytest.raises(SendRefused, match="gas price"):
        s.execute(_mint_plan(s.wallet, 10 * E18, E18 // 100))
    assert not fake.sent


# ----------------------------------------------------------------------------- onchainos broadcaster
def test_onchainos_broadcaster_passes_exact_calldata_and_fails_closed_without_hash(tmp_path):
    seen = []
    h = "0x" + "ab" * 32

    class R:
        def __init__(self, rc, out):
            self.returncode, self.stdout, self.stderr = rc, out, ""

    def run_ok(cmd, **kw):
        seen.append(cmd)
        fake.remember_transaction(h, addr, Call(cmd[cmd.index("--to") + 1], cmd[cmd.index("--input-data") + 1]))
        fake.sent.append(h)
        return R(0, json.dumps({"ok": True, "data": [{"txHash": h, "orderId": "1"}]}))
    fake = FakeChain()
    addr = address_of(PrivateKey(bytes.fromhex("42" * 32)))
    b = OnchainosBroadcaster(addr, "56", run=run_ok)
    g = SendGuard(tmp_path / "o")
    s = Sender(fake, "bsc", b, g, usd, armed=True, sleep=lambda x: None)
    plan = TxPlan("bsc", (Call(USDT, encode.enc_approve(NPM, 3 * E18)),), "approve",
                  {"wallet": addr, "approvals": [{"token": USDT, "spender": NPM, "amount": 3 * E18}]})
    s.execute(plan)
    cmd = seen[0]
    assert cmd[:3] == ["onchainos", "wallet", "contract-call"] and "--force" not in cmd
    assert cmd[cmd.index("--input-data") + 1] == plan.calls[0].data and cmd[cmd.index("--to") + 1] == USDT
    assert int(cmd[cmd.index("--gas-limit") + 1]) == int(200_000 * 1.25) + 1
    assert any(r.get("tx_hash") == h and r["event"] == "sent" for r in g.records())
    assert parse_tx_hash("not json") is None and parse_tx_hash(json.dumps({"status": "confirming"})) is None
    b2 = OnchainosBroadcaster(addr, "56", run=lambda cmd, **kw: R(0, json.dumps({"status": "confirming"})))
    s2 = Sender(fake, "bsc", b2, SendGuard(tmp_path / "o2"), usd, armed=True, sleep=lambda x: None)
    with pytest.raises(SendFailed, match="broadcast failed, state unknown"):
        s2.execute(plan)
    assert "state unknown" in s2.guard.paused()                              # never auto --force; pause


def test_impersonation_refuses_anything_but_a_local_anvil(tmp_path):
    from lpbot.exec.sender import ImpersonatedBroadcaster, UrlRpc
    b = ImpersonatedBroadcaster("0x" + "b5" * 20)
    call = Call(USDT, encode.enc_approve(NPM, 1))
    remote = UrlRpc("bsc", "https://bsc-dataseed.bnbchain.org")
    with pytest.raises(SendRefused, match="local anvil"):
        b.broadcast(remote, 56, call, 1, 1, lambda x: None)

    class LocalGeth(UrlRpc):
        def call(self, method, params, **kw):
            assert method == "web3_clientVersion"
            return "Geth/v1.14"
    with pytest.raises(SendRefused, match="local anvil"):
        b.broadcast(LocalGeth("bsc", "http://127.0.0.1:8545"), 56, call, 1, 1, lambda x: None)
