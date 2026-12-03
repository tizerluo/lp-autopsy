"""Opt-in E6 latest-block rehearsal; sends only to a verified local Anvil, without keys.

LPBOT_E6_FORK_TESTS=1 uv run pytest -q -s tests/test_exec_fork_e6.py
One public upstream, no provider switching, a 230s deadline plus <=5s process-group cleanup.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from lpbot import config
from lpbot.chain import snapshot
from lpbot.chain.rpc import RpcError
from lpbot.exec import encode
from lpbot.exec.pricing import OnchainUsd
from lpbot.exec.roundtrip import allowance, balance, position
from lpbot.exec.sender import Caps, ImpersonatedBroadcaster, SendGuard, Sender, UrlRpc
from lpbot.live.follower import LiveFollower

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / ".e6"
REPORT = ROOT / "reports/e6-fork-validation.json"
WALLET = os.environ.get("LPBOT_FORK_WALLET", "0x000000000000000000000000000000000000dEaD")
FXU = "0x8768c8969e177575e37435b8295afa2dfb231c86"
REF = "0x36696169c63e42cd08ce11f5deebbcebae652050"
USDT = "0x55d398326f99059ff775485246999027b3197955"
WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
FXI = "0x9b8e987e6fec8cf1380c4dca7071e2c7853aeea1"
UPSTREAM = "https://bsc-dataseed.bnbchain.org"
pytestmark = pytest.mark.skipif(os.environ.get("LPBOT_E6_FORK_TESTS") != "1", reason="opt-in latest-block local E6 fork")


class ForkDeadline(BaseException):
    pass


class LocalRpc(UrlRpc):
    def __init__(self, endpoint):
        assert urlsplit(endpoint).hostname == "127.0.0.1"
        super().__init__("bsc", endpoint)
        self.opener, self.counts, self.verified = build_opener(ProxyHandler({})), {}, False

    def call(self, method, params, *, hyper=False):
        assert not hyper and urlsplit(self.cfg.public_rpc).hostname == "127.0.0.1"
        if method.startswith(("anvil_", "eth_send")):
            assert self.verified, "local Anvil identity required before mutations"
        assert method not in {"eth_sendRawTransaction", "eth_sign", "eth_signTransaction"}
        self.counts[method] = self.counts.get(method, 0) + 1
        request = Request(self.cfg.public_rpc, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                          "params": params}).encode(), {"content-type": "application/json"})
        with self.opener.open(request, timeout=12) as response:
            result = json.loads(response.read())
        if "error" in result:
            raise RpcError(str(result["error"]))
        return result["result"]

    def eth_call_archive(self, to, data, block):
        return self.eth_call(to, data, block)  # never use a production/archive endpoint as fallback


@pytest.fixture
def e6_fork():
    PRIVATE.mkdir(exist_ok=True)
    report = {"schema": "e6-fork-validation-v1", "status": "starting", "stage": "anvil_startup",
              "upstream": "bsc-dataseed.bnbchain.org", "upstream_rpc_calls": None,
              "upstream_rpc_count_note": "Anvil's internal read-only block/state requests are not instrumented; count unknown.",
              "local_transaction_count": 0, "real_transactions": 0, "keychain_accesses": 0}
    started, proc, rpc = time.monotonic(), None, None
    previous_handler = signal.getsignal(signal.SIGALRM)
    def deadline(_signum, _frame):
        raise ForkDeadline("E6 fork exceeded its 230s wall-clock deadline")
    signal.signal(signal.SIGALRM, deadline)
    signal.setitimer(signal.ITIMER_REAL, 230)
    try:
        assert shutil.which("anvil"), "Anvil is unavailable"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with (PRIVATE / "anvil-e6.log").open("w") as output:
            proc = subprocess.Popen(["anvil", "--fork-url", UPSTREAM, "--host", "127.0.0.1", "--port", str(port),
                                     "--accounts", "0", "--silent", "--no-fork-node-info", "--fork-state-by-number",
                                     "--retries", "0", "--timeout", "8000", "--no-storage-caching",
                                     "--cache-path", str(PRIVATE / "anvil-cache")],
                                    cwd=PRIVATE, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        rpc = LocalRpc(f"http://127.0.0.1:{port}")
        while True:
            assert proc.poll() is None, "Anvil exited before becoming ready; see .e6/anvil-e6.log"
            try:
                version = rpc.call("web3_clientVersion", [])
                assert "anvil" in version.lower()
                rpc.verified = True
                break
            except (OSError, RpcError):
                assert time.monotonic() - started < 35, "upstream/fork startup did not finish within 35s"
                time.sleep(0.2)
        report.update(status="running", stage="fork_context", local_anvil_verified=True,
                      fork_block=int(rpc.call("eth_blockNumber", []), 16), chain_id=int(rpc.call("eth_chainId", []), 16),
                      follower_sha256=hashlib.sha256((ROOT / "src/lpbot/live/follower.py").read_bytes()).hexdigest())
        yield rpc, report
    except BaseException as error:
        report.update(status="timeout" if isinstance(error, ForkDeadline) else "failed", error_class=type(error).__name__)
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(2)
            report["anvil_stopped"] = proc.poll() is not None
        if rpc is not None:
            report["local_rpc_calls"] = rpc.counts
            report["local_transaction_count"] = rpc.counts.get("eth_sendTransaction", 0)
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        REPORT.parent.mkdir(exist_ok=True)
        REPORT.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        signal.signal(signal.SIGALRM, previous_handler)


def test_latest_fork_wbnb_to_usdt_ratio_mint_with_zero_allowances(e6_fork, tmp_path):
    rpc, report = e6_fork
    try:
        chains = config.load("chains")
        meta, ref = (snapshot.pool_meta(rpc, "pcs_v3", pool) for pool in (FXU, REF))
        assert {meta.token0.address.lower(), meta.token1.address.lower()} == {USDT, FXI}
        usd = OnchainUsd(rpc, chains, [meta, ref])
        source = PRIVATE / "live-state-copy/live_book.json"
        if not source.exists():
            source = PRIVATE / "live_book.snapshot.json"
        book = json.loads(source.read_text())
        loose = {token.lower(): int(amount) for token, amount in book["loose"].items()}
        assert loose[WBNB] == 118323236970360551 and loose[USDT] == 52181561321810926
        assert book["quote"].lower() == USDT
        before = {token: balance(rpc, token, WALLET) for token in (WBNB, USDT, FXI)}
        assert all(before[token] >= loose[token] for token in before), "latest wallet no longer covers the authorized slot book"
        native = int(rpc.call("eth_getBalance", [WALLET, "latest"]), 16)
        if native < 10**16:
            rpc.call("anvil_setBalance", [WALLET, hex(2 * 10**16)])
        report.update(stage="follower_step", native_gas_topped_up=native < 10**16,
                      slot_raw={label: str(loose[token]) for label, token in (("WBNB", WBNB), ("USDT", USDT), ("FXIon", FXI))})
        live, paper = tmp_path / "live", tmp_path / "paper"
        live.mkdir(); paper.mkdir()
        (live / "live_book.json").write_text(json.dumps(book))
        now = time.time()
        (paper / "live_target.json").write_text(json.dumps({"id": "e6-fork-open", "ts": now, "wall": now, "kind": "open",
            "pool": f"bsc:{FXU}", "active": f"bsc:{FXU}", "tick_lower": -35000, "tick_upper": -34750,
            "flat": False, "halted": False}))
        guard = SendGuard(live, Caps())
        sender = Sender(rpc, "bsc", ImpersonatedBroadcaster(WALLET), guard, usd, armed=True, poll_s=0.1)
        follower = LiveFollower(paper, live, rpc, chains, usd, {f"bsc:{FXU}": meta}, 90, sender,
                                wallet=WALLET, funding_pools=(ref,))
        result = follower.step(armed=True)
        (PRIVATE / "follower-outcome.json").write_text(json.dumps(result, default=str))
        assert result.get("executed"), "E6 follower did not complete; see .e6/follower-outcome.json"
        records = guard.records()
        broadcasts = [record for record in records if record["event"] == "broadcast"]
        mined = [record for record in records if record["event"] == "mined"]
        assert broadcasts and len(broadcasts) == len(mined) and all(record["status"] == 1 for record in mined)
        assert [record["kind"] for record in broadcasts if record["kind"] in {"swap", "mint"}] == ["swap", "swap", "mint"]
        scopes = [record for record in records if record["event"] == "allowance_scope"]
        assert any({"token": WBNB, "spender": chains["bsc"]["router"].lower()} in record["pairs"] for record in scopes)
        assert all(record["spend_usd"] <= 100 + 1e-9 for record in broadcasts) and guard.spent_today() <= 200 + 1e-9
        assert not guard.paused() and not guard.pending_residuals() and not guard.residual_unknown()
        assert not (live / "inflight.json").exists()
        for token in before:
            for spender in (chains["bsc"]["router"], chains["bsc"]["npm"]):
                assert allowance(rpc, token, WALLET, spender) == 0
        after = {token: balance(rpc, token, WALLET) for token in before}
        assert all(after[token] >= before[token] - loose[token] for token in before), "wallet surplus was consumed"
        assert all(follower.book()["loose"][token] == loose[token] + after[token] - before[token] for token in before)
        current = follower.current()
        pos = position(rpc, chains, meta, current["token_id"])
        assert pos.liquidity > 0 and (pos.tick_lower, pos.tick_upper) == (-35000, -34750)
        report.update(status="passed", stage="complete", successful_local_receipts=len(mined),
                      max_tx_spend_usd=max(record["spend_usd"] for record in broadcasts),
                      gross_spend_usd=guard.gross_spent_today(), net_spend_usd=guard.spent_today(),
                      all_allowances_zero=True, source_allowance_scoped=True, wallet_surplus_preserved=True,
                      target_ticks=[-35000, -34750], position_liquidity=str(pos.liquidity))
    except BaseException as error:
        report.update(status="timeout" if isinstance(error, ForkDeadline) else "failed", error_class=type(error).__name__)
        raise
