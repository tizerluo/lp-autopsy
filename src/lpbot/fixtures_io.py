"""Typed loaders for recorded fixtures (fixtures/live/<run>/) and M1 cached data (fixtures/m1/)."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

from lpbot.chain import abi
from lpbot.config import FIXTURES_DIR
from lpbot.types import FullSnapshot, PoolMeta, PoolState, QuoteCase, TickInfo, TokenMeta


def live_runs() -> list[Path]:
    """Recorded runs, oldest first. Only runs with a manifest (i.e. finished) are returned."""
    return sorted(p for p in (FIXTURES_DIR / "live").iterdir() if (p / "manifest.json").exists())


def metas(run: Path) -> dict[str, PoolMeta]:
    out = {}
    for key, m in json.load(open(run / "meta.json")).items():
        out[key] = PoolMeta(**{**m, "token0": TokenMeta(**m["token0"]), "token1": TokenMeta(**m["token1"])})
    return out


def _open_jsonl(path: Path):
    """Open a `.jsonl` fixture, transparently falling back to `.jsonl.gz`."""
    if path.exists():
        return path.open("r", encoding="utf-8")
    gz = path.with_name(path.name + ".gz")
    if gz.exists():
        return gzip.open(gz, "rt", encoding="utf-8")
    raise FileNotFoundError(path)


def full_snapshots(run: Path, chain: str, pool: str) -> list[FullSnapshot]:
    out = []
    with _open_jsonl(run / "full.jsonl") as fh:
        for line in fh:
            d = json.loads(line)
            if d["chain"] != chain or d["pool"] != pool:
                continue
            out.append(FullSnapshot(PoolState(**d["state"]), {int(k): v for k, v in d["bitmap"].items()},
                                    {int(k): TickInfo(**v) for k, v in d["ticks"].items()},
                                    tuple(QuoteCase(**q) for q in d["quotes"])))
    return sorted(out, key=lambda s: s.state.block)


def checkpoints(run: Path, chain: str, pool: str) -> list[PoolState]:
    out = []
    with _open_jsonl(run / "checkpoints.jsonl") as fh:
        for line in fh:
            d = json.loads(line)
            if d["chain"] == chain and d["pool"] == pool:
                out.append(PoolState(**{k: v for k, v in d.items() if k not in ("chain", "pool")}))
    return sorted(out, key=lambda s: s.block)


def raw_logs(run: Path, chain: str, pool: str) -> list[dict]:
    p = run / "logs" / f"{chain}_{pool}.jsonl"
    if not p.exists() and not p.with_name(p.name + ".gz").exists():
        return []
    with _open_jsonl(p) as fh:
        logs = [json.loads(line) for line in fh]
    return sorted(logs, key=lambda lg: (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)))


def events(run: Path, chain: str, pool: str):
    """Decoded Swap/Mint/Burn events in order (other pool events dropped)."""
    return [e for e in (abi.decode_pool_log(lg) for lg in raw_logs(run, chain, pool)) if e is not None]


def m1_pool(stem: str):
    """M1 cached arrays: dict of numpy arrays (block, ts, a0, a1, sp, liq, fee) + meta dict + analysis json."""
    import numpy as np
    d = np.load(FIXTURES_DIR / "m1" / "pools" / f"{stem}.npz", allow_pickle=True)
    arrays = {k: d[k] for k in d.files if k != "meta"}
    meta = json.loads(str(d["meta"]))
    side = FIXTURES_DIR / "m1" / "pools" / "tick_spacing.json"     # on-chain tickSpacing() / fee() (M4a C28)
    return arrays, apply_onchain_sidecar(meta, json.load(open(side)).get(stem) if side.exists() else None), \
        json.load(open(FIXTURES_DIR / "m1" / "pools" / f"{stem}.json"))


def apply_onchain_sidecar(meta: dict, side: dict | None) -> dict:
    """Merge the on-chain sidecar into an M1 cache meta (C28 review): the entry must be for the SAME pool (identity check
    on the full address, not just the file stem), its `fee` maps to `fee_pips`, and fee / tick_spacing read on-chain are
    authoritative over whatever the cache recorded. No entry -> the meta is returned without them, so
    m1_replay.pool_meta_from_m1 refuses it rather than guessing."""
    if side is None:
        return {k: v for k, v in meta.items() if k != "tick_spacing"}
    if str(side.get("pool", "")).lower() != str(meta.get("pool", "")).lower():
        raise ValueError(f"on-chain sidecar is for {side.get('pool')}, cache is {meta.get('pool')}")
    return {**meta, "fee_pips": int(side["fee"]), "tick_spacing": int(side["tick_spacing"])}

