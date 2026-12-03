"""Append opt-in discovery lists and summarize successful-scan streaks offline."""
from collections import defaultdict
import json
import math
from pathlib import Path
import re

from lpbot.observe import config as observation
from lpbot.observe.state import append, read_lines

KEY = re.compile(r"[a-z0-9_-]+:0x[0-9a-f]{40}")
KEY_V4 = re.compile(r"[a-z0-9_-]+:0x[0-9a-f]{64}")


def number(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


def project(row, method):
    if not isinstance(row, dict) or not isinstance(row.get("key"), str) or not KEY.fullmatch(row["key"]):
        raise ValueError("discovery history: invalid pool key")
    metrics = row.get("metrics") or {}
    chain, pool = row["key"].split(":")
    return {"key": row["key"], "chain": chain, "pool": pool, "name": row.get("name"), "dex": row.get("dex"),
            "category": list(row.get("category") or []), "eff_apr_method": row.get("eff_apr_method", method),
            **{key: number(metrics.get(key)) for key in ("eff_apr", "vol_tvl", "sigma", "price_width_24h", "valid_sample_count")},
            "wash_score": number(row.get("wash_score")), "identity_verified": row.get("identity_verified"),
            "identity_suspect": row.get("identity_suspect"), "invalidated": row.get("invalidated") is True}


def project_v4(row, method):
    if not isinstance(row, dict) or not isinstance(row.get("key"), str) or not KEY_V4.fullmatch(row["key"]):
        raise ValueError("discovery history: invalid v4 pool key")
    metrics = row.get("metrics") or {}
    chain, pool = row["key"].split(":")
    out = {"key": row["key"], "chain": chain, "pool": pool, "name": row.get("name"), "dex": row.get("dex"),
           "category": list(row.get("category") or ["v4"]), "eff_apr_method": row.get("eff_apr_method", method),
           **{key: number(metrics.get(key)) for key in ("eff_apr", "vol_tvl", "sigma", "price_width_24h", "valid_sample_count")},
           "wash_score": number(row.get("wash_score")), "identity_verified": row.get("identity_verified"),
           "identity_suspect": row.get("identity_suspect"), "invalidated": row.get("invalidated") is True}
    if isinstance(row.get("v4_init"), dict):
        out["v4_init"] = dict(row["v4_init"])
    return out


def record_scan(out, result, cfg_dir=None):
    cfg = observation.load(cfg_dir)
    ts = result["ts"]
    if not observation.active(cfg, ts):
        return []
    path = Path(out) / "discovery_history.jsonl"
    old = {(r["chain"], r["scan_ts"]): r for r in read_lines(path)}
    written = []
    for chain, summary in sorted(result["chains"].items()):
        key = chain, ts
        if key in old:
            # Published identities may already be journaled by the observer.
            # Never reinterpret them using a rerun's history or newer rules.
            continue
        record = {"schema": 1, "chain": chain, "scan_ts": ts, "success": False,
                  "reason": None, "steady": [], "wash": []}
        try:
            data = json.loads((Path(out) / f"discovery_{chain}.json").read_text())
            if summary.get("error") or data.get("scan_ts") != ts or data.get("error_class") or data.get("enrichment_error"):
                raise ValueError("scan_unavailable")
            if data.get("history_complete") is False:
                record["reason"] = "history_incomplete"
            else:
                method = data.get("eff_apr_method")
                for source, target in (("top_steady", "steady"), ("top_wash", "wash")):
                    record[target] = [project(row, method) for row in data.get(source, [])[:cfg["top_n"]]]
                    if any(row["chain"] != chain for row in record[target]):
                        raise ValueError("chain_mismatch")
                if observation.meme_active(cfg, ts):
                    from lpbot.rotation.discovery import select_top_meme
                    meme_rows = data.get("top_meme")
                    if meme_rows is None:
                        meme_rows = select_top_meme(data.get("rows", []), top_n=cfg["top_n"])
                    record["meme"] = [project(row, method) for row in meme_rows[:cfg["top_n"]]]
                    if any(row["chain"] != chain for row in record["meme"]):
                        raise ValueError("chain_mismatch")
                if observation.v4_active(cfg, ts):
                    v4_rows = []
                    try:
                        v4_path = Path(out) / f"discovery_v4_{chain}.json"
                        if v4_path.exists():
                            v4_data = json.loads(v4_path.read_text())
                            if v4_data.get("scan_ts") == ts and not v4_data.get("error"):
                                v4_method = v4_data.get("eff_apr_method")
                                v4_rows = [project_v4(row, v4_method) for row in (v4_data.get("top_v4") or [])[:cfg["top_n"]]]
                                if any(row["chain"] != chain for row in v4_rows):
                                    v4_rows = []
                    except (OSError, TypeError, ValueError, KeyError):
                        v4_rows = []
                    record["v4"] = v4_rows
                record.update(success=True, eff_apr_method=method)
        except (OSError, TypeError, ValueError, KeyError):
            record.update(success=False, reason="scan_unavailable", steady=[], wash=[])
        append(path, record)
        written.append(record)
    return written


def summarize(records):
    stats, last_scan, seen = {}, {}, {}
    for record in records:
        chain, ts = record["chain"], record["scan_ts"]
        identity = chain, ts
        if identity in seen:
            if seen[identity] != record:
                raise ValueError("conflicting scan identity")
            continue
        if chain in last_scan and ts <= last_scan[chain]:
            raise ValueError("nonmonotone discovery history")
        seen[identity] = record
        last_scan[chain] = ts
        if not record["success"]:
            continue
        kinds = ["steady", "wash", "either"]
        if "meme" in record:
            kinds.append("meme")
        if "v4" in record:
            kinds.append("v4")
        for kind in kinds:
            rows = record["steady"] + record["wash"] if kind == "either" else record.get(kind, [])
            present = {r["key"]: r for r in rows}
            for (key, label), value in stats.items():
                if key.startswith(chain + ":") and label == kind and key not in present:
                    value["streak"] = 0
            for key, row in present.items():
                value = stats.setdefault((key, kind), {"key": key, "list": kind, "name": row.get("name"),
                    "appearances": 0, "streak": 0, "longest_streak": 0, "first_ts": ts, "last_ts": ts})
                value["appearances"] += 1
                value["streak"] += 1
                value["longest_streak"] = max(value["longest_streak"], value["streak"])
                value["last_ts"] = ts
    return [stats[key] for key in sorted(stats)]


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history")
    args = parser.parse_args(argv)
    print(json.dumps(summarize(read_lines(args.history)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
