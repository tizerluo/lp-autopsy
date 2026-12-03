"""JSON-RPC client: public RPC first, Envio HyperRPC (paid, Keychain token at runtime) as fallback / for logs.

Facts measured 2026-10-15 (verified on-chain spec.md §8 and design spec):
- BSC public RPC (bsc-dataseed) serves NO historical state (eth_call at head-100 -> "missing trie node") and rejects
  address-filtered eth_getLogs; public logs go to bsc-rpc.publicnode.com (ChainCfg.logs_rpc).
- Robinhood public RPC serves ~2,000 blocks of history; eth_getLogs capped at 10k logs; ~1-5 s latency.
- On Robinhood (Arbitrum Orbit) `block.number` inside the EVM is the L1 block; use ArbSys.arbBlockNumber().
- HyperRPC eth_getLogs: up to 50k logs per call; on overflow the error suggests a range -> used as a cursor.
"""
from __future__ import annotations

import json
import time
import urllib.request
from dataclasses import dataclass

from lpbot.chain import secrets

UA = "curl/8.7.1"   # some endpoints 403 the default urllib UA


@dataclass(frozen=True)
class ChainCfg:
    name: str
    public_rpc: str
    hyperrpc_slug: str
    l2_block_via_arbsys: bool
    logs_rpc: str = ""          # public endpoint for eth_getLogs when it differs from public_rpc
    archive_rpc: str = ""       # public endpoint serving historical state (eth_call at an old block), "" = none


CHAINS: dict[str, ChainCfg] = {
    # bsc-dataseed rejects address-filtered eth_getLogs ("limit exceeded", WP3 2026-10-15) -> publicnode for logs
    # bsc-dataseed keeps ~60-120 blocks of state; HyperRPC has no eth_call; Blast's public endpoint serves archive state
    # (2026-10-19: balanceOf at a block 6.5 h old matched the receipt's transfer) -> the cap ledger's late verification
    "bsc": ChainCfg("bsc", "https://bsc-dataseed.bnbchain.org", "bsc", False, "https://bsc-rpc.publicnode.com",
                    "https://bsc-mainnet.public.blastapi.io"),
    "robinhood": ChainCfg("robinhood", "https://rpc.mainnet.chain.robinhood.com", "robinhood", True),
}


class RpcError(RuntimeError):
    pass


def _post(url: str, payload, timeout: float = 60, retries: int = 5):
    data = json.dumps(payload).encode()
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers={"content-type": "application/json", "user-agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except Exception as e:  # noqa: BLE001 - network retry
            last = e
            time.sleep(1.0 * (i + 1))
    raise RpcError(secrets.redact(f"POST failed after {retries} tries: {last!r}"))


class Rpc:
    def __init__(self, chain: str, use_hyperrpc: bool = True):
        self.cfg = CHAINS[chain]
        self.chain = chain
        self._hyper: secrets.SecretUrl | None = None
        self._use_hyper = use_hyperrpc

    # lazily fetch the token so offline code paths never touch Keychain
    @property
    def hyper_url(self) -> secrets.SecretUrl:
        if self._hyper is None:
            tok = secrets.get("hyperrpc")
            self._hyper = secrets.SecretUrl(f"https://{self.cfg.hyperrpc_slug}.rpc.hypersync.xyz/{tok}")
        return self._hyper

    def call(self, method: str, params: list, *, hyper: bool = False):
        url = self.hyper_url.reveal() if hyper else self.cfg.public_rpc
        r = _post(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if "error" in r:
            raise RpcError(secrets.redact(f"{method}: {r['error']}"))
        return r["result"]

    def head(self) -> int:
        return int(self.call("eth_blockNumber", []), 16)

    def eth_call(self, to: str, data: str, block: str | int | dict = "latest", *, from_: str | None = None,
                 value: int = 0, overrides: dict | None = None) -> str:
        """Read-only call. `overrides` = geth-style state override set {addr: {"stateDiff": {slot: value}} | {"balance": hex}}."""
        tag = hex(block) if isinstance(block, int) else block
        tx: dict = {"to": to, "data": data}
        if from_:
            tx["from"] = from_
        if value:
            tx["value"] = hex(value)
        params: list = [tx, tag]
        if overrides:
            params.append(overrides)
        return self.call("eth_call", params)

    def eth_call_archive(self, to: str, data: str, block: int | dict) -> str:
        """Historical eth_call, preserving EIP-1898 blockHash objects without falling back to block numbers.

        The endpoint is still trusted for numeric results; hash binding does not authenticate balance values.
        """
        if not self.cfg.archive_rpc:
            raise RpcError(f"no archive endpoint for {self.chain}")
        r = _post(self.cfg.archive_rpc, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                         "params": [{"to": to, "data": data}, hex(block) if isinstance(block, int) else block]})
        if "error" in r:
            raise RpcError(secrets.redact(f"archive eth_call: {r['error']}"))
        return r["result"]

    def block_header(self, number: int) -> dict:
        return self.call("eth_getBlockByNumber", [hex(number), False])

    def get_logs(self, frm: int, to: int, address: str | list[str], topics: list | None = None,
                 *, hyper: bool | None = None) -> list[dict]:
        """All logs in [frm, to]; adaptive range splitting. HyperRPC by default when enabled."""
        use_h = self._use_hyper if hyper is None else hyper
        url = self.hyper_url.reveal() if use_h else (self.cfg.logs_rpc or self.cfg.public_rpc)
        out: list[dict] = []
        cursor, span = frm, max(1, to - frm + 1)
        while cursor <= to:
            hi = min(to, cursor + span - 1)
            flt = {"fromBlock": hex(cursor), "toBlock": hex(hi), "address": address}
            if topics:
                flt["topics"] = topics
            r = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [flt]})
            if "error" in r:
                msg = str(r["error"].get("message", r["error"]))
                if span > 1:
                    try:   # HyperRPC suggests "[0x..., 0x...]"
                        rng = msg.split("[")[1].split("]")[0].split(",")
                        span = max(1, int(rng[1].strip(), 16) - int(rng[0].strip(), 16) + 1)
                    except Exception:  # noqa: BLE001
                        span = max(1, span // 4)
                    continue
                raise RpcError(secrets.redact(msg))
            out.extend(r["result"])
            cursor = hi + 1
            span = int(span * 1.5) + 1
        return out
