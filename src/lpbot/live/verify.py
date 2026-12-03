"""Read-only post-trade verification of the live follower's armed open (M4a C24; runbook §5 "verify on chain").

Nothing here signs or sends: it reads the follower's own records (`live_follow.jsonl`, `live_position.json`,
`exec_audit.jsonl`, `live_book.json`, `live_status.json`) and the chain (receipts, NPM `positions` / `ownerOf`,
ERC-20 allowances and balances), then `check` (pure) says per item whether the open is what the target asked for:
  executed open with tx hashes after `since`; every hash mined status 1 from the wallet; the minted tokenId owned by
  the wallet with the target ticks and liquidity > 0 (IncreaseLiquidity amounts reported); both pool tokens'
  allowances to NPM and router read 0; per-tx and per-UTC-day spend within the caps; no inflight / pause; the live
  book exists and its equity is >= 98 % of the budget.
  uv run python -m lpbot.live.verify --since 2026-10-18T01:00:00Z
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from lpbot.chain import abi

INCREASE_LIQ = abi.topic("IncreaseLiquidity(uint256,uint128,uint256,uint256)")
OWNER_OF = abi.selector("ownerOf(uint256)")


def _rows(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def increase_liquidity(receipt: dict, npm: str, token_id: int) -> dict | None:
    for lg in receipt.get("logs") or []:
        t = lg.get("topics") or []
        if lg.get("address", "").lower() == npm.lower() and len(t) == 2 and t[0] == INCREASE_LIQ \
                and int(t[1], 16) == token_id:
            d = bytes.fromhex(lg["data"][2:])
            return {"liquidity": int.from_bytes(d[0:32], "big"), "amount0": int.from_bytes(d[32:64], "big"),
                    "amount1": int.from_bytes(d[64:96], "big")}
    return None


def check(*, since: int, follow: list[dict], audit: list[dict], position: dict, target: dict, wallet: str,
          receipts: dict, onchain_pos: dict | None, owner: str | None, allowances: dict, files: dict,
          book: dict | None, status: dict | None, budget: float, per_tx: float = 100.0, per_day: float = 200.0
          ) -> list[tuple[str, bool, str]]:
    out: list[tuple[str, bool, str]] = []

    def put(name, ok, detail=""):
        out.append((name, bool(ok), str(detail)))

    opens = [r for r in follow if r.get("ts", 0) >= since and r.get("action") == "open" and r.get("executed")]
    errs = [r for r in follow if r.get("ts", 0) >= since and r.get("error")]
    put("executed open after since", len(opens) == 1, f"{len(opens)} open(s), {len(errs)} error step(s)")
    put("no failed action steps", not errs, "; ".join(str(r.get("error"))[:80] for r in errs))
    hashes = (opens[-1].get("tx_hashes") if opens else None) or []
    put("open has tx hashes", bool(hashes), f"{len(hashes)} tx")
    bad = []
    for h in hashes:
        rc = receipts.get(h)
        if rc is None or int(rc.get("status", "0x0"), 16) != 1 or rc.get("from", "").lower() != wallet.lower():
            bad.append(h)
    put("every tx mined status 1 from the wallet", hashes and not bad, ",".join(b[:12] for b in bad))
    mined = {r.get("tx_hash") for r in audit if r.get("event") == "mined" and r.get("status") == 1}
    put("every tx in the exec audit as mined", hashes and all(h in mined for h in hashes),
        f"{sum(h in mined for h in hashes)}/{len(hashes)}")
    tid = position.get("token_id")
    want = (target.get("pool"), target.get("tick_lower"), target.get("tick_upper"))
    got = (position.get("pool"), position.get("tick_lower"), position.get("tick_upper"))
    put("live_position = target pool and ticks", tid and got == want, f"#{tid} {got} vs {want}")
    put("tokenId owned by the wallet", owner is not None and owner.lower() == wallet.lower(), owner)
    op = onchain_pos or {}
    put("NPM position ticks match, liquidity > 0",
        op.get("tick_lower") == want[1] and op.get("tick_upper") == want[2] and int(op.get("liquidity") or 0) > 0,
        f"[{op.get('tick_lower')},{op.get('tick_upper')}) L={op.get('liquidity')}")
    put("all residual allowances 0", allowances and all(v == 0 for v in allowances.values()),
        ", ".join(f"{k}={v}" for k, v in allowances.items()))
    bc = [r for r in audit if r.get("event") == "broadcast" and r.get("ts", 0) >= since]
    worst = max((float(r.get("spend_usd") or 0) for r in bc), default=0.0)
    days: dict[str, float] = {}
    for r in audit:
        if r.get("event") == "broadcast":
            days[r.get("iso", "")[:10]] = days.get(r.get("iso", "")[:10], 0.0) + float(r.get("spend_usd") or 0)
    day = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d")
    put("per-tx spend within cap", worst <= per_tx + 1e-9, f"max ${worst:.2f} over {len(bc)} broadcast(s)")
    put("UTC-day spend within cap", days.get(day, 0.0) <= per_day + 1e-9, f"{day} ${days.get(day, 0.0):.2f}")
    put("no inflight.json, sending not paused", not files.get("inflight") and not files.get("paused"),
        f"inflight={files.get('inflight')} paused={files.get('paused')}")
    put("live_book.json exists, not broken", book is not None and not book.get("broken"), (book or {}).get("broken"))
    eq = ((status or {}).get("eval") or {}).get("equity")
    put("live equity >= 98% of budget", eq is not None and eq >= 0.98 * budget, f"equity {eq} / budget {budget}")
    return out


def gather(state: str = "./state/live", paper_state: str = "./state/paper", since: int = 0,
           rpc_url: str | None = None, wallet: str | None = None) -> dict:
    from lpbot.exec.roundtrip import allowance, balance
    from lpbot.exec.sender import AUDIT_FILE, PAUSE_FILE
    from lpbot.live import follower as F
    wallet = wallet or os.environ.get("LPBOT_WALLET_ADDRESS")
    if not wallet:
        raise SystemExit("verify requires --wallet 0x... (or LPBOT_WALLET_ADDRESS)")
    f = F.build(paper_state, state, rpc_url, False, address=wallet)
    d = Path(state)
    follow, audit = _rows(d / "live_follow.jsonl"), _rows(d / AUDIT_FILE)
    pos, tgt = f.current(), f.target() or {}
    meta = f.metas.get(pos.get("pool") or tgt.get("pool") or "")
    cfg = f.cfg[meta.chain]
    opens = [r for r in follow if r.get("ts", 0) >= since and r.get("action") == "open" and r.get("executed")]
    hashes = (opens[-1].get("tx_hashes") if opens else None) or []
    receipts = {h: f.rpc.call("eth_getTransactionReceipt", [h]) for h in hashes}
    tid = pos.get("token_id")
    onchain, owner, il, gas_bnb = None, None, None, 0
    if tid:
        p = F.position(f.rpc, f.cfg, meta, int(tid))
        onchain = {"tick_lower": p.tick_lower, "tick_upper": p.tick_upper, "liquidity": p.liquidity}
        try:
            owner = "0x" + f.rpc.eth_call(cfg["npm"], OWNER_OF + int(tid).to_bytes(32, "big").hex())[-40:]
        except Exception as e:  # noqa: BLE001 - a burned / unknown token reverts: reported as a failed check
            owner = f"ownerOf reverted: {e}"[:120]
        for rc in receipts.values():
            il = il or increase_liquidity(rc or {}, cfg["npm"], int(tid))
    for rc in receipts.values():
        if rc:
            gas_bnb += int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice") or "0x0", 16)
    toks = (meta.token0, meta.token1)
    allow = {f"{t.symbol}->{n}": allowance(f.rpc, t.address, wallet, cfg[n]) for t in toks for n in ("npm", "router")}
    bal = {t.symbol: balance(f.rpc, t.address, wallet) / 10 ** t.decimals for t in toks}
    bal["native"] = int(f.rpc.call("eth_getBalance", [wallet, "latest"]), 16) / 1e18
    rd = lambda n: json.loads((d / n).read_text()) if (d / n).exists() else None  # noqa: E731
    book, status = rd("live_book.json"), rd("live_status.json")
    files = {"inflight": (d / "inflight.json").exists(), "paused": (d / PAUSE_FILE).exists()}
    res = check(since=since, follow=follow, audit=audit, position=pos, target=tgt, wallet=wallet, receipts=receipts,
                onchain_pos=onchain, owner=owner, allowances=allow, files=files, book=book, status=status,
                budget=f.budget)
    amounts = None if il is None else {"liquidity": il["liquidity"],
                                       meta.token0.symbol: il["amount0"] / 10 ** meta.token0.decimals,
                                       meta.token1.symbol: il["amount1"] / 10 ** meta.token1.decimals}
    return {"pass": all(ok for _, ok, _ in res), "checks": res, "token_id": tid, "tx_hashes": hashes,
            "minted": amounts, "gas_native": gas_bnb / 1e18, "balances": bal, "tick_now": F.price(f.rpc, meta)[1],
            "eval": (status or {}).get("eval")}


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="lpbot.live.verify")
    ap.add_argument("--since", required=True, help="ISO UTC, e.g. 2026-10-18T01:00:00Z")
    ap.add_argument("--state", default="./state/live")
    ap.add_argument("--paper-state", default="./state/paper")
    ap.add_argument("--rpc-url")
    ap.add_argument("--wallet", default=os.environ.get("LPBOT_WALLET_ADDRESS"),
                    help="live EVM wallet address (env: LPBOT_WALLET_ADDRESS)")
    a = ap.parse_args(argv)
    since = int(datetime.fromisoformat(a.since.replace("Z", "+00:00")).timestamp())
    out = gather(a.state, a.paper_state, since, a.rpc_url, a.wallet)
    for name, ok, detail in out.pop("checks"):
        print(f"{'OK  ' if ok else 'FAIL'} {name}  {detail}")
    print(json.dumps(out, default=str, indent=1))
    return 0 if out["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
