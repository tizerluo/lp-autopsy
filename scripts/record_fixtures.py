"""Record live fixtures for offline tests (WP0). Read-only: eth_call + eth_getLogs only.

Why forward recording: BSC public RPC keeps no historical state and Robinhood keeps ~2k blocks, so the tick map,
feeGrowthGlobal checkpoints and QuoterV2 cases must be captured as they happen.

Output (fixtures/live/<run>/):
  meta.json                       PoolMeta per pool
  full.jsonl                      FullSnapshot (bitmap + all initialized ticks + state [+ quotes]) per pool, hourly
  checkpoints.jsonl               PoolState for every pool every --interval seconds (one Multicall3 per chain)
  logs/<chain>_<pool>.jsonl       raw eth_getLogs for the pool, (first full-snapshot block, last checkpoint block]
  manifest.json                   ranges, counts, notes
Secrets: HyperRPC token is read from Keychain at runtime by lpbot.chain.secrets and never written.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import threading
import time
import traceback
from pathlib import Path

from lpbot import config
from lpbot.chain import snapshot
from lpbot.chain.rpc import Rpc

EXTRA = {  # reference + anchor pools (state only, no quotes)
    "bsc": ["0x36696169c63e42cd08ce11f5deebbcebae652050"],
    "robinhood": ["0x69bfaf19c9f377bb306a89aed9f6b07e2c1a8d9a", "0xc61284332117c3fb23a2a56cceffd07f7af60029"],
}


def jdump(obj) -> str:
    return json.dumps(dataclasses.asdict(obj) if dataclasses.is_dataclass(obj) else obj)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=4.0)
    ap.add_argument("--interval", type=float, default=60.0)
    ap.add_argument("--full-every", type=float, default=3600.0)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    out = Path(a.out or config.FIXTURES_DIR / "live" / time.strftime("%Y%m%d_%H%M", time.gmtime()))
    (out / "logs").mkdir(parents=True, exist_ok=True)
    chains_cfg = config.load("chains")
    slot_pools = config.all_pools()
    pools = {ch: [p.address for p in slot_pools if p.chain == ch] for ch in ("bsc", "robinhood")}
    lock = threading.Lock()
    first_block: dict[str, int] = {}
    last_block: dict[str, int] = {}
    metas = {}

    def log(msg):
        print(time.strftime("%H:%M:%S"), msg, flush=True)

    def write(name, line):
        with lock, open(out / name, "a") as f:
            f.write(line + "\n")

    def run_chain(ch: str):
        rpc = Rpc(ch)
        cc = chains_cfg[ch]
        plist = pools[ch] + EXTRA[ch]
        for p in plist:
            m = snapshot.pool_meta(rpc, cc["dex"], p)
            metas[f"{ch}:{p}"] = dataclasses.asdict(m)
        t_end = time.time() + a.hours * 3600
        t_full = 0.0
        while True:
            now = time.time()
            try:
                if now - t_full >= a.full_every or now >= t_end:
                    for p in plist:
                        m = metas[f"{ch}:{p}"]
                        from lpbot.types import PoolMeta, TokenMeta
                        pm = PoolMeta(**{**m, "token0": TokenMeta(**m["token0"]), "token1": TokenMeta(**m["token1"])})
                        fs = snapshot.full_snapshot(rpc, pm, quoter=cc["quoter_v2"] if p in pools[ch] else None)
                        d = dataclasses.asdict(fs)
                        d["bitmap"] = {str(k): v for k, v in fs.bitmap.items()}
                        d["ticks"] = {str(k): dataclasses.asdict(v) for k, v in fs.ticks.items()}
                        write("full.jsonl", json.dumps({"chain": ch, "pool": p, **d}))
                        first_block.setdefault(f"{ch}:{p}", fs.state.block)
                        log(f"{ch} full {p[:10]} block {fs.state.block} ticks {len(fs.ticks)} quotes "
                            f"{sum(q.amount_out is not None for q in fs.quotes)}/{len(fs.quotes)}")
                    t_full = now
                states = snapshot.checkpoint(rpc, plist)
                for p, s in zip(plist, states):
                    write("checkpoints.jsonl", json.dumps({"chain": ch, "pool": p, **dataclasses.asdict(s)}))
                last_block[ch] = states[0].block
            except Exception:  # noqa: BLE001 - keep recording
                log(f"{ch} ERROR {traceback.format_exc(limit=2)}")
            if now >= t_end:
                break
            time.sleep(max(0.0, a.interval - (time.time() - now)))
        # logs for the whole recorded range
        for p in plist:
            frm = first_block.get(f"{ch}:{p}")
            if frm is None or ch not in last_block:
                continue
            try:
                logs = rpc.get_logs(frm + 1, last_block[ch], p)
            except Exception:  # noqa: BLE001
                logs = rpc.get_logs(frm + 1, last_block[ch], p, hyper=False)
            with open(out / "logs" / f"{ch}_{p}.jsonl", "w") as f:
                for lg in logs:
                    f.write(json.dumps(lg) + "\n")
            log(f"{ch} logs {p[:10]} {len(logs)} in ({frm}, {last_block[ch]}]")

    threads = [threading.Thread(target=run_chain, args=(ch,)) for ch in ("bsc", "robinhood")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    json.dump(metas, open(out / "meta.json", "w"), indent=1)
    json.dump({"first_full_block": first_block, "last_checkpoint_block": last_block, "hours": a.hours,
               "interval_s": a.interval, "note": "logs cover (first_full_block, last_checkpoint_block]; "
               "timestamps of events must be interpolated from checkpoints (block, ts) pairs"},
              open(out / "manifest.json", "w"), indent=1)
    log("done " + str(out))


if __name__ == "__main__":
    sys.exit(main())
