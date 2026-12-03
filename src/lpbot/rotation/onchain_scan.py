"""Shadow on-chain discovery scan (M4a C23e): one pass over both chains -> `<out>/universe_onchain.json` (latest) and one
line in `<out>/history.jsonl`. State kept in `<out>`: factory registries, per-pool snapshots, token metadata. Never
touches `m4/paper_state` or `m4/live_state`. See rotation/onchain_universe.py for the method.
  uv run python -m lpbot.rotation.onchain_scan --out ../m4/onchain_universe
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic as _monotonic

from lpbot import config
from lpbot.chain import abi, secrets, snapshot
from lpbot.chain.rpc import Rpc
from lpbot.rotation import entry_gate as EG
from lpbot.rotation import onchain_universe as OU
from lpbot.rotation import universe as UV

HEAD_MARGIN = 100          # stay behind both the public head and HyperSync's height
DISCOVERY_QUOTE_LIMIT = 20  # independent budget: at most one additional existing-size multicall batch per chain


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load(p: Path, default):
    return json.loads(p.read_text()) if p.exists() else default


def _save(p: Path, d) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(d, default=str))
    tmp.replace(p)


def _token_meta(rpc, tokens: dict, addrs: list[str]) -> None:
    need = [a for a in addrs if a not in tokens]
    for i in range(0, len(need), 100):
        chunk = need[i:i + 100]
        calls = [c for a in chunk for c in ((a, True, abi.SEL["symbol"]), (a, True, abi.SEL["decimals"]))]
        _, _, res = snapshot.aggregate(rpc, calls)
        for j, a in enumerate(chunk):
            (ok_s, rs), (ok_d, rd) = res[2 * j], res[2 * j + 1]
            try:
                sym = abi.dec_string(rs) if ok_s else "?"
            except Exception:  # noqa: BLE001
                sym = "?"
            try:
                dec = abi.dec_uint(rd) if ok_d else 18
            except Exception:  # noqa: BLE001
                dec = 18
            tokens[a] = {"symbol": sym[:32], "decimals": dec}


def _snapshot(rpc, pools: list[str], reg_pools: dict) -> dict[str, dict]:
    out = {}
    for i in range(0, len(pools), 60):
        chunk = pools[i:i + 60]
        calls = []
        for p in chunk:
            t0, t1, _, qi = reg_pools[p][:4]
            q = t0 if qi == 0 else t1
            calls += [(p, True, abi.SEL["slot0"]), (p, True, abi.SEL["liquidity"]),
                      (p, True, abi.SEL["feeGrowthGlobal0X128"]), (p, True, abi.SEL["feeGrowthGlobal1X128"]),
                      (q, True, abi.SEL["balanceOf"] + p[2:].rjust(64, "0")), (p, True, abi.SEL["tickSpacing"])]
        blk, ts, res = snapshot.aggregate(rpc, calls)
        for j, p in enumerate(chunk):
            r = res[6 * j:6 * j + 6]
            if not all(ok for ok, _ in r):
                continue
            try:
                sp, tick, fp = abi.dec_slot0(r[0][1])
                out[p] = {"ts": ts, "block": blk, "sp": sp, "tick": tick, "fp": fp, "liq": abi.dec_uint(r[1][1]),
                          "fg0": abi.dec_uint(r[2][1]), "fg1": abi.dec_uint(r[3][1]), "qbal": abi.dec_uint(r[4][1]),
                          "spacing": abi.dec_uint(r[5][1])}        # the pool's own tickSpacing() (any tier, C28)
            except Exception:  # noqa: BLE001 - not a v3 pool shape
                continue
    return out


def quote_usd(rpc, c: dict, tokens: dict, *, ref_out: dict | None = None) -> dict[str, float]:
    """USD per RAW unit of each quote token: stables at 1, wrapped native from the chain's usd_ref_pool (stable/native)
    slot0. Local on purpose: the paper path never imports exec/ (test_wp7_exec)."""
    _token_meta(rpc, tokens, sorted(quote_set_of(c)))
    out = {s.lower(): 1.0 / 10 ** tokens[s.lower()]["decimals"] for s in c.get("stables", [])}
    ref = snapshot.pool_meta(rpc, c["dex"], c["usd_ref_pool"])
    if ref_out is not None:
        ref_out["meta"] = ref
    sp, _, _ = abi.dec_slot0(rpc.eth_call(ref.address, abi.enc_call("slot0")))
    p = sp * sp / (1 << 192)                                   # raw token1 per raw token0
    wn = c["wrapped_native"].lower()
    a0, a1 = ref.token0.address.lower(), ref.token1.address.lower()
    if a1 == wn and a0 in out:
        out[wn] = out[a0] / p
    elif a0 == wn and a1 in out:
        out[wn] = p * out[a1]
    return out


def quote_set_of(c: dict) -> set[str]:
    return OU.quote_set(c)


def _shadow_load(p: Path, default):
    """Optional discovery state cannot make the established scanner fail."""
    try:
        value = _load(p, default)
        return value if isinstance(value, type(default)) else default
    except (OSError, ValueError):
        return default


def _publish_discovery(ch, out, rows, snaps, tokens, counts, samples, usd_quote, cfg, now,
                       captured, ref, c, share, rpc, legacy_registry, enrichment_error=None, sample_windows=None):
    """Publish isolated P2 features AFTER capturing the complete legacy result. No legacy state is written here."""
    extra_rows, extra_hist, extra_error = [], {}, None
    try:
        path = out / f"discovery_registry_{ch}.json"
        registry = _shadow_load(path, {})
        registry.update(captured)
        if ref is not None:
            t0, t1 = ref.token0.address.lower(), ref.token1.address.lower()
            if t0 in OU.quote_set(c) and t1 in OU.quote_set(c):
                registry.setdefault(ref.address.lower(), [t0, t1, ref.fee, 0, None, c["dex"], True])
        _save(path, registry)
        hist_path = out / f"discovery_snapshots_{ch}.json"
        extra = _shadow_load(hist_path, {})
        active = sorted((p for p in registry if counts.get(p, 0) >= cfg["min_samples"]),
                        key=lambda p: (-counts[p], p))
        keep = sorted(p for p, e in extra.items() if p in registry and now - e.get("last_active", 0) <= cfg["keep_h"] * 3600)
        seed = [ref.address.lower()] if ref is not None and ref.address.lower() in registry else []
        want = list(dict.fromkeys(seed + active + keep))[:DISCOVERY_QUOTE_LIMIT]
        st = _snapshot(rpc, want, registry) if want else {}
        for p, s in st.items():
            e = extra.setdefault(p, {"last_active": 0, "hist": []})
            if p in seed or counts.get(p, 0) >= cfg["min_samples"]:
                e["last_active"] = now
            e["hist"] = [h for h in e["hist"] if s["ts"] - h["ts"] <= (cfg["target_dt_h"] + 8) * 3600] + [s]
        extra = {p: e for p, e in extra.items() if now - e.get("last_active", 0) <= cfg["keep_h"] * 3600}
        _save(hist_path, extra)
        extra_hist = {p: e["hist"] for p, e in extra.items()}
        extra_rows = OU.onchain_rows(ch, registry, extra_hist, tokens, counts, share, usd_quote,
                                    max((s["ts"] for s in st.values()), default=int(now)), cfg)
    except Exception as error:  # noqa: BLE001 - independent quote-pair coverage must never replace legacy cands
        registry, extra_error = {}, type(error).__name__
    try:
        from lpbot.rotation.discovery import build_discovery, select_top_meme
        primary_histories = {p: e["hist"] for p, e in snaps.items()}
        histories = {**primary_histories, **extra_hist}
        latest = [h[-1].get("ts") for h in histories.values()
                  if isinstance(h, (list, tuple)) and h and isinstance(h[-1], dict)]
        clock = max(int(now), max((ts for ts in latest if type(ts) is int), default=int(now)))
        discovery_rows = OU.onchain_rows(ch, {**legacy_registry, **registry}, histories, tokens, counts, share, usd_quote,
                                         clock, {**cfg, "eff_apr_method": OU.APR_METHOD},
                                         activity={"samples": samples, "windows": sample_windows or []})
        payload = build_discovery(ch, discovery_rows, histories, samples,
                                  {**legacy_registry, **registry}, clock, primary_histories=primary_histories)
        payload["top_meme"] = select_top_meme(payload["rows"])
        payload.update(scan_ts=int(now), extra_quote_error=extra_error, extra_quote_pools=len(extra_rows),
                       enrichment_error=enrichment_error)
        _save(out / f"discovery_{ch}.json", payload)
    except Exception as error:  # noqa: BLE001 - only a new feature file records P2 failure
        try:
            _save(out / f"discovery_{ch}.json", {"chain": ch, "scan_ts": int(now), "error_class": type(error).__name__,
                                               "eff_apr_method": OU.APR_METHOD,
                                               "rows": [], "top_steady": [], "top_wash": []})
        except OSError:
            pass


def scan_chain(ch: str, out: Path, chains_cfg: dict, targets: dict, cfg: dict, now: float, hs=None, rpc=None,
               logs_rpc=None, gt_scan=UV.scan, *, deferred: list | None = None) -> dict:
    t_start = time.time()
    c = chains_cfg[ch]
    rpc = rpc or Rpc(ch, use_hyperrpc=False)
    hs = hs or OU.HyperSync(ch)
    quotes = OU.quote_set(c)
    head = rpc.head() - HEAD_MARGIN
    logs_rpc = logs_rpc or Rpc(ch, use_hyperrpc=True)
    h_new, h_old = rpc.block_header(head), rpc.block_header(head - 20000)
    anc_path = out / f"anchors_{ch}.json"
    anchors = {b: t for b, t in _load(anc_path, [])}
    if not anchors:                                    # once: 64 evenly spaced headers for pool ages (~6 s each on RH)
        from concurrent.futures import ThreadPoolExecutor
        bs = list(range(1, head, max(1, head // 64)))
        with ThreadPoolExecutor(16) as ex:
            ts = ex.map(lambda b: _int(logs_rpc.call("eth_getBlockByNumber", [hex(b), False], hyper=True)["timestamp"]), bs)
            anchors.update(zip(bs, ts))
    anchors.update({head - 20000: _int(h_old["timestamp"]), head: _int(h_new["timestamp"])})
    anchors = sorted([b, t] for b, t in anchors.items())
    _save(anc_path, anchors)
    reg_pools, flagged, n_created, captured = {}, [], 0, {}
    for dep in OU.deployments(chains_cfg)[ch]:
        path = out / f"registry_{ch}_{dep['dex']}_{dep['factory'][:10]}.json"
        def registry_logs(f, t, a, tp):
            logs = logs_rpc.get_logs(f, t, a, tp, hyper=True)
            for lg in logs:
                try:
                    t0, t1 = OU._addr(lg["topics"][1]), OU._addr(lg["topics"][2])
                    if t0 in quotes and t1 in quotes:
                        p, v = OU.parse_pool_created(lg, {t0})
                        captured[p] = [*v[:4], OU.block_time(anchors, v[4]), dep["dex"], dep["tradable"]]
                except (ValueError, KeyError, TypeError, IndexError):
                    pass
            return logs
        reg = OU.update_registry(registry_logs, dep, _load(path, None), head, quotes)
        flagged += reg.pop("flagged")
        _save(path, reg)
        n_created += reg["n_created"]
        for pool, v in reg["pools"].items():
            reg_pools[pool] = [*v[:4], OU.block_time(anchors, v[4]), dep["dex"], dep["tradable"]]
    t_reg = time.time() - t_start
    day_blocks = int(20000 / max(1, _int(h_new["timestamp"]) - _int(h_old["timestamp"])) * 86400) \
        or cfg["blocks_per_day"][ch]
    wins = OU.sample_windows(head, cfg["windows"], cfg["width"][ch], day_blocks)
    act = OU.sample_activity(hs, OU.deployments(chains_cfg)[ch], head, wins)
    flagged += act["flagged"]
    share = act["blocks"] / day_blocks
    counts = {p: n for p, n in act["counts"].items() if p in reg_pools}
    snaps_path = out / f"snapshots_{ch}.json"
    snaps = _load(snaps_path, {})
    keep = [p for p, s in snaps.items() if now - s.get("last_active", 0) <= cfg["keep_h"] * 3600 and p in reg_pools]
    active = sorted((p for p, n in counts.items() if n >= cfg["min_samples"]), key=lambda p: -counts[p])
    want = list(dict.fromkeys(active + keep))[: cfg["max_snap"]]
    tok_path = out / f"tokens_{ch}.json"
    tokens = _load(tok_path, {})
    _token_meta(rpc, tokens, sorted({a for p in want for a in reg_pools[p][:2]}))
    _save(tok_path, tokens)
    st = _snapshot(rpc, want, reg_pools)
    for p, s in st.items():
        e = snaps.setdefault(p, {"last_active": 0, "hist": []})
        if p in counts and counts[p] >= cfg["min_samples"]:
            e["last_active"] = now
        e["hist"] = [h for h in e["hist"] if s["ts"] - h["ts"] <= (cfg["target_dt_h"] + 8) * 3600] + [s]
    snaps = {p: e for p, e in snaps.items() if now - e.get("last_active", 0) <= cfg["keep_h"] * 3600}
    _save(snaps_path, snaps)
    ref_info = {}
    usd_quote = quote_usd(rpc, c, tokens, ref_out=ref_info)
    rows = OU.onchain_rows(ch, reg_pools, {p: e["hist"] for p, e in snaps.items()}, tokens, counts, share, usd_quote,
                           int(st[next(iter(st))]["ts"]) if st else int(now), cfg, activity=act)
    u, e = targets["universe"], targets["universe"]["entry"]
    cands = OU.select_onchain(rows, u, e)
    audit = OU.audit_flagged(flagged, lambda b: rpc.block_header(b)["hash"])
    gt = {"error": None, "rows": [], "cands": []}
    if gt_scan is not None:
        try:
            gt["rows"] = UV.fill_onchain_fees(gt_scan([ch], int(u["gt_pages"]), now), u,
                                              lambda _c, p: abi.dec_uint(rpc.eth_call(p, abi.SEL["fee"])) / 1e6)
            gt["cands"] = UV.select_candidates(gt["rows"], chains_cfg, {**u, "top_n": 50}, set())
        except Exception as ex:  # noqa: BLE001 - GT down: the comparison is skipped for this scan
            gt["error"] = secrets.redact(f"{type(ex).__name__}: {ex}")[:200]
    cmp = OU.compare(rows, cands, gt["rows"], gt["cands"]) if not gt["error"] and gt_scan is not None else None
    result = {"chain": ch, "head": head, "day_blocks": day_blocks, "registry_created": n_created,
            "registry_eligible": len(reg_pools), "sampled_blocks": act["blocks"], "sampled_swaps": act["n_logs"],
            "sampled_in_registry": sum(counts.values()), "active": len(active), "snapshotted": len(st),
            "measured": sum(1 for r in rows if r["eff_apr"] is not None), "candidates": len(cands),
            "hypersync_calls": hs.calls, "secs_registry": round(t_reg, 1), "audit": {k: audit[k] for k in ("n", "ok", "clean")},
            "audit_records": audit["records"], "gt_error": gt["error"], "compare": cmp, "secs": round(time.time() - t_start, 1),
            "top": [{k: r[k] for k in ("key", "name", "dex", "tvl", "quote_tvl_usd", "vol24", "tx24", "age_d", "fee",
                                       "eff_apr", "dt_h", "sampled_swaps")} for r in cands[:20]],
            "top_measured": sorted(({k: r[k] for k in ("pool", "name", "dex", "tradable", "tvl", "vol24", "tx24",
                                                         "eff_apr", "dt_h")} for r in rows if r["eff_apr"] is not None),
                                   key=lambda x: -x["eff_apr"])[:30],
            # full candidate rows (every field entry_gate reads): what the runner gates when universe.source is
            # "onchain" (C29); not copied into history.jsonl
            "cands": cands[:50]}
    def publish():
        _publish_discovery(ch, out, rows, snaps, tokens, act["counts"], act.get("samples") or [], usd_quote, cfg, now,
                           captured, ref_info.get("meta"), c, share, rpc, reg_pools, act.get("enrichment_error"), wins)
    if deferred is None:
        publish()
    else:
        deferred.append((ch, publish))
    return result


def _int(v) -> int:
    return OU._int(v)


def scan_cfg(targets: dict) -> dict:
    """Scanner settings with the eff_apr probe derived from the slot capital (entry_gate.sized_entry; ValueError on a
    config that cannot size it)."""
    return {**OU.DEFAULTS, "probe_usd": EG.sized_entry(targets, targets["universe"].get("slot", "satellite"))["eff_probe_usd"],
            "eff_apr_method_since": targets["universe"]["entry"].get("eff_apr_method_since")}


def run(out: Path, chains: list[str], gt: bool = True, now: float | None = None, *, v4_scan: bool = False) -> dict:
    import fcntl
    out.mkdir(parents=True, exist_ok=True)
    lock = open(out / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("another onchain_scan holds the lock; exiting") from None
    now = time.time() if now is None else now
    chains_cfg, targets = config.load("chains"), config.load("targets")
    res = {"ts": int(now), "iso": _iso(now), "chains": {}}
    try:                                     # C35: the eff_apr probe is the satellite capital x eff_probe_multiple
        cfg = scan_cfg(targets)
    except ValueError as e:                  # recorded per chain, so the runner's onchain source falls back to GT
        cfg, err = None, secrets.redact(f"entry probe sizing: {e}")[:300]
    deferred = []
    for ch in chains:
        if cfg is None:
            res["chains"][ch] = {"chain": ch, "error": err}
            continue
        try:
            res["chains"][ch] = scan_chain(ch, out, chains_cfg, targets, cfg, now, gt_scan=UV.scan if gt else None,
                                           deferred=deferred)
        except Exception as e:  # noqa: BLE001 - one chain failing does not stop the other
            res["chains"][ch] = {"chain": ch, "error": secrets.redact(f"{type(e).__name__}: {e}")[:300]}
    _save(out / "universe_onchain.json", res)
    sidecar_secs, sidecar_errors = {}, {}
    for ch, publish in deferred:
        start = _monotonic()
        try:
            publish()
        except Exception as error:  # noqa: BLE001 - legacy publication is already complete
            sidecar_errors[ch] = type(error).__name__
        finally:
            sidecar_secs[ch] = round(max(0, _monotonic() - start), 3)
    line = {"ts": res["ts"], "iso": res["iso"], "chains": {
        ch: {k: v for k, v in d.items() if k not in ("top", "top_measured", "audit_records", "cands")} for ch, d in res["chains"].items()}}
    line["discovery"] = {}
    for ch in chains:
        d = _shadow_load(out / f"discovery_{ch}.json", {})
        line["discovery"][ch] = ({"steady": len(d.get("top_steady") or []), "wash": len(d.get("top_wash") or []),
                                  "rows": len(d.get("rows") or []), "error_class": d.get("error_class"),
                                  "extra_quote_error": d.get("extra_quote_error"),
                                  "enrichment_error": d.get("enrichment_error")}
                                 if d.get("scan_ts") == int(now) else {"error_class": "Unavailable"})
        line["discovery"][ch]["sidecar_secs"] = sidecar_secs.get(ch, 0.0)
        if ch in sidecar_errors:
            line["discovery"][ch]["error_class"] = sidecar_errors[ch]
    with (out / "history.jsonl").open("a") as f:
        f.write(json.dumps(line, default=str) + "\n")
    if v4_scan:
        try:
            from lpbot.v4.codec import V4_DEPLOYMENTS
            from lpbot.v4.live_scan import scan_v4_chain
            for ch in chains:
                if ch in V4_DEPLOYMENTS:
                    try:
                        scan_v4_chain(ch, out, chains_cfg, now)
                    except Exception as v4_err:  # noqa: BLE001 - v4 sidecar must never break v3 publication
                        print(f"v4_scan {ch}: {type(v4_err).__name__}", file=sys.stderr)
        except Exception as v4_err:  # noqa: BLE001
            print(f"v4_scan: {type(v4_err).__name__}", file=sys.stderr)
    try:
        from lpbot.rotation.discovery_history import record_scan
        record_scan(out, res)
    except Exception as error:
        # Optional list history must not replace or invalidate the already published legacy result.
        print(type(error).__name__, file=sys.stderr)
    return res


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="lpbot.rotation.onchain_scan")
    ap.add_argument("--out", default="../m4/onchain_universe")
    ap.add_argument("--chains", nargs="+", default=["bsc", "robinhood"])
    ap.add_argument("--no-gt", action="store_true", help="skip the GeckoTerminal comparison")
    ap.add_argument("--no-v4", action="store_true", help="skip the isolated v4/Infinity shadow scan")
    a = ap.parse_args(argv)
    res = run(Path(a.out), a.chains, gt=not a.no_gt, v4_scan=not a.no_v4)
    for ch, d in res["chains"].items():
        print(json.dumps({k: v for k, v in d.items() if k not in ("top_measured", "audit_records")}, default=str)[:3000])
    return 1 if any("error" in d for d in res["chains"].values()) else 0


if __name__ == "__main__":
    sys.exit(main())
