"""Dust prerequisites (design spec): read-only probes for the three kill inputs that have no live source yet.

    uv run python scripts/dust_inputs.py [--out ../m4/dust_inputs]

1. stable_prices  - USD price of each slot stable (USDT on BSC, USDG on Robinhood) from deep stable/stable pools
                    (median over several references) -> kill.stable_depeg_alert / stable_depeg_exit.
2. gas_ratio      - eth_gasPrice / baseline per chain; baseline = median of eth_feeHistory(1024 blocks) base+p50 tip,
                    floored at the chain's minimum price -> kill.gas_spike_x.
3. top10_pct      - meme tokens only (CASHCAT, WALLET): top-10 holder share of circulating supply, rebuilt from all
                    Transfer logs (HyperRPC); pools, the zero/dead address and the token itself are excluded
                    -> kill.top10_holder_jump_pp_1h.

Kept outside src/ on purpose: the M4a paper acceptance freezes src/ + config/ (pre-registration). The runner is wired to
these inputs at the start of the dust stage, as a logged change. Everything here is eth_call / eth_getLogs only.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

from eth_abi import encode

from lpbot.chain import abi
from lpbot.chain.rpc import Rpc, _post

Q96 = 2 ** 96
ZERO = "0x" + "0" * 40
DEAD = {ZERO, "0x000000000000000000000000000000000000dead"}
TRANSFER = abi.topic("Transfer(address,address,uint256)")

# stable -> list of (pool, stable_is_token0, ref_decimals, stable_decimals); refs are other USD stables
STABLE_REFS = {
    "bsc:USDT": [("0x92b7807bf19b7dddf89b706143896d05228f3121", None),     # USDT/USDC 0.01 % pcs v3
                 ("0x9c4ee895e4f6ce07ada631c508d1306db7502cce", None)],    # USDT/USD1 0.01 % pcs v3
    "robinhood:USDG": [("0x090f2f033c16fe92e28f0204435590548aedc3f0", None)],  # U/USDG 0.01 % pcs v3 (Robinhood)
}
# second, independent USDG reference: ETH priced on both chains (USDG/WETH on Robinhood vs ETH/USDT on BSC x USDT price)
XCHAIN_ETH = {"robinhood": ("0x69bfaf19c9f377bb306a89aed9f6b07e2c1a8d9a", "0x0bd7d308f8e1639fab988df18a8011f41eacad73"),
              "bsc": ("0xbe141893e4c6ad9272e8c04bab7e6a10604501a5", "0x2170ed0880ac9a755fd29b2688956bd959f933f8")}
STABLE_ADDR = {"bsc:USDT": "0x55d398326f99059ff775485246999027b3197955",
               "robinhood:USDG": "0x5fc5360d0400a0fd4f2af552add042d716f1d168"}
GAS_FLOOR_WEI = {"bsc": 50_000_000, "robinhood": 10_000_000}               # 0.05 / 0.01 gwei
MEME = {"robinhood:CASHCAT": "0x020bfc650a365f8bb26819deaabf3e21291018b4",
        "robinhood:WALLET": "0x0339f5459fc690ac85f1782e15782a151b4a9e1b"}
UNI_FACTORY = {"robinhood": "0x1f7d7550b1b028f7571e69a784071f0205fd2efa", "bsc": "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865"}


def _call(rpc: Rpc, to: str, sig: str, types: list[str] | None = None, args: list | None = None) -> str:
    return rpc.eth_call(to, abi.selector(sig) + (encode(types, args).hex() if types else ""))


def _u(ret: str) -> int:
    return int(ret, 16)


def _addr(ret: str) -> str:
    return "0x" + ret[-40:].lower()


# ----------------------------------------------------------------------------------------------- 1. stable prices
def pool_price_of(rpc: Rpc, pool: str, token: str) -> float:
    """Price of `token` in units of the pool's other token (decimals adjusted), from slot0."""
    t0 = _addr(_call(rpc, pool, "token0()"))
    t1 = _addr(_call(rpc, pool, "token1()"))
    d0 = _u(_call(rpc, t0, "decimals()"))
    d1 = _u(_call(rpc, t1, "decimals()"))
    sp = _u(_call(rpc, pool, "slot0()")[:66])
    p1_per_0 = (sp / Q96) ** 2 * 10 ** (d0 - d1)          # token1 per token0
    return p1_per_0 if token.lower() == t0 else 1.0 / p1_per_0


def stable_prices(rpc_by_chain: dict[str, Rpc]) -> dict[str, dict]:
    out = {}
    for key, refs in STABLE_REFS.items():
        chain = key.split(":")[0]
        px = [pool_price_of(rpc_by_chain[chain], p, STABLE_ADDR[key]) for p, _ in refs]
        out[key] = {"refs": dict(zip([p for p, _ in refs], px))}
    usdt = statistics.median(out["bsc:USDT"]["refs"].values())
    eth_usdt = pool_price_of(rpc_by_chain["bsc"], *XCHAIN_ETH["bsc"])          # USDT per ETH
    eth_usdg = pool_price_of(rpc_by_chain["robinhood"], *XCHAIN_ETH["robinhood"])  # USDG per ETH
    out["robinhood:USDG"]["refs"]["xchain_eth"] = eth_usdt * usdt / eth_usdg
    for v in out.values():
        v["price"] = statistics.median(v["refs"].values())
    return out


# ----------------------------------------------------------------------------------------------- 2. gas ratio
def gas_ratio(rpc: Rpc, chain: str) -> dict:
    cur = int(rpc.call("eth_gasPrice", []), 16)
    fh = rpc.call("eth_feeHistory", [hex(1024), "latest", [50]])
    base = [int(x, 16) for x in fh["baseFeePerGas"][:-1]]
    tips = [int(r[0], 16) for r in fh.get("reward") or []] or [0] * len(base)
    eff = [b + t for b, t in zip(base, tips)]
    baseline = max(statistics.median(eff), GAS_FLOOR_WEI[chain])
    return {"gas_price_gwei": cur / 1e9, "baseline_gwei": baseline / 1e9, "ratio": cur / baseline,
            "window_blocks": len(eff), "p95_gwei": sorted(eff)[int(0.95 * (len(eff) - 1))] / 1e9}


# ----------------------------------------------------------------------------------------------- 3. top-10 holders
def is_v3_pool(rpc: Rpc, chain: str, addr: str, cache: dict) -> bool:
    if addr not in cache:
        try:
            cache[addr] = _addr(_call(rpc, addr, "factory()")) == UNI_FACTORY[chain]
        except Exception:  # noqa: BLE001 - EOAs / contracts without factory() revert or return empty
            cache[addr] = False
    return cache[addr]


def holder_balances(rpc: Rpc, token: str, to_block: int, cache_dir: Path) -> tuple[dict[str, int], int]:
    """Replay all Transfer logs into balances, page by page (HyperRPC, <= 50k logs/call, its suggested range = cursor),
    aggregating as it goes. Balances + last block are cached so the next run only fetches new logs."""
    cache = cache_dir / f"holders_{token.lower()}.json"
    bal: dict[str, int] = defaultdict(int)
    frm, n = 0, 0
    if cache.exists():
        c = json.loads(cache.read_text())
        bal.update({a: int(v) for a, v in c["balances"].items()})
        frm, n = c["last_block"] + 1, c["n_logs"]
    url = rpc.hyper_url.reveal()
    span = max(1, to_block - frm + 1)
    while frm <= to_block:
        hi = min(to_block, frm + span - 1)
        r = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
                        "params": [{"fromBlock": hex(frm), "toBlock": hex(hi), "address": token, "topics": [TRANSFER]}]})
        if "error" in r:
            msg = str(r["error"].get("message", r["error"]))
            try:
                rng = msg.split("[")[1].split("]")[0].split(",")
                span = max(1, int(rng[1].strip(), 16) - int(rng[0].strip(), 16) + 1)
            except Exception:  # noqa: BLE001
                span = max(1, span // 4)
            continue
        for lg in r["result"]:
            if len(lg["topics"]) < 3:
                continue
            v = int(lg["data"], 16) if lg["data"] not in ("0x", "") else 0
            bal["0x" + lg["topics"][1][-40:]] -= v
            bal["0x" + lg["topics"][2][-40:]] += v
        n += len(r["result"])
        print(f"  {token[:10]} logs {n:,} through block {hi:,}", file=sys.stderr, flush=True)
        frm, span = hi + 1, span * 2
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"last_block": to_block, "n_logs": n,
                                 "balances": {a: str(v) for a, v in bal.items() if v}}))
    return bal, n


def top10(rpc: Rpc, chain: str, token: str, pool_cache: dict, cache_dir: Path) -> dict:
    head = rpc.head()
    bal, n_logs = holder_balances(rpc, token, head, cache_dir)
    supply = _u(_call(rpc, token, "totalSupply()"))
    holders = sorted(((a, b) for a, b in bal.items() if b > 0 and a not in DEAD), key=lambda x: -x[1])
    excluded, ranked = [], []
    for a, b in holders:
        if a == token.lower() or is_v3_pool(rpc, chain, a, pool_cache):
            excluded.append((a, b))
            continue
        ranked.append((a, b))
        if len(ranked) == 10:
            break
    burned = sum(bal.get(a, 0) for a in DEAD if bal.get(a, 0) > 0)
    circ = supply - burned
    # spot-check reconstruction against balanceOf for the top holders (log replay must equal chain state)
    checks = [(a, b, _u(_call(rpc, token, "balanceOf(address)", ["address"], [a]))) for a, b in ranked[:3]]
    return {"head": head, "transfer_logs": n_logs, "holders": len(holders), "total_supply": supply, "circulating": circ,
            "top10_pct": 100.0 * sum(b for _, b in ranked) / circ if circ else None,
            "top10": [{"addr": a, "pct": 100.0 * b / circ} for a, b in ranked],
            "excluded_pools_pct": 100.0 * sum(b for _, b in excluded) / circ if circ else None,
            "balance_check": all(x == y for _, x, y in checks), "checks": len(checks)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="../m4/dust_inputs")
    ap.add_argument("--skip-top10", action="store_true")
    a = ap.parse_args()
    rpcs = {"bsc": Rpc("bsc", use_hyperrpc=False), "robinhood": Rpc("robinhood", use_hyperrpc=False)}
    t0 = time.time()
    rep: dict = {"ts": int(time.time())}
    rep["stable_prices"] = stable_prices(rpcs)
    rep["gas"] = {c: gas_ratio(r, c) for c, r in rpcs.items()}
    if not a.skip_top10:
        rh_h = Rpc("robinhood", use_hyperrpc=True)
        cache: dict = {}
        rep["top10"] = {k: top10(rh_h, "robinhood", t, cache, Path(a.out)) for k, t in MEME.items()}
    rep["elapsed_s"] = round(time.time() - t0, 1)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(rep['ts']))}.json").write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep, indent=1)[:6000])


if __name__ == "__main__":
    main()
