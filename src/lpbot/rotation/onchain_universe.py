"""On-chain candidate discovery (M4a C23e; owner greenlight 2026-10-17).
The runner consumes cands and snapshots. Null eff_apr_method_since preserves legacy cands; discovery caps the legacy
signal with the sampled Swap estimator. Opting admission into that method requires an explicit UTC activation time.

Per chain and v3 deployment (factory + its Swap topic0; PancakeSwap v3's Swap has its own topic0 0x19b47279...):
  registry   factory PoolCreated logs (HyperRPC getLogs, address-filtered, incremental) -> pools with exactly one quote
             side (wrapped native or a configured stable); creation time interpolated from cached block-header anchors
  activity   swap logs in `windows` sampled block windows spread over the last 24 h (HyperSync, topic-only, address /
             block fields plus P2 swap/transaction fields) -> sampled swap count per registry pool; tx24 is that count
             scaled by the sample share. Extra fields are used only by the separate discovery output.
  snapshot   one multicall per batch at the head: slot0, liquidity, feeGrowthGlobal0/1X128, quote balance of the pool;
             kept per pool between scans (the public RPCs serve no usable history)
  rank       measured effective fee APR of a $`probe_usd` +-`half_width` position from the feeGrowthGlobal change since
             the snapshot closest to 24 h ago (>= `min_dt_h`): fees per unit of in-range liquidity are what our liquidity
             would have earned, diluted by our share of the current liquidity. feeGrowthGlobal is already net of the
             protocol fee (PancakeSwap keeps 33 %: LP share 67/100), so no fee split is applied to it; the split IS applied
             when backing out the implied volume (LP fees / (fee x LP share)) for the comparison with GeckoTerminal.
             The probe sits at the window-start price; the fee growth is scaled by the share of the window's snapshots
             (2 h apart) inside the probe range (C23f, validated against an exact virtual-position replay: within
             1-6 % on pools that stayed in range, still 1.1-2.5x high on volatile memes, volume clusters when price runs).
envio's `removed: true` flag is not trusted (defi-lp T2: it can mark the only copy of a canonical log): flagged logs are
KEPT and counted, then audited against the canonical block hash of the public RPC; the scan is `audit_clean` only when
every flagged log is verified canonical.
Read-only: HyperSync queries, HyperRPC getLogs, eth_call / eth_getBlockByNumber. Tokens come from the Keychain at runtime.
"""
from __future__ import annotations

import http.client
import json
import math
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from lpbot.chain import abi, secrets
from lpbot.rotation.universe import NON_MEME, STABLE_SYMS

POOL_CREATED = abi.topic("PoolCreated(address,address,uint24,int24,address)")
T_SWAP_PCS = abi.topic(abi.SIG_SWAP_PCS)
# Uniswap v3 on BSC (verified 2026-10-17: 24.5 KB code, feeAmountTickSpacing 100/500/3000/10000 -> 1/10/60/200, the
# USDT/WBNB 0.05 % pool's factory() is this address). Discovery only: the engine and exec/ support one deployment a chain.
UNI_V3_BSC_FACTORY = "0xdb1d10011ad0ff90774d0c6bb92e5c5c8b4461f7"
Q96, Q128, U256 = 1 << 96, 1 << 128, 1 << 256
YEAR_S = 365 * 86400
OPTIONAL_PAGES = 4
OPTIONAL_WINDOW_S = 20.0
OPTIONAL_TIMEOUT_S = 5.0
ACTIVITY_FIELDS = ["address", "block_number", "log_index", "block_hash", "removed"]
SAMPLED_APR_METHOD = "sampled_swap_fees_v1"
APR_METHOD = "capped_legacy_sampled_k5_v1"
APR_CAP_MULTIPLIER = 5.0


class DiscoveryUnavailable(RuntimeError):
    """Optional enrichment failed; its partial window must never enter legacy counts."""

DEFAULTS = {
    "windows": 12,                       # sampled block windows over the last 24 h
    "width": {"bsc": 300, "robinhood": 1500},          # blocks per window (~2 % of a day on both chains)
    "blocks_per_day": {"bsc": 191_893, "robinhood": 847_890},   # measured 2026-10-17 (fallback; recomputed per scan)
    "min_samples": 2,                    # sampled swaps for a pool to be snapshotted
    "max_snap": 600,                     # pools snapshotted per chain (most sampled swaps first)
    "keep_h": 48,                        # keep snapshotting a pool this long after it was last active
    "min_dt_h": 3.0, "target_dt_h": 24.0,
    "half_width": 0.05,                  # probe_usd: set by the caller from the slot capital (entry_gate.sized_entry, C35)
}


def deployments(chains_cfg: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for ch, c in chains_cfg.items():
        out[ch] = [{"dex": c["dex"], "factory": c["factory"].lower(), "tradable": True,
                    "swap_topic": T_SWAP_PCS if c["dex"] == "pcs_v3" else abi.T_SWAP_UNI}]
    if "bsc" in out:
        out["bsc"].append({"dex": "uni_v3", "factory": UNI_V3_BSC_FACTORY, "swap_topic": abi.T_SWAP_UNI,
                           "tradable": False})
    return out


def _int(v) -> int:
    if v is None:
        return 0
    if isinstance(v, int):
        return v
    return int(v, 16) if str(v).startswith("0x") else int(v)


def _addr(topic: str) -> str:
    return "0x" + topic[-40:].lower()


# ----------------------------------------------------------------------------- HyperSync transport
class HyperSync:
    """POST /query with free-tier pacing (15 req/min -> one call per `min_interval` s) and retries. `post` is injectable
    (tests); the token never leaves this object (errors are redacted)."""

    def __init__(self, chain: str, post=None, min_interval: float = 4.2, sleep=time.sleep):
        self.chain, self.calls, self._last, self._sleep = chain, 0, 0.0, sleep
        self._native_post = post is None
        self.min_interval = min_interval if post is None else 0.0
        if post is None:
            tok = secrets.get("hypersync")
            url = f"https://{chain}.hypersync.xyz/query"

            def post(body, *, timeout_s=120, deadline=None):
                req = urllib.request.Request(url, json.dumps(body).encode(),
                                             {"Authorization": f"Bearer {tok}", "content-type": "application/json"})
                with urllib.request.urlopen(req, timeout=timeout_s) as r:
                    if deadline is None:
                        return json.loads(r.read())
                    chunks = []
                    while True:
                        if time.monotonic() >= deadline:
                            raise DiscoveryUnavailable("time_budget")
                        chunk = r.read1(64 * 1024)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    return json.loads(b"".join(chunks))
        self._post = post

    def query(self, body: dict, *, optional: bool = False, deadline: float | None = None) -> dict:
        if optional and deadline is None:
            deadline = time.monotonic() + OPTIONAL_WINDOW_S
        err = None
        for i in range(1 if optional else 6):
            wait = self.min_interval - (time.time() - self._last)
            if optional and deadline is not None and time.monotonic() + max(wait, 0) >= deadline:
                raise DiscoveryUnavailable("time_budget")
            if wait > 0:
                self._sleep(wait)
            if optional and time.monotonic() >= deadline:
                raise DiscoveryUnavailable("time_budget")
            self._last = time.time()
            self.calls += 1
            try:
                if optional and self._native_post:
                    return self._post(body, timeout_s=min(OPTIONAL_TIMEOUT_S, deadline - time.monotonic()),
                                      deadline=deadline)
                return self._post(body)
            except urllib.error.HTTPError as e:
                err = f"HTTP {e.code}"
                if optional:
                    break
                if e.code != 429 and e.code < 500:
                    break
                self._sleep(10.0 if e.code == 429 else 2.0 ** i)
            except (http.client.IncompleteRead, OSError, ValueError) as e:
                err = type(e).__name__
                if optional:
                    break
                self._sleep(2.0 ** i)
        if optional:
            raise DiscoveryUnavailable("query_failed")
        raise RuntimeError(secrets.redact(f"hypersync {self.chain}: {err}"))

    def logs(self, frm: int, to: int, selections: list[dict], fields: list[str],
             block_fields: list[str] | None = None,
             transaction_fields: list[str] | None = None, *, optional: bool = False) -> tuple[list[dict], dict[int, dict]]:
        """All logs in [frm, to) (HyperSync `to_block` is exclusive), following `next_block`."""
        out, blocks, senders = [], {}, {}
        pages, deadline = 0, time.monotonic() + OPTIONAL_WINDOW_S if optional else None
        while frm < to:
            if optional and (pages >= OPTIONAL_PAGES or time.monotonic() >= deadline):
                raise DiscoveryUnavailable("page_or_time_budget")
            fs = {"log": fields, **({"block": block_fields} if block_fields else {}),
                  **({"transaction": transaction_fields} if transaction_fields else {})}
            r = self.query({"from_block": frm, "to_block": to, "logs": selections, "field_selection": fs,
                            **({"join_mode": "Default"} if transaction_fields else {})},
                           optional=optional, deadline=deadline)
            pages += 1
            if optional and (not isinstance(r, dict) or not isinstance(r.get("data"), list)):
                raise DiscoveryUnavailable("invalid_page")
            for page in r.get("data") or []:
                if optional and (not isinstance(page, dict) or not isinstance(page.get("logs"), list)
                                 or not isinstance(page.get("transactions"), list)
                                 or any(not isinstance(tx, dict) for tx in page["transactions"])):
                    raise DiscoveryUnavailable("invalid_transactions")
                out += page.get("logs") or []
                for b in page.get("blocks") or []:
                    blocks[_int(b.get("number"))] = b
                for tx in page.get("transactions") or []:
                    if (not isinstance(tx, dict) or not isinstance(tx.get("hash"), str)
                            or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx["hash"])):
                        if optional:
                            raise DiscoveryUnavailable("invalid_transactions")
                        continue
                    h, sender = tx["hash"].lower(), tx.get("from")
                    sender = (sender.lower() if isinstance(sender, str)
                              and re.fullmatch(r"0x[0-9a-fA-F]{40}", sender) else None)
                    if optional and sender is None:
                        raise DiscoveryUnavailable("invalid_transactions")
                    # Ambiguous/missing joins stay unavailable; never guess a sender from Swap.sender (a router).
                    senders[h] = sender if h not in senders or senders[h] == sender else None
            if "next_block" not in r:
                raise RuntimeError(f"hypersync {self.chain}: response without next_block at block {frm}")
            nb = _int(r["next_block"])
            if nb <= frm:
                raise RuntimeError(f"hypersync {self.chain}: no progress at block {frm}")
            if optional and (nb > to or time.monotonic() >= deadline):
                raise DiscoveryUnavailable("invalid_page_or_time_budget")
            frm = nb
        if transaction_fields:
            out = [{**lg, "transaction_from": senders.get(str(lg.get("transaction_hash") or "").lower())}
                   for lg in out]
        return out, blocks


def _flagged(lg: dict, kind: str) -> dict:
    return {"kind": kind, "block_number": _int(lg.get("block_number")), "log_index": _int(lg.get("log_index")),
            "block_hash": lg.get("block_hash"), "address": (lg.get("address") or "").lower()}


# ----------------------------------------------------------------------------- registry
def quote_set(chain_cfg: dict) -> set[str]:
    return {chain_cfg["wrapped_native"].lower(), *(s.lower() for s in chain_cfg.get("stables", []))}


def parse_pool_created(lg: dict, quotes: set[str]) -> tuple[str, list] | None:
    """PoolCreated(token0 idx, token1 idx, fee idx, tickSpacing, pool) RPC-shaped log -> (pool, [token0, token1, fee,
    quote_index, creation block]) for pools with exactly one quote side, else None."""
    tp = lg["topics"]
    t0, t1 = _addr(tp[1]), _addr(tp[2])
    q0, q1 = t0 in quotes, t1 in quotes
    if q0 == q1:
        return None
    data = lg["data"][2:]
    return "0x" + data[64 + 24:128].lower(), [t0, t1, _int(tp[3]), 0 if q0 else 1, _int(lg["blockNumber"])]


def update_registry(get_logs, dep: dict, reg: dict | None, head: int, quotes: set[str]) -> dict:
    """Incremental factory PoolCreated registry. `get_logs(frm, to, address, topics)` = inclusive range, RPC-shaped logs
    (HyperRPC: address-filtered, 50k logs a call, its suggested range used as the cursor)."""
    reg = reg or {"factory": dep["factory"], "next_block": 0, "pools": {}, "n_created": 0}
    logs = get_logs(reg["next_block"], head, dep["factory"], [POOL_CREATED]) if reg["next_block"] <= head else []
    flagged = []
    for lg in logs:
        reg["n_created"] += 1
        if lg.get("removed"):
            flagged.append({"kind": "pool_created", "block_number": _int(lg["blockNumber"]),
                            "log_index": _int(lg.get("logIndex")), "block_hash": lg.get("blockHash"),
                            "address": (lg.get("address") or "").lower()})   # kept (not trusted), audited later
        p = parse_pool_created(lg, quotes)
        if p:
            reg["pools"][p[0]] = p[1]
    reg["next_block"] = head + 1
    reg["flagged"] = flagged
    return reg


def block_time(anchors: list[list[int]], block: int) -> int | None:
    """Timestamp of `block` interpolated between sorted [block, ts] header anchors (pool age only; hours of error at
    worst on a long-ago pool, exact enough near the head where the young pools are)."""
    if not anchors:
        return None
    if block <= anchors[0][0]:
        return anchors[0][1]
    for (b0, t0), (b1, t1) in zip(anchors, anchors[1:]):
        if block <= b1:
            return int(t0 + (t1 - t0) * (block - b0) / max(1, b1 - b0))
    return anchors[-1][1]


# ----------------------------------------------------------------------------- activity sample
def sample_windows(head: int, windows: int, width: int, day_blocks: int) -> list[tuple[int, int]]:
    step = day_blocks // windows
    return [(head - i * step - width, head - i * step) for i in range(windows)]


def sample_activity(hs: HyperSync, deps: list[dict], head: int, windows: list[tuple[int, int]]) -> dict:
    sel = [{"topics": [[t]]} for t in sorted({d["swap_topic"] for d in deps})]
    counts: dict[str, int] = {}
    n, flagged, samples, enrich = 0, [], [], True
    enrichment_error = None
    for lo, hi in windows:
        if enrich:
            try:
                logs, _ = hs.logs(lo, hi, sel, [*ACTIVITY_FIELDS, "data", "topic0", "transaction_hash"],
                                  transaction_fields=["hash", "from"], optional=True)
                samples.extend(logs)
            except Exception:  # noqa: BLE001 - discard this WHOLE optional window, including earlier pages
                enrich, samples, enrichment_error = False, [], "optional_enrichment_unavailable"
                logs, _ = hs.logs(lo, hi, sel, ACTIVITY_FIELDS)
        else:
            logs, _ = hs.logs(lo, hi, sel, ACTIVITY_FIELDS)
        for lg in logs:
            a = (lg.get("address") or "").lower()
            counts[a] = counts.get(a, 0) + 1
            n += 1
            if lg.get("removed"):
                flagged.append(_flagged(lg, "swap"))
    return {"counts": counts, "n_logs": n, "blocks": sum(hi - lo for lo, hi in windows), "flagged": flagged,
            "samples": samples, "windows": windows, "enrichment_error": enrichment_error}


def audit_flagged(records: list[dict], header_hash) -> dict:
    """`header_hash(block) -> canonical block hash` (public RPC). Same statuses as defi-lp T2."""
    res, cache = [], {}
    for r in records:
        st = "UNVERIFIABLE"
        try:
            b = r["block_number"]
            if b not in cache:
                cache[b] = (header_hash(b) or "").lower()
            if r.get("block_hash") and cache[b]:
                st = "OK_CANONICAL_KEPT" if cache[b] == str(r["block_hash"]).lower() else "FAIL_ORPHAN_KEPT"
        except Exception:  # noqa: BLE001 - provider error -> unverifiable (never a pass)
            pass
        res.append({**r, "status": st})
    return {"n": len(res), "ok": sum(x["status"] == "OK_CANONICAL_KEPT" for x in res),
            "clean": all(x["status"] == "OK_CANONICAL_KEPT" for x in res), "records": res[:50]}


# ----------------------------------------------------------------------------- snapshot + rank (pure)
def lp_share(dex: str, fee_protocol: int) -> float:
    """Mean LP share of the swap fee (PoolMeta.lp_fee_share rules; pcs 3300/3300 -> 0.67)."""
    if dex == "uni_v3":
        d0, d1 = fee_protocol % 16, fee_protocol >> 4
        return ((1 - (1 / d0 if d0 else 0)) + (1 - (1 / d1 if d1 else 0))) / 2
    return ((1 - (fee_protocol % 65536) / 1e4) + (1 - (fee_protocol >> 16) / 1e4)) / 2


def measured_apr(prev: dict, now: dict, u0: float, u1: float, probe_usd: float, half_width: float,
                 path: list[dict] | None = None, u1_prev: float | None = None, spacing: int | None = None) -> dict | None:
    """Snapshots {ts, sp, liq, fg0, fg1}; u0 / u1 = USD per raw token at `now` (fees are valued then), `u1_prev` at
    `prev` (sizes the probe; default u1). The probe is placed at the window-start
    price (as a position opened at `prev` would be). `path` = the snapshots after `prev` up to and including `now`:
    the share of them whose price is inside the probe range scales the fee growth (C23f: without it the estimate
    overstated an exact virtual-position replay 1.2-6.5x on volatile memes; ~1.03x on pools that stayed in range).
    -> {eff_apr (in-range corrected), eff_apr_raw, in_range, lp_fees_usd_day, dt_h} or None."""
    dt = now["ts"] - prev["ts"]
    if dt <= 0 or prev["sp"] <= 0 or now["sp"] <= 0 or u1 <= 0 or u0 <= 0:
        return None
    d0 = ((now["fg0"] - prev["fg0"]) % U256) / Q128           # raw token0 per unit of in-range liquidity
    d1 = ((now["fg1"] - prev["fg1"]) % U256) / Q128
    s = prev["sp"] / Q96
    sa, sb = s * (1 - half_width) ** 0.5, s * (1 + half_width) ** 0.5
    if spacing:                                   # a real position: range rounded outward to the tick spacing
        tl = math.floor(math.log(sa * sa, 1.0001) / spacing) * spacing
        tu = math.ceil(math.log(sb * sb, 1.0001) / spacing) * spacing
        sa, sb = 1.0001 ** (tl / 2), 1.0001 ** (tu / 2)
    per_l = 2 * s - sa - s * s / sb                          # token1 raw per unit L of the probe at the start price
    l_probe = probe_usd / (u1_prev or u1) / per_l
    liq = max(int(now["liq"]), 0)
    pts = path or [now]
    # fee growth was earned on the liquidity active THEN, our future share is against the liquidity NOW (C23g: Q/USDT
    # liquidity x8 inside one window inflated fees x8). Each 2h segment's OWN fee-growth delta is credited on its lower
    # end liquidity (an add between samples is not credited), never above now (nor is a withdrawal). C35 review: a
    # time-average of the liquidity x the whole window's fee growth credited fees earned on 1 L at the average 34 L
    # ([1, 1, 100, 100] L, all fees in the first segment: 34x overstated).
    seq = [prev, *sorted((q for q in pts if q["ts"] > prev["ts"]), key=lambda q: q["ts"])]
    if seq[-1]["ts"] < now["ts"]:
        seq.append(now)
    if any("fg0" not in q or "fg1" not in q for q in seq):     # a path without fee growth: the window as one segment
        seq = [prev, now]
    pool_fees = 0.0                                           # USD the pool's in-range LPs earned over the window
    for a, b in zip(seq, seq[1:]):
        if b["ts"] <= a["ts"]:
            continue
        g0, g1 = ((b["fg0"] - a["fg0"]) % U256) / Q128, ((b["fg1"] - a["fg1"]) % U256) / Q128
        pool_fees += max(min(int(a["liq"]), int(b["liq"]), liq), 0) * (g0 * u0 + g1 * u1)
    per_l_usd = d0 * u0 + d1 * u1                             # USD per unit of liquidity in range all window
    l_fee = pool_fees / per_l_usd if per_l_usd > 0 else 0.0   # fee-weighted liquidity the fees were earned on
    dil = l_fee / (liq + l_probe) if liq + l_probe > 0 else 0.0
    raw_usd = l_probe * per_l_usd * dil
    inr = sum(sa * Q96 <= q["sp"] <= sb * Q96 for q in pts) / len(pts)
    ann = YEAR_S / dt / probe_usd
    return {"eff_apr": raw_usd * inr * ann, "eff_apr_raw": raw_usd * ann, "in_range": inr, "dt_h": dt / 3600,
            "lp_fees_usd_day": pool_fees * 86400 / dt, "liq_then_over_now": l_fee / liq if liq else None}


def _finite(v) -> bool:
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:
        return False


def sampled_apr(prev: dict, now: dict, u0: float, u1: float, probe_usd: float, half_width: float,
                samples: list[dict], windows: list, fee: int, dex: str,
                u1_prev: float | None = None, spacing: int | None = None) -> dict | None:
    """Estimate from the existing block-window Swap sample; never invert feeGrowth into pool fees.

    Each event contributes input*fee less the endpoint-configured protocol cut, shared independently against its
    reported AFTER-swap L. Crossed-step L and integer per-step rounding are unresolved: this is a sampled proxy,
    not an exact tick replay. USD uses window-end units, as measured_apr. PCS event protocol fields are cumulative
    informational values, not per-event deductions. Missing/malformed evidence supplies no score.
    """
    from eth_abi import decode
    from eth_abi.exceptions import DecodingError
    from lpbot.v3math import MAX_TICK, MIN_TICK, get_sqrt_ratio_at_tick, protocol_fee_cut

    try:
        if not all(_finite(v) and v > 0 for v in (u0, u1, probe_usd)):
            return None
        if not _finite(half_width) or not 0 < half_width < 1:
            return None
        if u1_prev is not None and (not _finite(u1_prev) or u1_prev <= 0):
            return None
        if type(fee) is not int or not 0 <= fee < 1_000_000 or type(spacing) is not int or spacing <= 0:
            return None
        if dex not in ("pcs_v3", "uni_v3") or not isinstance(samples, list) or not samples:
            return None
        for point in (prev, now):
            if not isinstance(point, dict) or any(type(point.get(k)) is not int for k in ("ts", "block", "sp", "fp")):
                return None
            if not 0 < point["sp"] < 1 << 160 or point["block"] < 0 or point["fp"] < 0:
                return None
        dt, blocks = now["ts"] - prev["ts"], now["block"] - prev["block"]
        if dt <= 0 or blocks <= 0 or prev["fp"] != now["fp"]:
            return None
        fp = prev["fp"]
        cuts = (fp % 65536, fp >> 16) if dex == "pcs_v3" else (fp % 16, fp >> 4)
        if (dex == "pcs_v3" and any(c > 10000 for c in cuts)) or (dex == "uni_v3" and any(c not in (0, 4, 5, 6, 7, 8, 9, 10) for c in cuts)):
            return None
        covered = []
        for lo, hi in windows:
            if type(lo) is not int or type(hi) is not int or lo >= hi:
                return None
            lo, hi = max(lo, prev["block"] + 1), min(hi, now["block"] + 1)
            if lo < hi:
                covered.append((lo, hi))
        merged = []
        for lo, hi in sorted(covered):
            if merged and lo <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(hi, merged[-1][1]))
            else:
                merged.append((lo, hi))
        share = sum(hi - lo for lo, hi in merged) / blocks
        if not 0 < share <= 1:
            return None
        s = prev["sp"] / Q96
        tl = math.floor(math.log(s * s * (1 - half_width), 1.0001) / spacing) * spacing
        tu = math.ceil(math.log(s * s * (1 + half_width), 1.0001) / spacing) * spacing
        if not MIN_TICK <= tl < tu <= MAX_TICK:
            return None
        sa, sb = get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu)
        per_l = 2 * s - sa / Q96 - s * s / (sb / Q96)
        lp = int(probe_usd / (u1 if u1_prev is None else u1_prev) / per_l)
        if not 0 < lp < 1 << 128:
            return None
        expected = T_SWAP_PCS if dex == "pcs_v3" else abi.T_SWAP_UNI
        types = ["int256", "int256", "uint160", "uint128", "int24"] + (["uint128", "uint128"] if dex == "pcs_v3" else [])
        ids, pool_usd, volume_usd, raw_usd, earned_usd, inside, count = set(), 0.0, 0.0, 0.0, 0.0, 0, 0
        for log in samples:
            if not isinstance(log, dict):
                return None
            block, index = log.get("block_number"), log.get("log_index")
            if type(block) is not int or type(index) is not int or index < 0:
                return None
            if not prev["block"] < block <= now["block"]:
                continue
            if not any(lo <= block < hi for lo, hi in merged) or log.get("removed") is not False:
                return None
            key = block, index
            if key in ids:
                return None
            ids.add(key)
            topics = log.get("topics")
            topic = topics[0] if isinstance(topics, (list, tuple)) and topics else log.get("topic0")
            body = log.get("data")
            if (not isinstance(topic, str) or topic.lower() != expected
                    or (log.get("topic0") is not None and log["topic0"] != topic)
                    or not isinstance(body, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", body)
                    or len(body) != 2 + 64 * len(types)):
                return None
            a0, a1, sp, liq, tick, *_ = decode(types, bytes.fromhex(body[2:]), strict=True)
            if not 0 < sp < 1 << 160 or not MIN_TICK <= tick <= MAX_TICK or liq <= 0:
                return None
            amounts = (a0, a1)
            positive = [i for i in (0, 1) if amounts[i] > 0]
            if len(positive) != 1 or amounts[1 - positive[0]] > 0:
                return None
            i = positive[0]
            gross = amounts[i] * fee // 1_000_000
            net = gross - protocol_fee_cut(dex, gross, fp, i == 0)
            usd = net * (u0 if i == 0 else u1)
            allocated = (net * lp // (liq + lp)) * (u0 if i == 0 else u1)
            pool_usd += usd
            volume_usd += amounts[i] * (u0 if i == 0 else u1)
            raw_usd += allocated
            in_range = sa <= sp < sb
            earned_usd += allocated if in_range else 0.0
            inside += in_range
            count += 1
        if not count:
            return None
        result = {"eff_apr": earned_usd / share * YEAR_S / dt / probe_usd,
                  "eff_apr_raw": raw_usd / share * YEAR_S / dt / probe_usd, "in_range": inside / count,
                  "dt_h": dt / 3600, "lp_fees_usd_day": pool_usd / share * 86400 / dt,
                  "volume_usd_day": volume_usd / share * 86400 / dt,
                  "liq_then_over_now": None, "eff_apr_method": SAMPLED_APR_METHOD,
                  "valid_sample_count": count, "sample_share": share}
        return result if all(_finite(v) and v >= 0 for k, v in result.items() if k not in ("eff_apr_method", "liq_then_over_now")) else None
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError, DecodingError):
        return None


def capped_apr(legacy: dict | None, sampled: dict | None, k: float = APR_CAP_MULTIPLIER) -> dict | None:
    """Keep the legacy ranking signal, capped by k times the sampled component; missing either means no score."""
    keys = ("eff_apr", "eff_apr_raw", "lp_fees_usd_day")
    if not _finite(k) or k < 1 or not isinstance(legacy, dict) or not isinstance(sampled, dict):
        return None
    if any(not _finite(component.get(key)) or component[key] < 0 for component in (legacy, sampled) for key in keys):
        return None
    if any(not _finite(component.get("dt_h")) or component["dt_h"] <= 0 for component in (legacy, sampled)):
        return None
    if not math.isclose(legacy["dt_h"], sampled["dt_h"], rel_tol=0, abs_tol=1e-9):
        return None
    if type(sampled.get("valid_sample_count")) is not int or sampled["valid_sample_count"] <= 0:
        return None
    if not _finite(sampled.get("sample_share")) or not 0 < sampled["sample_share"] <= 1:
        return None
    result = {**legacy, **{key: min(legacy[key], k * sampled[key]) for key in keys},
              "eff_apr_method": f"capped_legacy_sampled_k{k:g}_v1", "valid_sample_count": sampled["valid_sample_count"],
              "sample_share": sampled["sample_share"], "apr_cap_multiplier": k,
              "legacy_eff_apr": legacy["eff_apr"], "sampled_eff_apr": sampled["eff_apr"]}
    result["apr_capped"] = result["eff_apr"] < legacy["eff_apr"]
    result["in_range"] = result["eff_apr"] / result["eff_apr_raw"] if result["eff_apr_raw"] > 0 else 0.0
    return result


def apr_method_enabled(cfg: dict, ts: int) -> bool:
    if cfg.get("eff_apr_method") == APR_METHOD:
        return True
    since = cfg.get("eff_apr_method_since")
    if since is None:
        return False
    d = since if isinstance(since, datetime) else datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    return ts >= (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def sigma_from_snapshots(hist: list[dict], now_ts: float, lag_h: float = 48.0, min_points: int = 8,
                         min_span_h: float = 12.0, cap: float = 0.25, max_age_s: float = 3 * 3600) -> float | None:
    """Daily sigma of the pool price from the scanner's own ~2 h snapshots ({ts, sp}): a sigma seed for a pool the
    runner adds when GeckoTerminal's hourly candles are unavailable (C39). Each return is normalised to one hour
    (r / sqrt(dt_h)), then population std (mean removed, as strategy.sigma.lagged_sigma) x sqrt(24), capped.
    None with fewer than `min_points` snapshots or less than `min_span_h` of history inside the lag window, when the
    newest snapshot is older than `max_age_s` (the scanner's freshness limit, runner ONCHAIN_MAX_AGE_S: a series that
    stopped a day ago is not today's volatility; C39 review D), or when any ts / sp / return / variance / sigma is not
    a finite number (json.loads accepts Infinity / NaN; fail closed, C39 review E). sp 0 / missing = no price, skipped.
    Checked against the runner's own hourly sigma on its 15 tracked pools over the same ~28 h: within ~20 % except
    a 28-minute wick pool (AGT 0.225 vs 0.335); PONS 0.068 vs its GT seed 0.067."""
    if not _finite(now_ts):
        return None
    lo = now_ts - lag_h * 3600
    pts = []
    for h in hist:
        ts, sp = h.get("ts"), h.get("sp", 0)
        if not _finite(ts) or not _finite(sp):
            return None
        if sp > 0 and lo <= ts < now_ts:
            pts.append((ts, math.log(sp)))
    pts.sort()
    if len(pts) < max(min_points, 3) or (pts[-1][0] - pts[0][0]) < min_span_h * 3600:
        return None
    if now_ts - pts[-1][0] > max_age_s:
        return None
    rets = [2 * (b[1] - a[1]) / math.sqrt((b[0] - a[0]) / 3600) for a, b in zip(pts, pts[1:]) if b[0] > a[0]]
    if len(rets) < 2 or not all(math.isfinite(r) for r in rets):
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    if not math.isfinite(var):
        return None
    sig = math.sqrt(var) * math.sqrt(24)
    return min(sig, cap) if math.isfinite(sig) else None


def pick_prev(hist: list[dict], now_ts: int, min_dt_h: float, target_dt_h: float) -> dict | None:
    ok = [h for h in hist if now_ts - h["ts"] >= min_dt_h * 3600]
    return min(ok, key=lambda h: abs(now_ts - h["ts"] - target_dt_h * 3600)) if ok else None


def _capped_onchain_row(chain, pool, hist, registry, tokens, count, sample_share, usd_quote, now_ts, cfg,
                        samples, windows, sample_error=None):
    """A new-method pool always has an identity row, including when its measurement is unavailable."""
    t0, t1, fee, qi, created, dex, tradable = registry
    q_addr, r_addr = (t0, t1) if qi == 0 else (t1, t0)
    tq, tr = tokens.get(q_addr) or {}, tokens.get(r_addr) or {}
    row = {"chain": chain, "pool": pool, "dex": dex, "tradable": tradable, "fee": fee / 1e6,
           "name": f"{tr.get('symbol', '?')} / {tq.get('symbol', '?')} {fee / 1e4:g}%",
           "base": (tr.get("symbol") or "").upper(), "base_addr": r_addr,
           "quote": (tq.get("symbol") or "").upper(), "quote_addr": q_addr,
           "age_d": (now_ts - created) / 86400 if created else None,
           "tvl": None, "quote_tvl_usd": None, "vol24": None, "tx24": None,
           "base_usd": None, "quote_usd": None, "eff_apr": None, "eff_apr_raw": None,
           "in_range": None, "dt_h": None, "lp_share": None, "sampled_swaps": count, "estimated": True,
           "eff_apr_method": APR_METHOD, "valid_sample_count": 0, "apr_reason": "snapshot_history_incomplete"}
    if not isinstance(hist, (list, tuple)) or not hist:
        return row
    required = ("ts", "block", "sp", "fp", "liq", "fg0", "fg1")
    for h in hist:
        if (not isinstance(h, dict) or any(type(h.get(key)) is not int for key in required)
                or h["ts"] < 0 or h["block"] < 0 or not 0 < h["sp"] < 1 << 160
                or h["fp"] < 0 or h["liq"] < 0 or any(not 0 <= h[key] < U256 for key in ("fg0", "fg1"))):
            return row
    now = hist[-1]
    if any(b["ts"] <= a["ts"] or b["block"] <= a["block"] for a, b in zip(hist, hist[1:])):
        row["apr_reason"] = "snapshot_history_not_ordered"
        return row
    if now["ts"] < now_ts - 3 * 3600:
        row["apr_reason"] = "stale_snapshot"
        return row
    uq = usd_quote.get(q_addr)
    if not _finite(uq) or uq <= 0 or not _finite(sample_share) or not 0 < sample_share <= 1:
        row["apr_reason"] = "quote_price_or_sample_share_unavailable"
        return row
    p = now["sp"] * now["sp"] / (1 << 192)
    u0, u1 = (uq, uq / p) if qi == 0 else (uq * p, uq)
    qbal = now.get("qbal")
    if (not _finite(qbal) or qbal < 0 or not all(_finite(v) and v > 0 for v in (u0, u1))
            or not _finite(2 * qbal * uq) or type(count) is not int or count < 0 or not _finite(count / sample_share)):
        row["apr_reason"] = "snapshot_price_or_balance_unavailable"
        return row
    row.update(tvl=2 * qbal * uq, quote_tvl_usd=qbal * uq, tx24=int(count / sample_share),
               base_usd=(u0 if qi == 1 else u1) * 10 ** tr.get("decimals", 18),
               quote_usd=uq * 10 ** tq.get("decimals", 18), lp_share=lp_share(dex, now["fp"]))
    prev = pick_prev(hist[:-1], now["ts"], cfg["min_dt_h"], cfg["target_dt_h"])
    if prev is None:
        row["apr_reason"] = "measurement_window_unavailable"
        return row
    if sample_error is not None:
        row["apr_reason"] = sample_error
        return row
    path = [h for h in hist if h["ts"] > prev["ts"]]
    u1p = None if qi == 1 else uq * (1 << 192) / (prev["sp"] * prev["sp"])
    measured = sampled_apr(prev, now, u0, u1, cfg["probe_usd"], cfg["half_width"], samples,
                           windows, fee, dex, u1p, now.get("spacing"))
    if measured is None:
        row["apr_reason"] = "sampled_apr_unavailable"
        return row
    row["valid_sample_count"] = measured["valid_sample_count"]
    try:
        legacy = measured_apr(prev, now, u0, u1, cfg["probe_usd"], cfg["half_width"], path, u1p, now.get("spacing"))
        capped = capped_apr(legacy, measured)
    except (ArithmeticError, KeyError, TypeError, ValueError):
        capped = None
    if capped is None:
        row["apr_reason"] = "legacy_apr_unavailable"
        return row
    share = row["lp_share"]
    vol = capped["lp_fees_usd_day"] / (fee / 1e6 * share) if fee and share > 0 else measured["volume_usd_day"]
    row.update({key: capped[key] for key in ("eff_apr", "eff_apr_raw", "in_range", "dt_h", "apr_cap_multiplier",
                                           "legacy_eff_apr", "sampled_eff_apr", "apr_capped")})
    row.update(vol24=vol, lp_fees_usd_day=capped["lp_fees_usd_day"], apr_reason=None)
    return row


def onchain_rows(chain: str, reg_pools: dict, snaps: dict, tokens: dict, counts: dict,
                 sample_share: float, usd_quote: dict, now_ts: int, cfg: dict, *, activity: dict | None = None) -> list[dict]:
    """Rows in universe.parse_pools shape (so select_candidates can consume them later) + measured fields."""
    rows = []
    default_new = apr_method_enabled(cfg, now_ts)
    sampled = {}
    invalid_samples = False
    for log in (activity or {}).get("samples") or []:
        if isinstance(log, dict) and isinstance(log.get("address"), str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", log["address"]):
            sampled.setdefault(log["address"].lower(), []).append(log)
        else:
            invalid_samples = True
    if invalid_samples:
        sampled = {}  # A malformed unassigned event could belong to any pool; do not score a partial remainder.
    for pool, hist in snaps.items():
        if pool not in reg_pools:
            continue
        use_new = default_new
        if isinstance(hist, (list, tuple)) and hist and isinstance(hist[-1], dict) and _finite(hist[-1].get("ts")):
            use_new = apr_method_enabled(cfg, hist[-1]["ts"])
        if use_new:
            rows.append(_capped_onchain_row(chain, pool, hist, reg_pools[pool], tokens, counts.get(pool, 0),
                        sample_share, usd_quote, now_ts, cfg, sampled.get(pool, []), (activity or {}).get("windows", []),
                        "unassigned_sample_log" if invalid_samples else None))
            continue
        if not hist:
            continue
        t0, t1, fee, qi, created, dex, tradable = reg_pools[pool]
        now = hist[-1]
        if now["ts"] < now_ts - 3 * 3600:          # not refreshed this scan (inactive), keep history only
            continue
        q_addr, r_addr = (t0, t1) if qi == 0 else (t1, t0)
        uq = usd_quote.get(q_addr)
        if not uq:
            continue
        p = now["sp"] * now["sp"] / (1 << 192)                # raw token1 per raw token0
        if p <= 0:
            continue
        u0, u1 = (uq, uq / p) if qi == 0 else (uq * p, uq)
        prev = pick_prev(hist[:-1], now["ts"], cfg["min_dt_h"], cfg["target_dt_h"])
        path = [h for h in hist if prev and h["ts"] > prev["ts"]]
        u1p = None if not prev or qi == 1 else uq * (1 << 192) / max(1, prev["sp"] * prev["sp"])
        m = measured_apr(prev, now, u0, u1, cfg["probe_usd"], cfg["half_width"], path, u1p, now.get("spacing")) if prev else None
        share = lp_share(dex, now.get("fp", 0))
        tq, tr = tokens.get(q_addr) or {}, tokens.get(r_addr) or {}
        q_usd = now.get("qbal", 0) * uq
        vol = m["lp_fees_usd_day"] / (fee / 1e6 * share) if m and fee and share > 0 else None
        rows.append({
            "chain": chain, "pool": pool, "dex": dex, "tradable": tradable, "fee": fee / 1e6,
            "name": f"{tr.get('symbol', '?')} / {tq.get('symbol', '?')} {fee / 1e4:g}%",
            "tvl": 2 * q_usd, "quote_tvl_usd": q_usd, "vol24": vol, "tx24": int(counts.get(pool, 0) / sample_share),
            "age_d": (now_ts - created) / 86400 if created else None,
            "base": (tr.get("symbol") or "").upper(), "base_addr": r_addr,
            "quote": (tq.get("symbol") or "").upper(), "quote_addr": q_addr,
            "base_usd": (u0 if qi == 1 else u1) * 10 ** tr.get("decimals", 18),
            "quote_usd": uq * 10 ** tq.get("decimals", 18),
            "eff_apr": m["eff_apr"] if m else None, "eff_apr_raw": m["eff_apr_raw"] if m else None,
            "in_range": m["in_range"] if m else None, "dt_h": m["dt_h"] if m else None, "lp_share": share,
            "sampled_swaps": counts.get(pool, 0), "estimated": True})
    return rows


def select_onchain(rows: list[dict], ucfg: dict, ecfg: dict, exclude: set[str] = frozenset()) -> list[dict]:
    """The same floors as the GeckoTerminal path (TVL, volume, trades, age, meme symbol rules) on on-chain numbers, then
    the measured eff_apr floor (entry.min_eff_apr) instead of the advertised APR; ranked by measured eff_apr."""
    out = []
    for r in rows:
        key = f"{r['chain']}:{r['pool']}"
        risky = r["base"]
        if key in exclude or not r["tradable"] or r["eff_apr"] is None or r["vol24"] is None:
            continue
        if not risky or risky in STABLE_SYMS or risky in NON_MEME or "USD" in risky:
            continue
        if (r["tvl"] < ucfg["min_tvl_usd"] or r["vol24"] < ucfg["min_vol24_usd"] or r["tx24"] < ucfg["min_tx24"]
                or r["age_d"] is None or r["age_d"] < ucfg["min_age_d"]):
            continue
        if r["eff_apr"] < float(ecfg.get("min_eff_apr", 0)):
            continue
        # the fields entry_gate reads from a GT candidate (C26: without them every on-chain candidate KeyError'd there);
        # an on-chain row's base side is always the risky one, its "advertised" APR is the measured one
        out.append({**r, "key": key, "risky": risky, "risky_addr": r["base_addr"], "adv_apr": r["eff_apr"]})
    out.sort(key=lambda x: -x["eff_apr"])
    return out


def compare(onchain: list[dict], oc_cands: list[dict], gt_rows: list[dict], gt_cands: list[dict]) -> dict:
    """Recall + metric agreement against the GeckoTerminal per-DEX listing taken in the same scan."""
    k = lambda r: f"{r['chain']}:{r['pool']}"  # noqa: E731
    oc, gt = {k(r): r for r in onchain}, {k(r): r for r in gt_rows}
    a, b = {c["key"] for c in oc_cands}, {c["key"] for c in gt_cands}
    why = {}
    for key in sorted(b - a):
        r = oc.get(key)
        why[key] = ("not snapshotted (not in registry / too few sampled swaps)" if r is None else
                    "no 24h-window measurement yet" if r["eff_apr"] is None else
                    f"floors: tvl {r['tvl']:,.0f} vol {r['vol24'] or 0:,.0f} tx {r['tx24']} eff_apr {r['eff_apr']:.2f}")
    both = [key for key in oc if key in gt and oc[key]["vol24"] and gt[key]["vol24"] and gt[key]["tvl"]]
    ratios = {key: {"vol24": oc[key]["vol24"] / gt[key]["vol24"], "tvl": oc[key]["tvl"] / gt[key]["tvl"]}
              for key in both}

    def med(xs):
        xs, n = sorted(xs), len(xs)
        return None if not n else xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2
    return {"onchain_candidates": sorted(a), "gt_candidates": sorted(b), "both": sorted(a & b),
            "only_onchain": sorted(a - b), "only_gt": sorted(b - a), "only_gt_why": why,
            "gt_rows_seen_onchain": sum(1 for key in gt if key in oc), "gt_rows": len(gt),
            "median_vol24_ratio": med([v["vol24"] for v in ratios.values()]),
            "median_tvl_ratio": med([v["tvl"] for v in ratios.values()]), "n_compared": len(ratios)}


def daily_summary(lines: list[dict], since: float) -> dict:
    """Per chain over the shadow scans since `since` (history.jsonl lines): health, audit, candidate recall vs
    GeckoTerminal (unions over the scans) and the median metric ratios (on-chain / GeckoTerminal)."""
    out: dict[str, dict] = {}
    for ln in lines:
        if ln.get("ts", 0) < since:
            continue
        for ch, d in (ln.get("chains") or {}).items():
            s = out.setdefault(ch, {"scans": 0, "errors": 0, "audit_unclean": 0, "flagged": 0, "oc": set(), "gt": set(),
                                    "why": {}, "vol": [], "tvl": [], "last": None, "gt_errors": 0})
            s["scans"] += 1
            if "error" in d:
                s["errors"] += 1
                continue
            s["last"] = {k: d.get(k) for k in ("registry_eligible", "active", "snapshotted", "measured", "candidates",
                                                "sampled_swaps", "secs")}
            a = d.get("audit") or {}
            s["flagged"] += a.get("n", 0)
            s["audit_unclean"] += 0 if a.get("clean", True) else 1
            c = d.get("compare")
            if c is None:
                s["gt_errors"] += 1
                continue
            s["oc"] |= set(c["onchain_candidates"])
            s["gt"] |= set(c["gt_candidates"])
            s["why"].update(c.get("only_gt_why") or {})
            for k, xs in (("median_vol24_ratio", s["vol"]), ("median_tvl_ratio", s["tvl"])):
                if c.get(k) is not None:
                    xs.append(c[k])

    def med(xs):
        xs, n = sorted(xs), len(xs)
        return None if not n else xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2
    res = {}
    for ch, s in out.items():
        only_gt = sorted(s["gt"] - s["oc"])
        res[ch] = {"scans": s["scans"], "errors": s["errors"], "gt_errors": s["gt_errors"],
                   "audit_unclean": s["audit_unclean"], "flagged": s["flagged"], "last": s["last"],
                   "onchain_candidates": len(s["oc"]), "gt_candidates": len(s["gt"]), "both": len(s["oc"] & s["gt"]),
                   "only_onchain": sorted(s["oc"] - s["gt"]), "only_gt": only_gt,
                   "only_gt_why": {k: s["why"].get(k) for k in only_gt},
                   "median_vol24_ratio": med(s["vol"]), "median_tvl_ratio": med(s["tvl"])}
    return res
