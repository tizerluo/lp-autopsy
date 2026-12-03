"""Read-only contract review data for M3 (reports/contract-review.md). eth_call / eth_getCode / eth_getStorageAt / eth_getLogs only.

1. Pools: recompute CREATE2 address from (deployer, salt=keccak(token0,token1,fee), canonical init-code hash) -> proves the
   pool runs the canonical audited pool bytecode of that DEX.
2. Tokens: EIP-1967 proxy slots, owner(), paused(), code size, selector scan of (implementation) bytecode for privileged
   functions (pause/blacklist/mint/tax/upgrade/role).
3. Sell tax: read-only state-override simulation (WP5 risk.gates.sell_tax_estimate): give Multicall3 a balance and
   measure what the pool address actually receives from a transfer.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
from eth_abi import encode

from lpbot import config, fixtures_io
from lpbot.chain import abi
from lpbot.chain.rpc import Rpc

INIT_CODE_HASH = {  # canonical v3 pool init code hashes (public constants of the periphery PoolAddress libraries)
    "uni_v3": "0xe34f199b19b2b4f47f68442619d555527d244f78a3297ea89325f843f87b8b54",
    "pcs_v3": "0x6ce8eb472fa82df5469c6ab6d485f17c3ad13c8cd7af59b3d4a8026c5ce0f7e2",
}
SLOT_IMPL = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
SLOT_ADMIN = "0xb53127684a568b3173ae13b9f8a6016e243e63b6e8ee1178d6a717850b5d6103"
SLOT_BEACON = "0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50"
PRIV_SIGS = [
    "pause()", "unpause()", "paused()", "owner()", "transferOwnership(address)", "renounceOwnership()",
    "mint(address,uint256)", "mint(uint256)", "burn(address,uint256)", "burnFrom(address,uint256)",
    "blacklist(address)", "addToBlacklist(address)", "removeFromBlacklist(address)", "isBlacklisted(address)",
    "isBlackListed(address)", "addBlackList(address)", "freeze(address)", "unfreeze(address)",
    "freezeAccount(address,bool)", "setFee(uint256)", "setTaxFee(uint256)", "setBuyTax(uint256)",
    "setSellTax(uint256)", "setFees(uint256,uint256)", "excludeFromFee(address)", "setMaxTxAmount(uint256)",
    "enableTrading()", "openTrading()", "setBots(address[],bool)", "upgradeTo(address)",
    "upgradeToAndCall(address,bytes)", "grantRole(bytes32,address)", "MINTER_ROLE()", "PAUSER_ROLE()",
    "DEFAULT_ADMIN_ROLE()", "seize(address,uint256)", "forceTransfer(address,address,uint256)",
    "setBlocklist(address,bool)", "isBlocked(address)", "addToBlocklist(address)", "accessControlManager()",
    "setAllowList(address)", "allowlist()", "kycRegistry()", "sanctionsList()", "compliance()",
]
TOKENS = {
    "bsc": {"USDT": "0x55d398326f99059ff775485246999027b3197955", "WBNB": "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",
            "FXIon": "0x9b8e987e6fec8cf1380c4dca7071e2c7853aeea1", "QQQB": "0x205812cdbed920aff76c6580abd681a46d11efc7"},
    "robinhood": {"WETH": "0x0bd7d308f8e1639fab988df18a8011f41eacad73", "USDG": "0x5fc5360d0400a0fd4f2af552add042d716f1d168",
                  "CASHCAT": "0x020bfc650a365f8bb26819deaabf3e21291018b4", "WALLET": "0x0339f5459fc690ac85f1782e15782a151b4a9e1b",
                  "SPCX": "0x4a0e65a3eccec6dbe60ae065f2e7bb85fae35eea", "GOOGL": "0x2e0847e8910a9732eb3fb1bb4b70a580adad4fe3",
                  "NVDA": "0xd0601ce157db5bdc3162bbac2a2c8af5320d9eec"},
}
TAX_CHECK = {  # risky token -> M1 stem of a v3 pool where it trades
    ("bsc", "FXIon"): "bsc_0x8768c8969e", ("bsc", "QQQB"): "bsc_0x47bc067222",
    ("robinhood", "CASHCAT"): "robinhood_0xa70fc67c9f", ("robinhood", "WALLET"): "robinhood_0x9501a20bed",
    ("robinhood", "SPCX"): "robinhood_0xc3c9f01714", ("robinhood", "GOOGL"): "robinhood_0x34d0dc122c",
    ("robinhood", "NVDA"): "robinhood_0x62ab521f71",
}


def create2(deployer: str, token0: str, token1: str, fee: int, init_hash: str) -> str:
    salt = abi.keccak_hex(encode(["address", "address", "uint24"], [token0, token1, fee]))
    raw = b"\xff" + bytes.fromhex(deployer[2:]) + bytes.fromhex(salt[2:]) + bytes.fromhex(init_hash[2:])
    return "0x" + abi.keccak_hex(raw)[-40:]


def push4_selectors(code: str) -> set[str]:
    b = bytes.fromhex(code[2:])
    out, i = set(), 0
    while i < len(b):
        op = b[i]
        if op == 0x63:
            out.add("0x" + b[i + 1:i + 5].hex())
        if 0x60 <= op <= 0x7f:
            i += op - 0x5f
        i += 1
    return out


def addr_from_slot(v: str) -> str | None:
    a = "0x" + v[-40:]
    return None if int(a, 16) == 0 else a.lower()


def try_call(rpc, to, sel):
    try:
        return rpc.eth_call(to, abi.selector(sel))
    except Exception:  # noqa: BLE001
        return None


def token_review(rpc: Rpc, name: str, addr: str) -> dict:
    from lpbot.risk import gates
    st = gates.token_status(rpc, addr)
    code = rpc.call("eth_getCode", [addr, "latest"])
    live_impl = st["impl"] or st["beacon_impl"]
    impl_code = rpc.call("eth_getCode", [live_impl, "latest"]) if live_impl else None
    sels = push4_selectors(code) | (push4_selectors(impl_code) if impl_code else set())
    found = sorted(s for s in PRIV_SIGS if abi.selector(s) in sels)

    def owner_of(a):
        r = try_call(rpc, a, "owner()") if a else None
        return abi.dec_address(r) if r and len(r) >= 66 else None

    def is_contract(a):
        return bool(a) and len(rpc.call("eth_getCode", [a, "latest"])) > 2
    owner = owner_of(addr)
    upgrader = owner_of(st["beacon"]) if st["beacon"] else (st["admin"] and (owner_of(st["admin"]) or st["admin"]))
    return {"name": name, "address": addr, "code_bytes": st["code_size"], "is_proxy": st["is_proxy"],
            "proxy_impl": st["impl"], "proxy_admin": st["admin"], "beacon": st["beacon"], "beacon_impl": st["beacon_impl"],
            "upgrade_authority": upgrader, "upgrade_authority_is_contract": is_contract(upgrader),
            "impl_code_bytes": (len(impl_code) // 2 - 1) if impl_code else None, "owner": owner,
            "owner_is_contract": is_contract(owner), "paused": st["paused"], "privileged_selectors": found,
            "baseline": st["baseline"]}


def sell_tax(rpc: Rpc, chain: str, token: str, stem: str) -> dict:
    from lpbot.risk import gates
    _, meta, _ = fixtures_io.m1_pool(stem)
    dec = meta["token0"]["decimals"] if meta["token0"]["address"].lower() == token else meta["token1"]["decimals"]
    tax, reason = gates.sell_tax_estimate(rpc, token, meta["pool"], 10 ** dec)
    return {"pool": meta["pool"], "method": "state-override transfer into pool (1 token)", "tax": tax, "reason": reason}


def main() -> None:
    chains = config.load("chains")
    out = {"pools": [], "tokens": [], "sell_tax": []}
    for ch in ("bsc", "robinhood"):
        rpc = Rpc(ch, use_hyperrpc=False)
        deployer = chains[ch].get("pool_deployer") or chains[ch]["factory"]
        dex = chains[ch]["dex"]
        for ref in [p for p in config.all_pools() if p.chain == ch]:
            m = rpc.eth_call
            t0 = abi.dec_address(m(ref.address, abi.SEL["token0"]))
            t1 = abi.dec_address(m(ref.address, abi.SEL["token1"]))
            fee = abi.dec_uint(m(ref.address, abi.SEL["fee"]))
            exp = create2(deployer, t0, t1, fee, INIT_CODE_HASH[dex])
            out["pools"].append({"chain": ch, "pool": ref.address, "dex": dex, "create2_expected": exp,
                                 "canonical": exp == ref.address})
            print(ch, ref.address, "canonical" if exp == ref.address else f"MISMATCH expected {exp}", flush=True)
        for name, addr in TOKENS[ch].items():
            r = token_review(rpc, name, addr)
            r["chain"] = ch
            out["tokens"].append(r)
            print(ch, name, {k: r[k] for k in ("is_proxy", "beacon", "upgrade_authority", "owner", "paused", "privileged_selectors")}, flush=True)
        for (c2, name), stem in TAX_CHECK.items():
            if c2 != ch:
                continue
            r = sell_tax(rpc, ch, TOKENS[ch][name], stem)
            r.update(chain=ch, token=name)
            out["sell_tax"].append(r)
            print(ch, name, "sell tax", r, flush=True)
    dst = Path(__file__).resolve().parents[2] / "reports" / "contract-review-data.json"
    json.dump(out, open(dst, "w"), indent=1)
    print("wrote", dst)


if __name__ == "__main__":
    sys.exit(main())
