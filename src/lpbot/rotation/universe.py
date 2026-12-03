"""Meme candidate universe for the rotation engine (design spec).

GeckoTerminal listings (public, no key) -> rows -> filtered, ranked candidates. Advertised metrics are only used to
choose WHICH pools to gate and shadow-track; every money-relevant number later comes from the chain (entry gate) and
from the paper engine's tick-exact replay (rotation scores). Read-only HTTP GETs.
"""
from __future__ import annotations

import json
import re
import time
import urllib.request
from datetime import datetime, timezone

from lpbot.strategy.sigma import lagged_sigma

GT = "https://api.geckoterminal.com/api/v2"
# GeckoTerminal dex id of the ONE v3 deployment per chain the engine supports (chains.yaml `dex` / factory)
GT_DEX = {"robinhood": "uniswap-v3-robinhood", "bsc": "pancakeswap-v3-bsc"}
STABLE_SYMS = {"USDG", "USDC", "USDT", "SUSD", "USD1", "FDUSD", "DAI", "USDE", "PYUSD", "USDT0", "BSC-USD"}
NON_MEME = {  # majors and Robinhood stock tokens (stocks are also excluded by the entry gate's proxy rule)
    "WETH", "ETH", "WBNB", "BNB", "BTCB", "BTC", "WBTC", "CAKE", "SOL", "XRP",
    "NVDA", "TSLA", "AAPL", "SPY", "SPCX", "META", "CRCL", "MSTR", "GME", "AMC", "INTC", "RBLX", "HOOD", "COIN", "AMZN",
    "GOOGL", "MSFT", "QQQ", "PLTR", "HIMS", "AMD", "NFLX"}
UA = {"user-agent": "curl/8.7.1", "accept": "application/json"}


def _get(url: str, tries: int = 4, timeout: float = 30) -> dict:
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return json.loads(r.read())
        except Exception as e:  # noqa: BLE001 - public API, retry with backoff (rate limit ~30/min)
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"GeckoTerminal GET failed: {url.split('?')[0]}: {last!r}")


def _age_days(created: str | None, now: float) -> float | None:
    if not created:
        return None
    t = datetime.strptime(created[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    return (now - t) / 86400


def parse_pools(payload: dict, chain: str, now: float) -> list[dict]:
    """GeckoTerminal /networks/{chain}/pools page (with include=base_token,quote_token) -> flat rows."""
    inc = {x["id"]: x["attributes"] for x in payload.get("included", [])}
    out = []
    for x in payload.get("data") or []:
        a, r = x["attributes"], x["relationships"]
        bt = inc.get(r["base_token"]["data"]["id"], {})
        qt = inc.get(r["quote_token"]["data"]["id"], {})
        m = re.search(r"([\d.]+)%", a.get("name") or "")         # display / cross-check only (fill_onchain_fees)
        tx = (a.get("transactions") or {}).get("h24") or {}
        out.append({
            "chain": chain, "dex": r["dex"]["data"]["id"], "pool": a["address"].lower(), "name": a.get("name"),
            "fee": None, "fee_name": float(m.group(1)) / 100 if m else None,
            "tvl": float(a.get("reserve_in_usd") or 0), "vol24": float((a.get("volume_usd") or {}).get("h24") or 0),
            "tx24": int(tx.get("buys") or 0) + int(tx.get("sells") or 0),
            "age_d": _age_days(a.get("pool_created_at"), now),
            "base": (bt.get("symbol") or "").upper(), "base_addr": (bt.get("address") or "").lower(),
            "quote": (qt.get("symbol") or "").upper(), "quote_addr": (qt.get("address") or "").lower(),
            "base_usd": float(a.get("base_token_price_usd") or 0), "quote_usd": float(a.get("quote_token_price_usd") or 0)})
    return out


def select_candidates(rows: list[dict], chains_cfg: dict, ucfg: dict, exclude: set[str]) -> list[dict]:
    """Filter + rank (advertised fee APR = fee x vol24 / tvl) the meme pools worth gating. `exclude` = pool keys already
    tracked or recently rejected. Quote must be the chain's wrapped native or a configured stable; the risky side must
    not be a stable/major/stock symbol."""
    seen, out = set(), []
    for r in rows:
        ch = r["chain"]
        key = f"{ch}:{r['pool']}"
        if key in seen or key in exclude or ch not in chains_cfg or r["dex"] != GT_DEX.get(ch):
            continue
        seen.add(key)
        c = chains_cfg[ch]
        quotes = {c["wrapped_native"].lower(), *(s.lower() for s in c.get("stables", []))}
        if r["quote_addr"] in quotes:
            risky, risky_addr = r["base"], r["base_addr"]
        elif r["base_addr"] in quotes:
            risky, risky_addr = r["quote"], r["quote_addr"]
        else:
            continue
        if risky in STABLE_SYMS or risky in NON_MEME or "USD" in risky or risky_addr in quotes:
            continue
        if (r["tvl"] < ucfg["min_tvl_usd"] or r["vol24"] < ucfg["min_vol24_usd"] or r["tx24"] < ucfg["min_tx24"]
                or r["age_d"] is None or r["age_d"] < ucfg["min_age_d"] or r["fee"] is None):
            continue
        apr = r["fee"] * r["vol24"] / r["tvl"] * 365
        if apr < float(ucfg.get("min_adv_apr", 0)):      # not worth a dynamic place (the satellite earns far more)
            continue
        out.append({**r, "key": key, "risky": risky, "risky_addr": risky_addr, "adv_apr": apr,
                    "estimated": bool(r.get("estimated"))})
    out.sort(key=lambda x: -x["adv_apr"])
    return out[: ucfg["top_n"]]


def fill_onchain_fees(rows: list[dict], ucfg: dict, fee_fn) -> list[dict]:
    """Every fee a candidate is ranked or gated on comes from the pool's own on-chain fee() (`fee_fn(chain, pool)` ->
    fraction), never from a listing's name or a table of 'standard' tiers: a tier is a pool-creation parameter and forks
    enable non-standard ones (owner, M4a C28). Only rows on the supported deployment that pass the TVL / volume floors
    are looked up (one eth_call each); a failed lookup leaves fee None -> not a candidate."""
    for r in rows:
        if r["dex"] == GT_DEX.get(r["chain"]) and r["tvl"] >= ucfg["min_tvl_usd"] and r["vol24"] >= ucfg["min_vol24_usd"]:
            try:
                r["fee"] = fee_fn(r["chain"], r["pool"])
            except Exception:  # noqa: BLE001 - no fee -> not a candidate
                r["fee"] = None
    return rows


def scan(chains: list[str], pages: int, now: float | None = None, get=None) -> list[dict]:
    """Network: top pools by 24 h volume of the chain's supported v3 deployment. M4a C23d: the chain-wide listing was
    crowded out by other deployments (2026-10-17: 36 of Robinhood's top 40 were Uniswap v4, 29 of BSC's were v2 / v4 /
    infinity), so v3 meme pools rarely made the top `pages` and scans found 0 candidates for 36 h."""
    now = time.time() if now is None else now
    get = get or _get
    rows = []
    for ch in chains:
        for p in range(1, pages + 1):
            rows += parse_pools(get(f"{GT}/networks/{ch}/dexes/{GT_DEX[ch]}/pools?page={p}"
                                    f"&sort=h24_volume_usd_desc&include=base_token,quote_token"), ch, now)
            if get is _get:
                time.sleep(2.5)
    return rows


# ----------------------------------------------------------------------------- DexScreener fallback (M4a C7)
# DexScreener has no per-chain "top pools by volume" listing, so the fallback DISCOVERS through seed tokens: tokens seen
# in earlier GeckoTerminal scans (runner `universe_seeds.json`), tokens of tracked pools, and DexScreener's boosted /
# profiled tokens on our chains (an attention signal). Each seed token is expanded into all its pairs; rows have the
# same shape as parse_pools rows. DexScreener carries no fee tier: it is read on-chain (`fee()`) and the row's adv_apr
# is flagged estimated=True (liquidity.usd is DexScreener's own TVL estimate).
DS = "https://api.dexscreener.com"
DS_DEX = {"robinhood": "uniswap", "bsc": "pancakeswap"}       # dexId + label "v3" == GT_DEX deployment


def parse_ds_pairs(pairs: list[dict], chain: str, now: float) -> list[dict]:
    out = []
    for x in pairs or []:
        if x.get("chainId") != chain:
            continue
        v3 = x.get("dexId") == DS_DEX.get(chain) and "v3" in (x.get("labels") or [])
        bt, qt = x.get("baseToken") or {}, x.get("quoteToken") or {}
        tx = (x.get("txns") or {}).get("h24") or {}
        created = x.get("pairCreatedAt")
        base_usd = float(x.get("priceUsd") or 0)
        pn = float(x.get("priceNative") or 0)
        out.append({
            "chain": chain, "dex": GT_DEX[chain] if v3 else f"ds:{x.get('dexId')}", "pool": x["pairAddress"].lower(),
            "name": f"{bt.get('symbol')} / {qt.get('symbol')}", "fee": None,
            "tvl": float((x.get("liquidity") or {}).get("usd") or 0), "vol24": float((x.get("volume") or {}).get("h24") or 0),
            "tx24": int(tx.get("buys") or 0) + int(tx.get("sells") or 0),
            "age_d": None if not created else (now - created / 1000) / 86400,
            "base": (bt.get("symbol") or "").upper(), "base_addr": (bt.get("address") or "").lower(),
            "quote": (qt.get("symbol") or "").upper(), "quote_addr": (qt.get("address") or "").lower(),
            "base_usd": base_usd, "quote_usd": base_usd / pn if pn else 0.0, "src": "dexscreener", "estimated": True})
    return out


def ds_attention_tokens(chains: list[str]) -> dict[str, set[str]]:
    """Network: boosted (top + latest) and freshly profiled tokens on `chains` (DexScreener, 60 req/min endpoints)."""
    out: dict[str, set[str]] = {c: set() for c in chains}
    for ep in ("token-boosts/top/v1", "token-boosts/latest/v1", "token-profiles/latest/v1"):
        for x in _get(f"{DS}/{ep}") or []:
            if x.get("chainId") in out and x.get("tokenAddress"):
                out[x["chainId"]].add(x["tokenAddress"].lower())
        time.sleep(1.1)
    return out


def scan_ds(chains: list[str], seeds: dict[str, set[str]], ucfg: dict, now: float, fee_fn, max_tokens: int = 120,
            get=None) -> list[dict]:
    """Network (DexScreener + one eth_call per kept pool): all pairs of the seed tokens -> rows. `fee_fn(chain, pool)`
    returns the pool's fee as a fraction (on-chain fee()/1e6); only rows on the supported deployment that already
    pass the TVL / volume floors get a fee lookup."""
    get = get or _get
    rows, seen = [], set()
    for ch in chains:
        for tok in sorted(seeds.get(ch, ()))[:max_tokens]:
            for r in parse_ds_pairs(get(f"{DS}/token-pairs/v1/{ch}/{tok}") or [], ch, now):
                k = f"{ch}:{r['pool']}"
                if k in seen:
                    continue
                seen.add(k)
                rows.append(fill_onchain_fees([r], ucfg, fee_fn)[0])
            if get is _get:
                time.sleep(0.25)
    return rows


def seed_tokens_from_rows(rows: list[dict], chains_cfg: dict) -> dict[str, set[str]]:
    """Risky-side tokens of rows on the supported deployments (what a GeckoTerminal scan saw) -> fallback seeds."""
    out: dict[str, set[str]] = {}
    for r in rows:
        c = chains_cfg.get(r["chain"])
        if c is None or r["dex"] != GT_DEX.get(r["chain"]):
            continue
        quotes = {c["wrapped_native"].lower(), *(s.lower() for s in c.get("stables", []))}
        for a in (r["base_addr"], r["quote_addr"]):
            if a and a not in quotes:
                out.setdefault(r["chain"], set()).add(a)
    return out


def sigma_from_ohlcv(ohlcv: list, now_ts: int, cap: float = 0.25) -> float | None:
    """Daily sigma (same estimator as the strategy's lagged sigma) from GeckoTerminal hourly candles [ts, o, h, l, c, v]."""
    import math
    pts = [(int(c[0]), math.log(float(c[4]))) for c in ohlcv if c and float(c[4]) > 0]
    return lagged_sigma(pts, now_ts, 48, 24, None, cap)


def sigma_seed(chain: str, pool: str, now_ts: int) -> float | None:
    """Network: 72 hourly candles in quote-token units -> seed sigma for a newly added pool."""
    d = _get(f"{GT}/networks/{chain}/pools/{pool}/ohlcv/hour?aggregate=1&limit=72&currency=token")
    return sigma_from_ohlcv(((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or [], now_ts)
