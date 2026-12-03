"""Automatic entry gate for rotation candidates (README hard lines 2 + 4; addendum v2): every pool is reviewed before it
is ever paper-tracked as a rotation target. Anything uncertain is EXCLUDED (never escalated, never let through).

Checks, cheapest first (eth_call / eth_getStorageAt / eth_getLogs only; read-only):
  consent    pool is not in owner_consent_required (unless owner_consented)  - QQQB rule kept
  canonical  factory.getPool(token0, token1, fee) == pool, and the quote side is wrapped native / a stable
  token      risky token: not paused, NOT an upgradeable proxy (EIP-1967 impl/admin/beacon) - meme rule, stricter
  sell_tax   transfer-into-pool tax <= max_sell_tax (simulation must succeed)
  exit       price impact (pool DEPTH only) of selling `exit_probe_usd` of the risky token <= max_exit_bps: the QuoterV2
             exit cost with the pool's own fee tier taken out (owner ruling 2026-10-18, M4a C28; with the fee inside, a
             1 % / 3 % tier pool could never pass 100bp, C26). The fee is the pool's yield, not a depth defect
  tvl        on-chain quote-side balance >= min_quote_tvl_usd
  eff_apr    effective fee APR for OUR position (M4a C8): share of in-range liquidity a `eff_probe_usd` position at
             +-eff_half_width would hold (vs the pool's active liquidity()) x fee x vol24 >= min_eff_apr. Catches pools whose
             advertised APR is eaten by a market maker stacking liquidity at the price (quq: 443 % advertised, 0.4 % ours)
  goplus     GoPlus token security (public API, both chains; M1 gate rules): honeypot / cannot-sell / buy-sell tax > 1 %
             always fail; privileged functions (mint, blacklist, pause, tax change, owner balance change, hidden owner,
             take-back-ownership, selfdestruct) fail while an owner is active (hidden owner / take-back / balance change /
             selfdestruct fail regardless). No GoPlus record -> uncertain -> excluded.
  holders    top-1 / top-10 holder share of circulating supply (GoPlus top-10 list; AMM pools/pairs, dead addresses and
             the token itself excluded) <= max_top1 / max_top10 (M1 G_concentration thresholds, OQ-3 kept)
GoPlus is third-party (advertised) data: it can only EXCLUDE a pool, never qualify one on its own.

Probe sizes (M4a C35, owner rule 2026-10-18) are never constants: `sized_entry` derives them from the slot's configured
deployable capital in targets.yaml (`slot_capital_usd`), exit_probe_usd = exit_probe_multiple x capital and
eff_probe_usd = eff_probe_multiple x capital, so changing the capital rescales both.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

from eth_abi import encode

from lpbot.chain import abi
from lpbot.chain.rpc import _post
from lpbot.risk import gates as G
from lpbot.types import PoolMeta

DEAD = {"0x" + "0" * 40, "0x000000000000000000000000000000000000dead"}
GOPLUS = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={token}"
GOPLUS_CHAIN = {"bsc": "56", "robinhood": "4663"}
ALWAYS_FAIL = ("is_proxy", "is_honeypot", "cannot_sell_all", "hidden_owner", "can_take_back_ownership", "owner_change_balance",
               "selfdestruct")
OWNER_FAIL = ("is_mintable", "is_blacklisted", "transfer_pausable", "slippage_modifiable", "personal_slippage_modifiable")


def goplus_fetch(chain: str, token: str) -> dict | None:
    """Network: GoPlus token_security record of `token` (None when GoPlus has none / fails)."""
    from lpbot.rotation.universe import _get
    r = _get(GOPLUS.format(chain_id=GOPLUS_CHAIN[chain], token=token.lower()))
    if r.get("code") != 1 or not isinstance(r.get("result"), dict):
        return None
    return {a.lower(): v for a, v in r["result"].items()}.get(token.lower()) or None


def goplus_verdict(d: dict | None, token: str, is_pair, ecfg: dict) -> tuple[list, list]:
    """Pure: ([status, detail] of the flag check, [status, detail] of the holder check) from a GoPlus record."""
    if not d:
        return ["FAIL", "uncertain: no GoPlus record"], ["FAIL", "uncertain: no GoPlus record"]
    on = lambda k: str(d.get(k) or "0") == "1"  # noqa: E731
    owner = (d.get("owner_address") or "").lower()
    owner_active = bool(owner) and owner not in DEAD
    bad = [k for k in ALWAYS_FAIL if on(k)]
    bad += [k for k in OWNER_FAIL if on(k) and owner_active]
    for k in ("buy_tax", "sell_tax"):
        try:
            if d.get(k) not in (None, "") and float(d[k]) > ecfg["max_sell_tax"]:
                bad.append(f"{k}={d[k]}")
        except ValueError:
            bad.append(f"{k} unparsable")
    flags = ["FAIL", ", ".join(bad) + (f" (owner {owner})" if owner_active else "")] if bad else \
        ["PASS", "no blocking flags" + (" (owner active)" if owner_active else " (owner renounced)")]
    hs = d.get("holders") or []
    if not hs:
        return flags, ["FAIL", "uncertain: no holder list"]
    dead = sum(float(h.get("percent") or 0) for h in hs if (h.get("address") or "").lower() in DEAD)
    circ = 1.0 - dead
    kept = [float(h.get("percent") or 0) / circ for h in hs
            if (h.get("address") or "").lower() not in DEAD and (h.get("address") or "").lower() != token.lower()
            and not (h.get("is_contract") and is_pair((h.get("address") or "").lower()))]
    kept.sort(reverse=True)
    t1, t10 = (kept[0] if kept else 0.0), sum(kept[:10])
    det = f"top1 {t1:.1%} top10 {t10:.1%} of circulating (GoPlus, {d.get('holder_count')} holders)"
    hold = ["FAIL", det] if t1 > ecfg["max_top1"] or t10 > ecfg["max_top10"] else ["PASS", det]
    return flags, hold
TRANSFER = abi.topic("Transfer(address,address,uint256)")


def slot_capital_usd(targets_cfg: dict, slot: str) -> float:
    """Configured deployable capital of `slot` in USD (targets.yaml is the single source): the satellite's live cap
    `live_satellite_max_usd` (a rotation candidate must hold the most the satellite may ever put in it), every other slot
    its `live_allocation_usd` entry. 0.0 when nothing is configured."""
    v = targets_cfg.get("live_satellite_max_usd") if slot == "satellite" else None
    if v is None:
        v = (targets_cfg.get("live_allocation_usd") or {}).get(slot) or 0.0
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else float("nan")   # non-numbers refused


def sized_entry(targets_cfg: dict, slot: str) -> dict:
    """universe.entry with exit_probe_usd / eff_probe_usd derived from the slot's capital (`slot_capital_usd`) times
    exit_probe_multiple / eff_probe_multiple. Fixed probe sizes in the config are refused: they silently stop tracking the
    capital (C35). Raises ValueError on a missing multiple or no positive capital; the caller excludes the pool."""
    e = dict((targets_cfg.get("universe") or {}).get("entry") or {})
    fixed = [k for k in ("exit_probe_usd", "eff_probe_usd") if k in e]
    if fixed:
        raise ValueError(f"universe.entry sets {fixed} directly; use exit_probe_multiple / eff_probe_multiple")
    cap = slot_capital_usd(targets_cfg, slot)
    if not _pos_finite(cap):                          # NaN / inf would size a NaN probe that slips past every floor
        raise ValueError(f"no deployable capital configured for slot {slot!r} (got {cap!r})")
    out = {**e, "capital_usd": cap}
    for k in ("exit", "eff"):
        m = e.get(f"{k}_probe_multiple")
        if not _pos_finite(m):
            raise ValueError(f"universe.entry.{k}_probe_multiple must be a finite number > 0 (got {m!r})")
        out[f"{k}_probe_usd"] = float(m) * cap
    return out


def _pos_finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def _call(rpc, to: str, sig: str, types=None, args=None) -> str:
    return rpc.eth_call(to, abi.selector(sig) + (encode(types, args).hex() if types else ""))


def _addr(ret: str) -> str:
    return "0x" + ret[-40:].lower()


def risky_index(meta: PoolMeta, chain_cfg: dict) -> int | None:
    quotes = {chain_cfg["wrapped_native"].lower(), *(s.lower() for s in chain_cfg.get("stables", []))}
    q0, q1 = meta.token0.address.lower() in quotes, meta.token1.address.lower() in quotes
    if q0 == q1:
        return None
    return 1 if q0 else 0


def effective_apr(sqrt_price_x96: int, pool_liquidity: int, half_width: float, probe_usd: float, token1_usd: float,
                  token1_decimals: int, fee: float, vol24_usd: float) -> float:
    """Annual fee rate a `probe_usd` position at +-half_width around the current price would earn if all of vol24 traded
    inside its range at the current depth: L_ours / (L_ours + L_pool) x fee x vol24 / probe_usd x 365. An upper bound
    (out-of-range time and fee splits ignored), used only as a floor."""
    if probe_usd <= 0 or token1_usd <= 0 or sqrt_price_x96 <= 0:
        return 0.0
    s = sqrt_price_x96 / 2 ** 96
    sa, sb = s * (1 - half_width) ** 0.5, s * (1 + half_width) ** 0.5
    per_l = 2 * s - sa - s * s / sb                     # token1 raw units per unit of liquidity at the current price
    l_ours = probe_usd / token1_usd * 10 ** token1_decimals / per_l
    share = l_ours / (l_ours + max(int(pool_liquidity), 0))
    return share * fee * vol24_usd / probe_usd * 365


def holder_concentration(hrpc, token: str, to_block: int, cache_dir: Path, max_logs: int, is_pair) -> dict:
    """Replay all Transfer logs (HyperRPC getLogs, <= 50k/call, its suggested range used as the paging cursor) into
    balances; cached per token (incremental). Returns {"n_logs", "top1", "top10", "holders"} as fractions of
    circulating supply, or {"n_logs", "error"} when the token has more than `max_logs` transfers."""
    cache = cache_dir / f"holders_{token.lower()}.json"
    bal: dict[str, int] = defaultdict(int)
    frm, n = 0, 0
    if cache.exists():
        c = json.loads(cache.read_text())
        bal.update({a: int(v) for a, v in c["balances"].items()})
        frm, n = c["last_block"] + 1, c["n_logs"]
    url = hrpc.hyper_url.reveal()
    span = max(1, to_block - frm + 1)
    while frm <= to_block:
        hi = min(to_block, frm + span - 1)
        r = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
                        "params": [{"fromBlock": hex(frm), "toBlock": hex(hi), "address": token, "topics": [TRANSFER]}]})
        if "error" in r:
            msg = str(r["error"].get("message", r["error"]))
            try:
                lo_hi = msg.split("[")[1].split("]")[0].split(",")
                span = max(1, int(lo_hi[1].strip(), 16) - int(lo_hi[0].strip(), 16) + 1)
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
        if n > max_logs:
            return {"n_logs": n, "error": f"more than {max_logs} transfers"}
        frm, span = hi + 1, span * 2
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"last_block": to_block, "n_logs": n, "balances": {a: str(v) for a, v in bal.items() if v}}))
    holders = sorted(((a, b) for a, b in bal.items() if b > 0 and a not in DEAD), key=lambda x: -x[1])
    supply = sum(b for _, b in holders)
    ranked = []
    for a, b in holders:
        if a == token.lower() or is_pair(a):
            continue
        ranked.append(b)
        if len(ranked) == 10:
            break
    if supply <= 0:
        return {"n_logs": n, "error": "no supply"}
    return {"n_logs": n, "holders": len(holders), "top1": ranked[0] / supply if ranked else 0.0,
            "top10": sum(ranked) / supply}


def entry_gate(rpc, hrpc, chains_cfg: dict, targets_cfg: dict, cand: dict, meta: PoolMeta, ecfg: dict,
               cache_dir: Path, goplus=goplus_fetch) -> dict:
    """Run the checks in order, stop at the first FAIL. Returns {"ok": bool, "checks": {name: [status, detail]},
    "baseline": token_status baseline (for the runner's implementation-change kill), "risky": token address}."""
    out: dict = {"ok": False, "checks": {}, "baseline": None, "risky": None}
    ck = out["checks"]
    key = f"{meta.chain}:{meta.address.lower()}"

    def fail(name, detail):
        ck[name] = ["FAIL", detail]
        return out

    req = {str(x).lower() for x in targets_cfg.get("owner_consent_required") or []}
    okd = {str(x).lower() for x in targets_cfg.get("owner_consented") or []}
    if key in req and key not in okd:
        return fail("consent", "owner consent required")
    ck["consent"] = ["PASS", ""]
    c = chains_cfg[meta.chain]
    ri = risky_index(meta, c)
    if ri is None:
        return fail("canonical", "quote side is not wrapped native / stable (or both are)")
    got = _addr(_call(rpc, c["factory"], "getPool(address,address,uint24)", ["address", "address", "uint24"],
                      [meta.token0.address, meta.token1.address, meta.fee]))
    if got != meta.address.lower():
        return fail("canonical", f"factory.getPool -> {got}")
    ck["canonical"] = ["PASS", c["factory"]]
    risky = (meta.token0, meta.token1)[ri]
    out["risky"] = risky.address.lower()
    st = G.token_status(rpc, risky.address)
    out["baseline"] = st["baseline"]
    if st.get("paused"):
        return fail("token", "paused")
    if st.get("is_proxy"):
        return fail("token", f"upgradeable proxy (impl {st.get('impl')}, beacon {st.get('beacon')})")
    if (st.get("code_size") or 0) < ecfg.get("min_code_bytes", 400):   # EIP-1167 clones / custom delegating stubs
        return fail("token", f"code only {st.get('code_size')}B: delegating stub, implementation not reviewable")
    ck["token"] = ["PASS", f"code {st.get('code_size')}B, not a proxy"]
    tax, why = G.sell_tax_estimate(rpc, risky.address, meta.address, 10 ** risky.decimals)
    if tax is None:
        return fail("sell_tax", f"uncertain: {why}")
    if tax > ecfg["max_sell_tax"]:
        return fail("sell_tax", f"{tax:.2%}")
    ck["sell_tax"] = ["PASS", f"{tax:.2%}"]
    px = cand["base_usd"] if cand["risky_addr"] == cand["base_addr"] else cand["quote_usd"]
    if not px or px <= 0:
        return fail("exit", "no price to size the probe")
    if not ecfg.get("exit_probe_usd"):
        return fail("exit", "no probe size (exit_probe_usd unset)")
    amt = int(ecfg["exit_probe_usd"] / px * 10 ** risky.decimals)
    try:
        bps = G.exit_quote_cost_bps(rpc, chains_cfg, meta, amt, ri == 0)
    except G.GateError as e:
        return fail("exit", f"quote failed: {e}")
    imp = G.price_impact_bps(bps, meta.fee)
    why = f"impact {imp:.1f}bp for ${ecfg['exit_probe_usd']:,.1f} (quote {bps:.1f}bp incl. {meta.fee / 1e4:g}% fee)"
    if imp > ecfg["max_exit_bps"]:
        return fail("exit", why)
    ck["exit"] = ["PASS", why]
    b0, b1 = G.pool_balances(rpc, meta)
    qtok, qbal = ((meta.token1, b1) if ri == 0 else (meta.token0, b0))
    qpx = cand["quote_usd"] if cand["risky_addr"] == cand["base_addr"] else cand["base_usd"]
    q_usd = qbal / 10 ** qtok.decimals * (qpx or 0)
    if q_usd < ecfg["min_quote_tvl_usd"]:
        return fail("tvl", f"quote side ${q_usd:,.0f}")
    ck["tvl"] = ["PASS", f"quote side ${q_usd:,.0f}"]
    if "min_eff_apr" in ecfg:
        sp = int(rpc.eth_call(meta.address, abi.selector("slot0()"))[2:66], 16)
        liq = int(rpc.eth_call(meta.address, abi.selector("liquidity()"))[2:66], 16)
        t1px = cand["base_usd"] if cand["base_addr"] == meta.token1.address.lower() else cand["quote_usd"]
        if not ecfg.get("eff_probe_usd"):
            return fail("eff_apr", "no probe size (eff_probe_usd unset)")
        eff = effective_apr(sp, liq, ecfg.get("eff_half_width", 0.05), ecfg["eff_probe_usd"], t1px or 0,
                            meta.token1.decimals, meta.fee / 1e6 * sum(meta.lp_fee_share) / 2, cand.get("vol24") or 0)
        detail = f"{eff:.0%}/yr for ${ecfg['eff_probe_usd']:,.1f} (advertised {cand.get('adv_apr', 0):.0%})"
        if eff < ecfg["min_eff_apr"]:
            return fail("eff_apr", detail)
        ck["eff_apr"] = ["PASS", detail]
    pair_cache: dict[str, bool] = {}

    def is_pair(a: str) -> bool:                  # any AMM pool/pair (exposes token0()) is not a holder
        if a not in pair_cache:
            try:
                pair_cache[a] = len(_call(rpc, a, "token0()")) >= 66
            except Exception:  # noqa: BLE001 - EOAs / other contracts
                pair_cache[a] = False
        return pair_cache[a]
    try:
        gp = goplus(meta.chain, risky.address)
    except Exception as e:  # noqa: BLE001
        return fail("goplus", f"uncertain: {e}"[:200])
    flags, hold = goplus_verdict(gp, risky.address, is_pair, ecfg)
    ck["goplus"] = flags
    if flags[0] == "FAIL":
        return out
    ck["holders"] = hold
    if hold[0] == "FAIL":
        return out
    out["ok"] = True
    return out
