"""Fire-day rehearsal of the live follower on a LOCAL anvil fork (M4a C22; runbook §2 step 4 for the main $90).

Replays the real current target (`<paper_state>/live_target.json`, copied with a fresh `wall`) as the funded wallet
(anvil impersonation, no key) through the exact armed path, then a re-range and an exit:
  1 the real target          -> expected open (or whatever `decide` says for the real state)
  2 same target              -> none
  3 ticks shifted by +1 spacing, on a NEW guard dir (= the next UTC day for the $200/day cap) -> rebalance
  4 same                     -> none
  5 flat (paper kill exit)   -> exit
  6 same                     -> none
Pass = every executed step has tx hashes and no error, sending never paused, both pool tokens' allowances to NPM and
router read back 0, and the live book's equity after the open is within 2% of the budget. Writes only to a temp dir.
  uv run python -m lpbot.live.forkcheck --rpc-url http://127.0.0.1:8560
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from lpbot.exec.roundtrip import allowance, balance
from lpbot.live import follower as F


def run(rpc_url: str, paper_state: str = "./state/paper", address: str | None = None) -> dict:
    if not rpc_url.startswith(("http://127.0.0.1", "http://localhost")):
        raise SystemExit("forkcheck only runs against a local anvil fork")
    address = address or os.environ.get("LPBOT_FORK_WALLET") or os.environ.get("LPBOT_WALLET_ADDRESS")
    if not address:
        raise SystemExit("forkcheck requires --address 0x... (or LPBOT_FORK_WALLET / LPBOT_WALLET_ADDRESS)")
    tmp = Path(tempfile.mkdtemp(prefix="lpbot-forkcheck-"))
    paper, d1, d2 = tmp / "paper", tmp / "day1", tmp / "day2"
    paper.mkdir()
    real = json.loads((Path(paper_state) / "live_target.json").read_text())
    steps: list[dict] = []

    def put(**kw) -> dict:
        t = {**real, **kw, "wall": int(time.time())}
        (paper / "live_target.json").write_text(json.dumps(t))
        return t

    def go(state: Path, label: str, guard_clock=time.time) -> dict:
        f = F.build(str(paper), str(state), rpc_url, True, "impersonate", address, guard_clock=guard_clock)
        out = f.step(armed=True)
        st = f.report()
        rec = {"step": label, "action": out["action"], "why": out.get("why"), "executed": out.get("executed"),
               "tx_hashes": out.get("tx_hashes"), "error": out.get("error"),
               "paused": f.sender.guard.paused(), "eval": (st or {}).get("eval")}
        steps.append(rec)
        print(json.dumps(rec, default=str), flush=True)
        return rec

    put()
    go(d1, "1 real target")
    go(d1, "2 same")
    d2.mkdir()
    for n in ("live_position.json", "live_book.json"):
        if (d1 / n).exists():
            shutil.copy(d1 / n, d2 / n)
    f0 = F.build(str(paper), str(d2), rpc_url, False, address=address)
    meta = f0.metas[real["active"]]
    sp = meta.tick_spacing
    if real.get("tick_lower") is not None:
        put(kind="remint", tick_lower=real["tick_lower"] + sp, tick_upper=real["tick_upper"] + sp, ts=int(time.time()),
            id=f"forkcheck:remint:{real['tick_lower'] + sp}")
        nxt = lambda: time.time() + 86400  # noqa: E731 - the cap ledger's "next UTC day"
        go(d2, "3 re-range (next day)", nxt)
        go(d2, "4 same", nxt)
    put(kind="exit", tick_lower=None, tick_upper=None, flat=True, ts=int(time.time()), id="forkcheck:exit")
    go(d2, "5 flat -> exit", lambda: time.time() + 86400)
    go(d2, "6 same", lambda: time.time() + 86400)
    cfg = f0.cfg[meta.chain]
    allow = {f"{t.symbol}->{name}": allowance(f0.rpc, t.address, address, cfg[name])
             for t in (meta.token0, meta.token1) for name in ("npm", "router")}
    bal = {t.symbol: balance(f0.rpc, t.address, address) / 10 ** t.decimals for t in (meta.token0, meta.token1)}
    first = next((s for s in steps if s["executed"]), None)
    eq_ok = first is not None and first["eval"] is not None and first["eval"]["equity"] >= 0.98 * f0.budget
    ok = (all(not s["error"] and not s["paused"] for s in steps) and all(v == 0 for v in allow.values())
          and all(s["tx_hashes"] for s in steps if s["executed"]) and eq_ok
          and [s["action"] for s in steps if s["step"].endswith("same")] == ["none"] * sum(
              s["step"].endswith("same") for s in steps))
    out = {"pass": ok, "steps": [{k: s[k] for k in ("step", "action", "executed", "error")} for s in steps],
           "allowances": allow, "balances_after": bal, "equity_after_open": None if first is None or not first["eval"]
           else first["eval"]["equity"], "final_eval": steps[-1]["eval"], "tmp": str(tmp)}
    return out


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="lpbot.live.forkcheck")
    ap.add_argument("--rpc-url", required=True)
    ap.add_argument("--paper-state", default="./state/paper")
    ap.add_argument("--address", default=os.environ.get("LPBOT_FORK_WALLET") or os.environ.get("LPBOT_WALLET_ADDRESS"),
                    help="funded wallet to impersonate on the local fork")
    a = ap.parse_args(argv)
    out = run(a.rpc_url, a.paper_state, a.address)
    print(json.dumps(out, indent=1, default=str))
    return 0 if out["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
