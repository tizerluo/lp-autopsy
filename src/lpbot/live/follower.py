"""Mirror the paper runner's main/dust target on the real position (M4a C21).

Target (written by the paper runner every step, `<paper_state>/live_target.json`):
  {"id", "ts", "kind": open|remint|reenter|exit, "pool", "tick_lower", "tick_upper", "flat", "halted", "engine_now", "wall"}
Real state (`<live_state>/live_position.json`, rewritten after every executed action, checked against chain each step):
  {"pool", "token_id", "tick_lower", "tick_upper", "target_id", "ts"} or {} when flat.

`decide` is pure: none | open | rebalance | exit | wait. Rules:
  - runner silent for > max_runner_lag_s (wall) -> wait (never act on a dead brain; the position stays as it is);
  - target flat (risk exit) or halted -> exit if a position exists (exit swaps the risky leg to the quote token);
  - same pool, same ticks -> none; same pool, new ticks -> rebalance (decrease + collect + burn + swap the delta + mint in
    ONE plan, so a re-range spends ~ budget + delta, which fits the $200/day cap next to a $90 position);
  - other pool -> exit first (the open follows on the next step);
  - flat and target ticks -> open, but only when the target is fresh (<= max_target_age_s) or the price is still
    inside its ticks (a stale out-of-range target would mint a zero-fee position).
Fail closed (C22): an action is bracketed by `inflight.json`; a step that finds one (the process died mid-action) pauses
sending and records structured residual recovery work without submitting another transaction. Any error in an action
after something was broadcast pauses sending (resume is a human `send-resume` after residual recovery); a
paused guard makes every later step a no-op. Alerts (`live_alerts.log`) on every executed action, error, refusal and
change of waiting reason. The live book (`live_book.json`, lpbot.live.recon) attributes wallet deltas to the slot for
the live-vs-paper reconciliation (`live_status.json` every report, one `recon_daily` row per UTC day).
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

from datetime import datetime, timezone

from lpbot.chain import abi
from lpbot.chain.rpc import RpcError
from lpbot.exec import encode
from lpbot.exec.roundtrip import TRANSFER_T0, RoundTrip, balance, minted_token_id, position, price, quoter_out
from lpbot.exec.txbuild import build_exit, build_open, build_rebalance, exit_target_leg, swap_size_to_target
from lpbot.live import recon
from lpbot.types import Action, PoolMeta, RangeDecision
from lpbot.v3math import get_amounts_for_liquidity, get_liquidity_for_amounts, get_sqrt_ratio_at_tick


def decide(target: dict | None, current: dict, now: float, tick: int | None, *, max_target_age_s: float = 1800,
           max_runner_lag_s: float = 600) -> tuple[str, str]:
    if not target:
        return "wait", "no live target from the paper runner"
    if now - float(target.get("wall") or 0) > max_runner_lag_s:
        return "wait", f"paper runner silent for {now - float(target.get('wall') or 0):.0f}s"
    has = bool(current.get("token_id"))
    if target.get("halted") or target.get("flat") or target.get("tick_lower") is None:
        why = "halted" if target.get("halted") else f"paper {target.get('kind')}"
        return ("exit", why) if has else ("none", f"flat ({why})")
    want = (target["pool"], int(target["tick_lower"]), int(target["tick_upper"]))
    if has:
        cur = (current["pool"], int(current["tick_lower"]), int(current["tick_upper"]))
        if cur == want:
            return "none", "in sync"
        if cur[0] != want[0]:
            return "exit", f"pool switch {cur[0]} -> {want[0]}"
        return "rebalance", f"ticks {cur[1:]} -> {want[1:]} ({target.get('kind')})"
    fresh = now - float(target["ts"]) <= max_target_age_s
    inside = tick is not None and want[1] <= tick < want[2]
    if fresh or inside:
        return "open", f"{target.get('kind')} at {want[1:]}" + ("" if fresh else " (stale target, price inside)")
    return "wait", f"stale target ({now - float(target['ts']):.0f}s) and price {tick} outside {want[1:]}"


def quoter_after(rpc, chains_cfg: dict, meta: PoolMeta, zfo: bool, amount_in: int) -> tuple[int, int]:
    """QuoterV2 -> (amount out, the pool's sqrt price after the swap) (C58)."""
    t_in, t_out = (meta.token0, meta.token1) if zfo else (meta.token1, meta.token0)
    ret = rpc.eth_call(chains_cfg[meta.chain]["quoter_v2"], abi.call_quote(t_in.address, t_out.address, amount_in, meta.fee))
    q = abi.dec_quote(True, ret, zfo, amount_in)
    if not q.amount_out or not q.sqrt_price_after:
        raise RuntimeError("QuoterV2 returned no output")
    return q.amount_out, q.sqrt_price_after


class LiveFollower:
    def __init__(self, paper_dir, state_dir, rpc, chains_cfg: dict, usd, metas: dict[str, PoolMeta], budget_usd: float,
                 sender=None, *, wallet: str | None = None, slippage_bps: int = 50, deadline_s: int = 120,
                 clock=time.time, funding_pools: tuple[PoolMeta, ...] = (), min_open_frac: float = 0.5, **decide_kw):
        self.paper_dir, self.dir = Path(paper_dir), Path(state_dir)
        self.rpc, self.cfg, self.usd, self.metas = rpc, chains_cfg, usd, metas
        self.funding_pools, self.min_open_frac = tuple(funding_pools), min_open_frac
        self.budget, self.sender, self.slip, self.deadline_s, self.clock = budget_usd, sender, slippage_bps, deadline_s, clock
        self.wallet = (wallet or (sender.wallet if sender is not None else "")).lower()
        self.decide_kw = decide_kw
        self._last_said: dict[str, tuple] = {}       # per slot: "step" decisions, "loop" errors (C61)
        self._last_refusal: dict | None = None       # a pre-broadcast error repeating every loop alerts once/hour

    # ------------------------------------------------------------------ state
    def target(self) -> dict | None:
        p = self.paper_dir / "live_target.json"
        return json.loads(p.read_text()) if p.exists() else None

    def current(self) -> dict:
        p = self.dir / "live_position.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _save(self, d: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / "live_position.json.tmp"
        tmp.write_text(json.dumps(d, indent=1))
        tmp.replace(self.dir / "live_position.json")

    def _log(self, rec: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "live_follow.jsonl", "a") as f:
            f.write(json.dumps({"ts": int(self.clock()), **rec}, default=str) + "\n")

    def _alert(self, kind: str, **data) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        t = self.clock()
        with open(self.dir / "live_alerts.log", "a") as f:
            f.write(json.dumps({"ts": int(t), "iso": datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "kind": kind, **data}, default=str) + "\n")

    REPEAT_ALERT_S = 3600
    MIN_SWAP_USD = 1.0         # C54: a funding-token conversion worth less than this is not sent (approve + swap gas,
                               # ~$0.02 on BSC): it only tops up a slot that already holds >= budget - $1 of the pool's
                               # legs, so it is residual dust. The ratio swap is NEVER skipped (C54 review): the mint's
                               # binding leg can depend on a swap of any size
    RATIO_TOL_USD = 0.05       # C58: the ratio swap is sized so the legs match the range at the price AFTER the swap
    RATIO_ITER = 24            # (QuoterV2's sqrtPriceAfter); bisection stops once the mint would leave <= this loose,
                               # or after this many quotes

    @staticmethod
    def _error_class(error: str) -> str:
        """Alerts carry an allowlisted error category, never an RPC exception or credential-bearing URL."""
        name = error.split(":", 1)[0]
        allowed = {"RpcError", "SendRefused", "SendPaused", "SendFailed", "CapExceeded", "RuntimeError",
                   "ValueError", "TypeError", "KeyError", "OSError", "TimeoutError"}
        return name if name in allowed else "ExecutionError"

    def _error_alert(self, action: str, tgt: dict | None, error: str, sent: int, paused: bool) -> None:
        """Alert every error after a broadcast; one before any broadcast (refusal, missing balance) alerts once per
        (action, error kind, target), then once per REPEAT_ALERT_S with the number of repeats in between (C49: 445
        identical refusals a day buried the real events). live_follow.jsonl still logs every step."""
        detail = {"error_class": self._error_class(error)} \
            if self.sender is not None and self.sender.guard.residual_unknown() else {"error": error}
        if sent:
            self._last_refusal = None
            self._alert("live_error", action=action, **detail, broadcasts=sent, paused=paused)
            return
        k, t, last = (action, error[:60], (tgt or {}).get("id")), self.clock(), self._last_refusal
        if last is not None and last["key"] == k and t - last["ts"] < self.REPEAT_ALERT_S:
            last["n"] += 1
            return
        extra = {"repeats": last["n"]} if last is not None and last["key"] == k and last["n"] else {}
        self._last_refusal = {"key": k, "ts": t, "n": 0}
        self._alert("live_error", action=action, **detail, broadcasts=0, paused=paused, **extra)

    def _say(self, out: dict, slot: str = "step") -> None:
        """Log + alert a non-acting step once per (action, reason class, target) - not every loop iteration. Each
        slot dedupes on its own (C61: a paused step and a failing report alternated in one slot, 2 alerts a minute)."""
        why = str(out.get("why", ""))
        cls = why.split(" for ")[0] if why.startswith("paper runner silent") else why.split(" (")[0][:80]
        k = (out["action"], cls, out.get("target_id"))
        if self._last_said.get(slot) == k:
            return
        self._last_said[slot] = k
        self._log(out)
        if out["action"] != "none":      # a trade decision that reaches here was not executed (dry-run): say so
            act = out["action"]
            self._alert(("live_would_" if act in ("open", "rebalance", "exit") else "live_") + act, why=why,
                        target_id=out.get("target_id"))

    def book(self) -> dict | None:
        p = self.dir / "live_book.json"
        return json.loads(p.read_text()) if p.exists() else None

    def _write(self, name: str, d: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / (name + ".tmp")
        tmp.write_text(json.dumps(d, indent=1, default=str))
        tmp.replace(self.dir / name)

    # ------------------------------------------------------------------ chain reads for the live book
    def _balances(self, meta: PoolMeta) -> dict:
        """Wallet balances of every token an action can move: pool legs, book quote, wrapped native, and loose."""
        toks = {t.address.lower() for t in (meta.token0, meta.token1)} | {
            self._fund_token(meta.chain), self.cfg[meta.chain]["wrapped_native"].lower()}
        toks |= set((self.book() or {}).get("loose") or {})
        out = {t: balance(self.rpc, t, self.wallet) for t in sorted(toks)}
        out["native"] = int(self.rpc.call("eth_getBalance", [self.wallet, "latest"]), 16)
        return out

    def _u(self, meta: PoolMeta) -> dict:
        return {t.address.lower(): float(self.usd(meta.chain, t.address) or 0.0) for t in (meta.token0, meta.token1)}

    def _quote_token(self, meta: PoolMeta) -> str:
        tgt = exit_target_leg(meta, self.cfg)
        if tgt is None:
            raise ValueError(f"{meta.address}: no stable / wrapped-native leg to fund from")
        return (meta.token0 if tgt else meta.token1).address

    def _fund_token(self, chain: str) -> str:
        """The token the slot's capital is held in between positions: the live book's quote, else the chain's stable."""
        bk = self.book()
        return (bk["quote"] if bk and bk.get("quote") else self.cfg[chain]["stables"][0]).lower()

    def _slot_holds(self, token: str, wallet_raw: int) -> int:
        """Raw `token` the slot may spend: the wallet balance, capped at what the live book attributes to the slot
        (the wallet can hold more than the slot, e.g. gas-top-up leftovers); the wallet balance before any book."""
        bk = self.book()
        if bk is None:
            return wallet_raw
        return max(0, min(wallet_raw, int((bk.get("loose") or {}).get(token.lower(), 0))))

    def _u_native(self, chain: str) -> float | None:
        return self.usd(chain, self.cfg[chain]["wrapped_native"])

    def _token_gone(self, meta: PoolMeta, cur: dict) -> bool:
        """A fresh NPM positions() read of the recorded token reverts "Invalid token ID" (C61 review P2: not any error
        text from the price read that follows it). The record came from our own mint receipt, so gone = burned."""
        if not cur.get("token_id"):
            return False
        try:
            position(self.rpc, self.cfg, meta, int(cur["token_id"]))
        except RpcError as e:
            return "execution reverted" in str(e) and "Invalid token ID" in str(e)
        return False

    def _loose_incomplete(self, bk: dict) -> str | None:
        """With the recorded token burned, the book's loose legs are the whole slot only after an action that failed
        before any mint went out AND whose wallet deltas were folded into the book (C61 review: a replacement minted
        before a later failure is in no record; a process that died mid-action never ran _book_partial)."""
        import re
        inflight = self.dir / "inflight.json"
        if not inflight.exists():
            return "recorded token burned outside a recorded action: a replacement position may be missing"
        t0 = int(json.loads(inflight.read_text()).get("ts") or 0)
        m = re.search(r" at (\d+):", str(bk.get("partial") or ""))
        pts = bk.get("partial_ts") or (int(m.group(1)) if m else None)      # pre-C61 books: the note's own time
        if bk.get("broken") or pts is None or int(pts) < t0:
            return "the book's loose legs were not updated after the action (stopped mid-action?): they may be stale"
        if self.sender is None:
            return "no exec audit to rule out a mint since the action started"
        recs = self.sender.guard.records()
        sent = [r for r in recs if r.get("event") == "broadcast" and int(r.get("ts") or 0) >= t0]
        if any(r.get("kind") == "mint" for r in sent):
            return "a mint was broadcast since the action started: its position is not in the record"
        mined = {r["bid"]: int(r.get("ts") or 0) for r in recs if r.get("event") == "mined" and r.get("bid")}
        if any(not r.get("bid") or r["bid"] not in mined or mined[r["bid"]] > int(pts) for r in sent):
            # second re-review P1: a tx that timed out confirms after _book_partial took its balance snapshot
            return "a tx of the action was not settled when the book was updated: the loose legs may be stale"
        return None

    def _pos_tokens(self, meta: PoolMeta, cur: dict) -> dict:
        """Principal of the recorded position at the current price ({} when flat)."""
        if not cur.get("token_id"):
            return {}
        pos = position(self.rpc, self.cfg, meta, int(cur["token_id"]))
        sp, _ = price(self.rpc, meta)
        a0, a1 = get_amounts_for_liquidity(sp, get_sqrt_ratio_at_tick(pos.tick_lower),
                                           get_sqrt_ratio_at_tick(pos.tick_upper), pos.liquidity)
        return {meta.token0.address.lower(): a0, meta.token1.address.lower(): a1}

    def _fees_tokens(self, meta: PoolMeta, cur: dict) -> dict:
        """Uncollected fees: eth_call of NPM.collect(max) from the owner (read-only; collect pokes the pool first)."""
        if not cur.get("token_id"):
            return {}
        ret = self.rpc.eth_call(self.cfg[meta.chain]["npm"], encode.enc_collect(int(cur["token_id"]), self.wallet),
                                from_=self.wallet)
        f0, f1 = encode.dec_pair_return(ret)
        return {meta.token0.address.lower(): f0, meta.token1.address.lower(): f1}

    def verify_current(self, cur: dict) -> str | None:
        """None when the recorded position matches chain (owner = wallet, same ticks, liquidity > 0), else why not."""
        if not cur.get("token_id"):
            return None
        meta = self.metas[cur["pool"]]
        try:
            pos = position(self.rpc, self.cfg, meta, int(cur["token_id"]))
        except Exception as e:  # noqa: BLE001 - a burned / foreign token id
            return f"positions({cur['token_id']}) unreadable: {e}"[:200]
        if (pos.tick_lower, pos.tick_upper) != (int(cur["tick_lower"]), int(cur["tick_upper"])) or pos.liquidity <= 0:
            return f"chain ticks {(pos.tick_lower, pos.tick_upper)} L {pos.liquidity} != record {cur}"
        return None

    # ------------------------------------------------------------------ one step
    def step(self, armed: bool = False) -> dict:
        tgt, cur = self.target(), self.current()
        inflight = self.dir / "inflight.json"
        if armed and inflight.exists():
            why = "an action was in flight when the follower stopped; manual residual and position recovery required"
            if self.sender is not None and not self.sender.guard.paused():
                self.sender.guard.pause("live follower: " + why)
                self._alert("live_error", why=why)
            if self.sender is not None and not self.sender.guard.residual_unknown():
                self.sender.mark_residual_pending("follower_inflight_unknown")
            out = {"action": "paused", "why": why, "target_id": (tgt or {}).get("id"), "current": cur}
            self._say(out)
            return out
        if armed and self.sender is not None and self.sender.guard.paused():
            out = {"action": "paused", "why": "sending is paused; inspect the exec audit before manual recovery",
                   "target_id": (tgt or {}).get("id"), "current": cur}
            self._say(out)
            return out
        bad = self.verify_current(cur)
        if bad:
            out = {"action": "refuse", "why": bad, "target_id": (tgt or {}).get("id"), "current": cur}
            self._say(out)
            return out
        tick = None
        if tgt and tgt.get("pool") in self.metas:
            tick = price(self.rpc, self.metas[tgt["pool"]])[1]
        if tgt and tgt.get("pool") is not None and tgt["pool"] not in self.metas:
            action, why = "wait", f"target pool {tgt['pool']} is not a main-slot pool"
        elif tgt and tgt.get("pool") is not None and tgt["pool"] != tgt.get("active") and not tgt.get("flat"):
            action, why = "wait", f"target pool {tgt['pool']} is not the active pool {tgt.get('active')}"
        else:
            action, why = decide(tgt, cur, self.clock(), tick, **self.decide_kw)
        out = {"action": action, "why": why, "tick": tick, "target_id": (tgt or {}).get("id"), "current": cur}
        if action in ("none", "wait") or not armed:
            out["executed"] = False
            self._say(out)
            return out
        if self.sender is None:
            raise RuntimeError("armed step needs a Sender")
        meta = self.metas[tgt["pool"] if action == "open" else cur["pool"]]
        g = self.sender.guard
        recs0 = g.records()
        k0 = len(recs0)
        before = self._balances(meta)
        self._write("inflight.json", {"action": action, "target_id": tgt["id"], "current": cur, "ts": int(self.clock())})
        try:
            new = self._execute(action, meta, tgt, cur)
        except Exception as e:  # noqa: BLE001 - every failure is logged; one after a broadcast also pauses sending
            recent = g.records()[k0:]
            broadcasts = [r for r in recent if r.get("event") == "broadcast"]
            sent = len(broadcasts)
            if sent and not g.paused():
                g.pause(f"live follower {action} failed after {sent} broadcast(s); manual investigation required")
            if sent:
                mined_bids = {r["bid"] for r in recent if r.get("event") == "mined" and r.get("bid")}
                mined_hashes = {r["tx_hash"] for r in recent if r.get("event") == "mined" and r.get("tx_hash")}
                if not g.residual_unknown() and any(
                    r["bid"] not in mined_bids if r.get("bid") else r.get("tx_hash") not in mined_hashes
                    for r in broadcasts
                ):
                    self.sender.mark_residual_pending("plan_interrupted")
            if not sent:
                inflight.unlink(missing_ok=True)       # nothing went out: the wallet is as before
            else:
                self._book_partial(action, meta, before, sent, e)
            out.update(executed=False, error=f"{type(e).__name__}: {e}"[:300], broadcasts=sent)
            self._log(out)
            self._error_alert(action, tgt, out["error"], sent, bool(g.paused()))
            return out
        txs, rec = new
        self._save(rec)
        inflight.unlink(missing_ok=True)               # the position record is current again
        try:
            after = self._balances(meta)
            if self.book() is None:
                self._write("live_book.json", self._book_first(meta, before, after))
            bk = recon.book_apply(self.book(), action, before, after, self._u_native(meta.chain), int(self.clock()),
                                  self._pos_tokens(meta, rec) if rec else {}, self._u(meta), (tgt or {}).get("paper"))
            bk.pop("partial", None)        # C58: a completed action supersedes an earlier partial's note (alert log keeps it)
            self._write("live_book.json", bk)
        except Exception as e:  # noqa: BLE001 - the trade is done and recorded; only the attribution is incomplete
            bk = self.book() or {}
            self._write("live_book.json", {**bk, "broken": f"{action} at {int(self.clock())}: {e}"[:300]})
            self._alert("live_book_error", action=action, error=f"{type(e).__name__}: {e}"[:300])
        # the sender's zero-residual approve(0) resets are mined txs of this action too but not in its return value:
        # take every tx the exec audit saw mined during the action (C24 P3), plan txs first if the audit lacks one
        mined = [r for r in g.records()[k0:] if r.get("event") == "mined" and r.get("tx_hash")]
        seen = {r["tx_hash"] for r in mined}
        extra = [t for t in txs if t.get("tx_hash") not in seen]
        out.update(executed=True, tx_hashes=[t["tx_hash"] for t in extra] + [r["tx_hash"] for r in mined],
                   gas_usd=sum(t.get("gas_usd", 0) for t in extra) + sum(r.get("gas_usd") or 0 for r in mined),
                   new_position=rec)
        self._log(out)
        self._alert("live_" + action, why=why, tx_hashes=out["tx_hashes"], position=rec)
        return out

    def _book_first(self, meta: PoolMeta, before: dict, after: dict) -> dict:
        """The live book of the slot's first action: its capital is what the action took from the wallet (every token
        whose balance fell), valued now; the budget stays the cap only (C43 review 1)."""
        q, f = self._quote_token(meta).lower(), self._fund_token(meta.chain)
        if f != q and before.get(f, 0) > after.get(f, 0):             # the first open converted from f (C43)
            q = f
        took = {t: int(before[t]) - int(after.get(t, 0)) for t in before if t != "native"}
        took = {t: v for t, v in took.items() if v > 0}
        u = {t: float(self.usd(meta.chain, t) or 0.0) for t in took}
        return recon.book_open(self.budget, q, self.usd(meta.chain, q), meta.chain, loose=took, u=u)

    def _book_partial(self, action: str, meta: PoolMeta, before: dict, sent: int, err: Exception) -> None:
        """An action that failed after >= 1 broadcast (sending is paused) still moved the wallet: fold the balance
        deltas into the book (no basket, no position) so what it bought - e.g. the WBNB of a conversion whose mint then
        failed - is the slot's on the next attempt, not invisible surplus (C43 review 4)."""
        try:
            after = self._balances(meta)
            if all(int(after.get(t, 0)) == int(v) for t, v in before.items() if t != "native"):
                return
            if self.book() is None:
                self._write("live_book.json", self._book_first(meta, before, after))
            bk = recon.book_apply(self.book(), action + "_partial", before, after, self._u_native(meta.chain),
                                  int(self.clock()), None, self._u(meta), None)
            self._write("live_book.json", {**bk, "partial_ts": int(self.clock()),
                                           "partial": f"{action} failed after {sent} broadcast(s) at "
                                                      f"{int(self.clock())}: {err}"[:300]})
        except Exception as e:  # noqa: BLE001 - sending is paused already; the human reconciling sees this
            bk = self.book() or {}
            self._write("live_book.json", {**bk, "broken": f"{action} partial at {int(self.clock())}: {e}"[:300]})
            self._alert("live_book_error", action=action, error=f"{type(e).__name__}: {e}"[:300])

    def _execute(self, action: str, meta: PoolMeta, tgt: dict, cur: dict) -> tuple[list[dict], dict]:
        if action == "open":
            txs, tid = self.open_at(meta, int(tgt["tick_lower"]), int(tgt["tick_upper"]))
            return txs, {"pool": tgt["pool"], "token_id": tid, "tick_lower": int(tgt["tick_lower"]),
                         "tick_upper": int(tgt["tick_upper"]), "target_id": tgt["id"], "ts": int(self.clock())}
        if action == "rebalance":
            txs, tid = self.rebalance(meta, int(cur["token_id"]), int(tgt["tick_lower"]), int(tgt["tick_upper"]))
            return txs, {"pool": cur["pool"], "token_id": tid, "tick_lower": int(tgt["tick_lower"]),
                         "tick_upper": int(tgt["tick_upper"]), "target_id": tgt["id"], "ts": int(self.clock())}
        # C82 review P5: only a kill takes the band exit - paper flat / halted, or a pool switch the paper made BECAUSE
        # of a kill on the pool held here (round 2: a kill_exit to an already-open backup targets an open there, flat
        # False); any other pool switch keeps the one-plan exit
        sw = (tgt or {}).get("switch") or {}
        kill = bool(tgt is None or tgt.get("halted") or tgt.get("flat") or tgt.get("tick_lower") is None
                    or (sw.get("reason") == "kill_exit" and sw.get("prev") == cur.get("pool")
                        and sw.get("pool") == tgt.get("pool")))
        return self.exit(meta, int(cur["token_id"]), kill=kill), {}

    # ------------------------------------------------------------------ reconciliation
    def report(self) -> dict | None:
        """Live-vs-paper evaluation now -> `live_status.json`; one `recon_daily` row per UTC day (the previous day's
        tx hashes), written by the first report after 00:30Z."""
        bk = self.book()
        if bk is None:
            return None
        cur, tgt = self.current(), self.target() or {}
        meta = self.metas.get(cur.get("pool") or "")
        # C61: the recorded token can be burned by an action that failed later (e.g., a rebalance burned
        # the old position NFT, then its mint failed). What it held is in the book's loose legs: value it as empty, say so.
        pos, fees, burned = {}, {}, False
        if meta is not None:
            try:
                pos = self._pos_tokens(meta, cur)
            except Exception:
                if not self._token_gone(meta, cur):
                    raise
                burned = True
            if not burned:
                fees = self._fees_tokens(meta, cur)
        u = {t: float(self.usd(bk["chain"], t) or 0.0) for t in set(bk["loose"]) | set(pos) | set(fees)}
        if meta is not None and not burned and cur.get("token_id") and not (self.dir / "inflight.json").exists() and \
                recon.needs_anchor(bk, cur.get("pool"), tgt.get("paper")):
            bk = recon.anchor(bk, pos, fees, tgt["paper"], int(self.clock()))   # pre-C59 book after a pool switch
            self._write("live_book.json", bk)
        # C68: the deviation values live at the paper mark's prices when the mark is this pool's (else the old reading)
        pt = (meta.token0.address, meta.token1.address) if hasattr(meta, "token0") and \
            (tgt.get("paper") or {}).get("pool") == cur.get("pool") else None
        ev = recon.evaluate(bk, pos, fees, u, tgt.get("paper"), pt)
        hold = {t: bk["loose"].get(t, 0) + pos.get(t, 0) + fees.get(t, 0) for t in u}
        ev["unpriced"] = sorted(t for t, v in hold.items() if v and not u[t])   # valued at 0: equity understated
        if burned:
            ev["burned_token"] = int(cur["token_id"])
            why = self._loose_incomplete(bk)
            if why:
                ev["incomplete"] = why
        now = self.clock()
        st = {"ts": int(now), "position": cur, "eval": ev, "book": bk}
        self._write("live_status.json", st)
        day = datetime.fromtimestamp(now, timezone.utc)
        prev = datetime.fromtimestamp(now - 86400, timezone.utc).strftime("%Y-%m-%d")
        done = self.dir / "recon_daily.jsonl"
        have = {json.loads(x)["date"] for x in done.read_text().splitlines()} if done.exists() else set()
        if day.hour * 60 + day.minute >= 30 and prev not in have and bk.get("opened_ts") and \
                bk["opened_ts"] < now - (day.hour * 3600 + day.minute * 60 + day.second):
            txs = []
            p = self.dir / "live_follow.jsonl"
            for line in (p.read_text().splitlines() if p.exists() else []):
                r = json.loads(line)
                if r.get("executed") and datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%d") == prev:
                    txs += r.get("tx_hashes") or []
            ps = "flat" if not cur.get("token_id") else f"#{cur['token_id']} [{cur['tick_lower']},{cur['tick_upper']})"
            if ev.get("burned_token"):
                ps = f"#{ev['burned_token']} burned (loose legs only)"
            if ev.get("incomplete"):
                ps += f" INCOMPLETE: {ev['incomplete']}"
            row = {"date": prev, "ts": int(now), "eval": ev, "position": ps, "tx_hashes": txs}
            with open(done, "a") as f:
                f.write(json.dumps(row, default=str) + "\n")
            md = self.dir / "recon_daily.md"
            if not md.exists():
                md.write_text("# live main/dust vs paper (one row per UTC day; lpbot.live.recon)\n\n" + recon.MD_HEAD + "\n")
            with open(md, "a") as f:
                f.write(recon.md_row(prev, ev, ps, txs) + "\n")
            self._alert("live_daily", date=prev, net=ev["net"], pnl_usd=ev["pnl_usd"], deviation_usd=ev["deviation_usd"],
                        **({"incomplete": ev["incomplete"]} if ev.get("incomplete") else {}))
        return st

    # ------------------------------------------------------------------ actions (every tx through the Sender)
    # C60: a plan's calls go out one by one (preflight, send, receipt, returns check: 10-20 measured 12-18 s each) after
    # ~30 s of set-up, all under the one deadline fixed at build time. 10-20 00:00Z the first live 8-call rebalance
    # reached its mint 161 s after the build, past now + 120 s ("Transaction too old"; 7 txs mined, the legs left
    # loose, paused). The deadline now covers the plan's most calls at PLAN_CALL_S each, never less than deadline_s.
    PLAN_SETUP_S, PLAN_CALL_S = 60, 40
    PLAN_CALLS = {"open": 3, "exit": 5, "rebalance": 8}    # most calls of build_open / build_exit / build_rebalance

    def _deadline(self, plan: str) -> int:
        return int(self.clock()) + max(self.deadline_s, self.PLAN_SETUP_S + self.PLAN_CALL_S * self.PLAN_CALLS[plan])

    def open_at(self, meta: PoolMeta, lo: int, hi: int) -> tuple[list[dict], int]:
        """RoundTrip.open at the paper ticks instead of a range around the price (same caps / plans). Funds from what
        the slot holds of BOTH pool legs (capped at the budget and at the live book's share of the wallet); a shortfall
        is converted from the book quote first, then wrapped native (unique sources, excluding pool legs; C43/E6).
        All conversions are planned before sending; their combined input USD cost is at most the budget shortfall,
        and every source is capped by _slot_holds. Before any broadcast the deployable amount - held legs plus
        conversion minimum outputs, both less slippage - must reach min_open_frac x budget (C43 review 2, 3).
        Source priority and the existing C43 USDT -> wrapped-native path are unchanged when that source suffices."""
        rt = RoundTrip(self.sender, self.rpc, self.cfg, self.usd, slippage_bps=self.slip, deadline_s=self.deadline_s,
                       clock=self.clock)
        g, caps = self.sender.guard, self.sender.guard.caps
        from lpbot.exec.sender import CapExceeded
        if self.budget > caps.per_tx_usd or self.sender.spent_today() + 2 * self.budget > caps.per_day_usd:
            g.audit({"event": "refused", "stage": "live_open_caps", "pool": meta.address, "budget_usd": self.budget})
            raise CapExceeded(f"live open of ${self.budget:.2f} (swap + mint) does not fit the per-tx / today's cap")
        qi = rt._quote_side(meta)
        toks = (meta.token0, meta.token1)
        addr = [t.address.lower() for t in toks]
        u = [float(self.usd(meta.chain, a) or 0.0) for a in addr]
        if not u[qi]:
            raise RuntimeError(f"no USD price for {toks[qi].symbol}")
        # both legs the slot already holds count (an unpriced risky leg counts 0 and is left alone)
        h = [self._slot_holds(a, balance(self.rpc, a, self.sender.wallet)) if u[k] else 0 for k, a in enumerate(addr)]
        held = h[0] * u[0] + h[1] * u[1]
        if held > self.budget:
            h = [int(x * self.budget / held) for x in h]
            held = h[0] * u[0] + h[1] * u[1]
        keep = 1.0 - self.slip / 1e4
        conversions, why = [], ""
        remaining = self.budget - held
        sources = dict.fromkeys((self._fund_token(meta.chain), self.cfg[meta.chain]["wrapped_native"].lower()))
        for fund in sources:
            if remaining <= 0 or fund in addr:
                continue
            uf = float(self.usd(meta.chain, fund) or 0.0)
            if not math.isfinite(uf) or uf <= 0:
                continue
            conv, reason = self._conversion(meta.chain, fund, addr[qi], remaining, fund_usd=uf)
            why += reason
            if conv:
                conversions.append(conv)
                remaining = max(0.0, remaining - conv[2] * uf)
        deployable = held * keep + sum(conv[3] * keep * u[qi] for conv in conversions)
        if deployable < self.min_open_frac * self.budget:
            raise RuntimeError(f"slot holds ${deployable:.2f} deployable at conservative quotes (< "
                               f"{self.min_open_frac:.0%} of the ${self.budget:.2f} budget){why}")
        txs: list[dict] = []
        for conv in conversions:
            # C43/E6: convert the shortfall in either direction through a configured funding pool, inside the same
            # budget and caps; verified conversion returns offset its spend in the daily counter (C41).
            from lpbot.exec.txbuild import build_swap
            mc, zfo, amt, out = conv
            b0 = balance(self.rpc, addr[qi], self.sender.wallet)
            txs += self.sender.execute(build_swap(mc, self.cfg, self.sender.wallet, zfo, amt, out, self.slip))
            h[qi] += max(0, balance(self.rpc, addr[qi], self.sender.wallet) - b0)
        sp, _ = price(self.rpc, meta)
        zfo, amt = self._ratio_swap(meta, sp, lo, hi, h[0], h[1], u)
        b0 = [balance(self.rpc, a, self.sender.wallet) for a in addr]
        if zfo is not None and amt > 0:
            from lpbot.exec.txbuild import build_swap
            out = quoter_out(self.rpc, self.cfg, meta, zfo, amt)
            txs += self.sender.execute(build_swap(meta, self.cfg, self.sender.wallet, zfo, amt, out, self.slip))
        b1 = [balance(self.rpc, a, self.sender.wallet) for a in addr]
        use = [max(0, h[k] + b1[k] - b0[k]) for k in (0, 1)]      # what the slot holds of each leg after the ratio swap
        sp, _ = price(self.rpc, meta)
        dec = RangeDecision(Action.OPEN, lo, hi, None, None, "live follow")
        mint_txs = self.sender.execute(build_open(meta, self.cfg, self.sender.wallet, dec, use[0], use[1], self.slip,
                                                  self._deadline("open"), current_sqrt_price=sp))
        txs += mint_txs
        mint = next(t for t in mint_txs if t["kind"] == "mint")
        tid = minted_token_id(mint["receipt"], self.cfg[meta.chain]["npm"], self.sender.wallet)
        if tid is None:
            raise RuntimeError("mint receipt has no token id")
        return txs, tid

    def _ratio_swap(self, meta: PoolMeta, sp: int, lo: int, hi: int, a0: int, a1: int,
                    u: list[float]) -> tuple[bool | None, int]:
        """The ratio swap, sized with its own price impact (C58). swap_size_to_target matches the legs at the price
        BEFORE the swap; in a thin pool the swap moves the price (C57: $27.65 moved FXIon/WBNB ~4 ticks) and the mint at
        the moved price leaves the excess leg loose ($1.45 of $89.41). Start at the spot size s0, quote it for the price
        after, and if the mint would then leave more than RATIO_TOL_USD loose, bisect the amount between the
        spot size and the whole leg (still short) or 0 and the spot size (overshot). The direction never flips and the
        swap is never dropped (C54 review); any quote failure falls back to s0, today's sizing (C58 review P2: also one
        in the middle of the search - a timeout is not "too large"). At most RATIO_ITER impact quotes, the spot one
        included (review P3); open_at's own amount_out_min quote of the chosen size is one more."""
        zfo, s0 = swap_size_to_target(meta, sp, lo, hi, a0, a1)
        if zfo is None or s0 <= 0:
            return zfo, s0

        sa, sb = get_sqrt_ratio_at_tick(lo), get_sqrt_ratio_at_tick(hi)

        def miss(s: int) -> float:
            """USD the mint would leave loose after swapping s, at the moved price: > 0 when the excess is the swap's
            input leg (short: swap more), < 0 when it is the output leg (overshot)."""
            out, after = quoter_after(self.rpc, self.cfg, meta, zfo, s)
            b0, b1 = (a0 - s, a1 + out) if zfo else (a0 + out, a1 - s)
            t0, t1 = get_amounts_for_liquidity(after, sa, sb, get_liquidity_for_amounts(after, sa, sb, b0, b1))
            e0, e1 = (b0 - t0) * u[0], (b1 - t1) * u[1]
            return (e0 if zfo else e1) - (e1 if zfo else e0)
        try:
            m0 = miss(s0)
        except Exception as e:  # noqa: BLE001 - the spot size is what every open before C58 used
            self.sender.guard.audit({"event": "ratio_impact_fallback", "pool": meta.address, "amount": s0,
                                     "error": f"{type(e).__name__}: {e}"[:200]})
            return zfo, s0
        best = (abs(m0), s0)
        if best[0] > self.RATIO_TOL_USD:
            lo_s, hi_s = (s0, a0 if zfo else a1) if m0 > 0 else (0, s0)
            for _ in range(self.RATIO_ITER - 1):
                mid = (lo_s + hi_s) // 2
                if mid in (lo_s, hi_s):
                    break
                try:
                    m = miss(mid)
                except Exception as e:  # noqa: BLE001 - revert or transport error alike: the spot size, as before C58
                    self.sender.guard.audit({"event": "ratio_impact_fallback", "pool": meta.address, "amount": s0,
                                             "at": mid, "error": f"{type(e).__name__}: {e}"[:200]})
                    return zfo, s0
                best = min(best, (abs(m), mid))
                if abs(m) <= self.RATIO_TOL_USD:
                    break
                lo_s, hi_s = (mid, hi_s) if m > 0 else (lo_s, mid)
        self.sender.guard.audit({"event": "ratio_sized", "pool": meta.address, "zero_for_one": zfo, "spot_amount": s0,
                                 "spot_miss_usd": round(m0, 4), "amount": best[1], "miss_usd": round(best[0], 4)})
        return zfo, best[1]

    def _conversion(self, chain: str, fund: str, q: str, usd_needed: float,
                    *, fund_usd: float | None = None) -> tuple[tuple | None, str]:
        """Plan (no broadcast) a swap of up to `usd_needed` of the slot's `fund` token into `q` through a configured
        funding pool (the chain's USD reference pool) -> ((pool, zfo, amount in, quoted out) | None, why-not)."""
        mc = next((m for m in self.funding_pools if m.chain == chain and
                   {m.token0.address.lower(), m.token1.address.lower()} == {fund, q}), None)
        uf = float(self.usd(chain, fund) or 0.0) if fund_usd is None else fund_usd
        amt = min(self._slot_holds(fund, balance(self.rpc, fund, self.sender.wallet)),
                  int(usd_needed / uf)) if uf else 0
        if amt <= 0 or amt * uf < self.MIN_SWAP_USD:
            return None, ""
        if mc is None:
            return None, f"; no funding pool converts {fund} -> {q} on {chain}"
        zfo = mc.token0.address.lower() == fund
        return (mc, zfo, amt, quoter_out(self.rpc, self.cfg, mc, zfo, amt)), ""

    def _sweep(self, meta: PoolMeta, pos, sp: int) -> tuple[int, int]:
        """C58: the slot's loose pool legs to add to a re-mint (build_rebalance extra0 / extra1). build_rebalance mints
        only what it can count on - the decrease minimums (-slippage) and the swap's amount_out_min - so every
        rebalance leaves ~0.5-1 % of the position in the wallet, and an open can leave a remainder when the price moves
        between sizing and the swap (C57: $1.45 FXIon). Without a sweep that idle part only grows. Capped at what the
        slot holds (the live book's loose, the wallet balance) and at the budget less the position's value now; an
        unpriced leg is left alone. Nothing without a sound live book (C58 review P1): `_slot_holds` falls back to the
        whole wallet when there is no book, and the owner's tokens must never be swept into the slot."""
        bk = self.book()
        if bk is None or bk.get("broken"):
            return 0, 0
        toks = (meta.token0.address.lower(), meta.token1.address.lower())
        u = [float(self.usd(meta.chain, a) or 0.0) for a in toks]
        ex = [self._slot_holds(a, balance(self.rpc, a, self.sender.wallet)) if u[k] else 0 for k, a in enumerate(toks)]
        v = ex[0] * u[0] + ex[1] * u[1]
        if v <= 0:
            return 0, 0
        p0, p1 = get_amounts_for_liquidity(sp, get_sqrt_ratio_at_tick(pos.tick_lower),
                                           get_sqrt_ratio_at_tick(pos.tick_upper), pos.liquidity)
        room = self.budget - (p0 + pos.fees0) * u[0] - (p1 + pos.fees1) * u[1]
        if room <= 0:
            return 0, 0
        return (ex[0], ex[1]) if v <= room else (int(ex[0] * room / v), int(ex[1] * room / v))

    def rebalance(self, meta: PoolMeta, token_id: int, lo: int, hi: int) -> tuple[list[dict], int]:
        pos = position(self.rpc, self.cfg, meta, token_id)
        sp, _ = price(self.rpc, meta)
        dec = RangeDecision(Action.REMINT, lo, hi, None, None, "live follow")
        e0, e1 = self._sweep(meta, pos, sp)

        def q(z, amount):
            return quoter_out(self.rpc, self.cfg, meta, z, amount)
        txs = self.sender.execute(build_rebalance(meta, self.cfg, self.sender.wallet, pos, dec, sp, self.slip,
                                                  self._deadline("rebalance"), extra0=e0, extra1=e1, quote_out=q))
        mint = next(t for t in txs if t["kind"] == "mint")
        tid = minted_token_id(mint["receipt"], self.cfg[meta.chain]["npm"], self.sender.wallet)
        if tid is None:
            raise RuntimeError("mint receipt has no token id")
        return txs, tid

    def exit(self, meta: PoolMeta, token_id: int, kill: bool = False) -> list[dict]:
        pos = position(self.rpc, self.cfg, meta, token_id)
        sp, _ = price(self.rpc, meta)
        if kill:
            return self._kill_exit(meta, pos, sp)

        def q(z, amount):
            return quoter_out(self.rpc, self.cfg, meta, z, amount)
        return self.sender.execute(build_exit(meta, self.cfg, self.sender.wallet, pos, sp, self.slip,
                                              self._deadline("exit"), quote_out=q))

    def _kill_exit(self, meta: PoolMeta, pos, sp: int) -> list[dict]:
        """Kill exit in two phases (C82, owner 10-21, package section 7): (1) decrease + collect + burn with the
        decrease minimums as a price band (`build_exit(band=True)`), so a tick or two of drift between build and
        preflight no longer reverts the exit; (2) sell the risky leg that arrived.

        (2) sells what the collect receipt shows the wallet received of the risky token (C82 review P2: not the
        wallet's balance change, which other transfers could inflate or hide), and only when the wallet's balance rose
        by at least that much; anything else is ambiguous and raises. Its price is anchored BEFORE (1) (review P1, round
        2): QuoterV2 quotes the most risky principal the position can release anywhere in the decrease band, plus owed
        fees (when the band releases none, e.g. fees accrued in range on a position now out of it, the range's whole
        risky side: a larger size, so a conservative per-unit anchor); (2) quotes what arrived and refuses (raises) if
        that is more than the slippage below the anchor's output per unit - the one-plan exit's build-time
        amountOutMinimum, without its impact mismatch (a smaller sale has less impact, never a false refusal).
        A failure in (2) after (1) is the usual partial action: sending pauses, the book takes the balance deltas
        (`_book_partial`), the legs stay loose for the owner."""
        tgt = exit_target_leg(meta, self.cfg)
        plan = build_exit(meta, self.cfg, self.sender.wallet, pos, sp, self.slip, self._deadline("exit"),
                          swap_to_target=False, band=True)
        if tgt is None:
            return self.sender.execute(plan)
        zfo = not tgt                          # target is token0 -> sell token1 (zero_for_one False)
        risky = (meta.token0 if zfo else meta.token1).address.lower()
        sa, sb = get_sqrt_ratio_at_tick(pos.tick_lower), get_sqrt_ratio_at_tick(pos.tick_upper)
        dec = plan.expected["decrease"]
        pts = (dec.get("sqrt_price_min", sp), sp, dec.get("sqrt_price_max", sp))
        k = 0 if zfo else 1
        expect = max(get_amounts_for_liquidity(p, sa, sb, pos.liquidity)[k] for p in pts) + (pos.fees0, pos.fees1)[k]
        if expect <= 0:     # no risky principal in the band: fees accrued in range may still arrive - anchor per unit on
            expect = get_amounts_for_liquidity(sa if zfo else sb, sa, sb, pos.liquidity)[k]   # the whole range's
        ref = quoter_out(self.rpc, self.cfg, meta, zfo, expect) if expect > 0 else 0          # risky side
        b0 = balance(self.rpc, risky, self.sender.wallet)
        txs = self.sender.execute(plan)
        got = _received(txs, risky, self.sender.wallet)
        if got <= 0:
            return txs
        rose = balance(self.rpc, risky, self.sender.wallet) - b0
        if rose < got:
            raise RuntimeError(f"kill exit: the collect paid {got} of {risky} but the wallet rose by {rose}: "
                               "other transfers during the exit, the amount to sell is ambiguous")
        if not ref:
            raise RuntimeError(f"kill exit: {got} of {risky} arrived with no build-time price anchor")
        out = quoter_out(self.rpc, self.cfg, meta, zfo, got)
        floor = -(-ref * got * (10_000 - self.slip) // (expect * 10_000))   # the anchor less the slippage, per unit
        if out < floor:
            raise RuntimeError(f"kill exit: {risky} now quotes {out} for {got}, more than {self.slip} bp per unit "
                               f"below the build-time anchor ({ref} for {expect})")
        from lpbot.exec.txbuild import build_swap
        # round 3: amountOutMinimum is the anchor less the slippage at least (not the fresh quote less it again)
        return txs + self.sender.execute(build_swap(meta, self.cfg, self.sender.wallet, zfo, got, out, self.slip,
                                                    min_out_floor=floor))


def _received(txs: list[dict], token: str, wallet: str) -> int:
    """Raw amount of `token` that ERC20 Transfer logs in the receipts of the `collect` txs among `txs` paid to `wallet`
    (C82 review P2: the exit's own proceeds, not the wallet's balance change)."""
    w = "0x" + "0" * 24 + wallet.lower()[2:]
    tot = 0
    for t in txs:
        if t.get("kind") != "collect":
            continue
        for lg in (t.get("receipt") or {}).get("logs") or []:
            tp = [x.lower() for x in lg.get("topics") or []]
            if (str(lg.get("address", "")).lower() == token and len(tp) == 3 and tp[0] == TRANSFER_T0
                    and tp[2] == w and tp[1] != w):
                tot += int(lg.get("data") or "0x0", 16)
    return tot

def build(paper_state: str, state: str, rpc_url: str | None, armed: bool, signer_kind: str = "local",
          address: str | None = None, record: str | None = None, guard_clock=time.time) -> LiveFollower:
    """The follower for the main slot (active + backups) with the budget `targets.live_allocation_usd.main`.

    Signer modes:
      - `local` (default): loads an encrypted local keystore via `--record` / `LPBOT_WALLET_RECORD`.
      - `onchainos`: delegates signing to an external OnchainOS wallet (`--onchainos-address` / `LPBOT_WALLET_ADDRESS`).
      - `impersonate`: local Anvil fork rehearsal only (`--rpc-url` + wallet address).
    """
    from lpbot import config
    from lpbot.chain import snapshot
    from lpbot.exec.pricing import OnchainUsd
    from lpbot.exec.wallet_cli import _rpc
    chains, targets = config.load("chains"), config.load("targets")
    slot = targets["slots"]["main"]
    keys = [slot["active"], *slot.get("backups", [])]
    chain = keys[0].split(":")[0]
    rpc = _rpc(chain, rpc_url)
    metas = {k: snapshot.pool_meta(rpc, chains[chain]["dex"], k.split(":")[1]) for k in keys}
    ref = chains[chain].get("usd_ref_pool")
    ref_meta = snapshot.pool_meta(rpc, chains[chain]["dex"], ref) if ref else None
    usd = OnchainUsd(rpc, chains, list(metas.values()) + ([ref_meta] if ref_meta else []))
    rec_path = record or os.environ.get("LPBOT_WALLET_RECORD")
    wallet_addr = address or os.environ.get("LPBOT_WALLET_ADDRESS")
    rec_obj = None
    if signer_kind == "local":
        if rec_path:
            from lpbot.exec.keystore import WalletRecord
            rec_obj = WalletRecord.load(Path(rec_path))
            wallet_addr = wallet_addr or rec_obj.address
        elif armed:
            raise SystemExit("--signer local requires --record PATH (or LPBOT_WALLET_RECORD)")
    elif not wallet_addr:
        raise SystemExit(f"--signer {signer_kind} requires --wallet/--onchainos-address (or LPBOT_WALLET_ADDRESS)")
    if not wallet_addr:
        raise SystemExit("wallet address required: pass --record PATH, --wallet 0x..., or set LPBOT_WALLET_ADDRESS")
    sender = None
    if armed:
        from lpbot.exec.sender import ImpersonatedBroadcaster, OnchainosBroadcaster, Sender, SendGuard
        from lpbot.exec.txsign import CHAIN_IDS
        if signer_kind == "impersonate":
            if not rpc_url:
                raise SystemExit("--signer impersonate needs --rpc-url (local anvil)")
            signer = ImpersonatedBroadcaster(wallet_addr)
        elif signer_kind == "local":
            from lpbot.exec.keystore import load_key
            if rec_obj is None:
                raise SystemExit("--signer local requires --record PATH (or LPBOT_WALLET_RECORD)")
            signer = load_key(rec_obj)
        elif signer_kind == "onchainos":
            signer = OnchainosBroadcaster(wallet_addr, str(CHAIN_IDS[chain]))
        else:
            raise SystemExit(f"unsupported signer kind: {signer_kind!r}")
        sender = Sender(rpc, chain, signer, SendGuard(Path(state), clock=guard_clock), usd, armed=True)
    return LiveFollower(paper_state, state, rpc, chains, usd, metas, float(targets["live_allocation_usd"]["main"]),
                        sender, wallet=wallet_addr, funding_pools=(ref_meta,) if ref_meta else ())


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="lpbot.live.follower")
    ap.add_argument("--paper-state", default="./state/paper")
    ap.add_argument("--state", default="./state/live")
    ap.add_argument("--rpc-url")
    ap.add_argument("--armed", action="store_true", help="execute; without it the step only prints its decision")
    ap.add_argument("--signer", choices=["local", "onchainos", "impersonate"], default="local")
    ap.add_argument("--record", default=os.environ.get("LPBOT_WALLET_RECORD"),
                    help="public wallet record JSON for --signer local (env: LPBOT_WALLET_RECORD)")
    ap.add_argument("--wallet", "--onchainos-address", dest="wallet_address",
                    default=os.environ.get("LPBOT_WALLET_ADDRESS"),
                    help="EVM wallet address for onchainos/impersonate/dry-run (env: LPBOT_WALLET_ADDRESS)")
    ap.add_argument("--loop-s", type=float, default=0.0, help="repeat every N seconds (0 = once)")
    ap.add_argument("--report-s", type=float, default=900.0, help="live-vs-paper status every N seconds of the loop")
    a = ap.parse_args(argv)
    f = build(a.paper_state, a.state, a.rpc_url, a.armed, a.signer, a.wallet_address, a.record)
    last_report, report_ok = 0.0, True
    while True:
        if (Path(a.state) / "STOP").exists():       # launchd: KeepAlive only on a non-zero exit, so STOP stays stopped
            print("STOP file present; follower exiting", flush=True)
            return 0
        try:
            out = f.step(armed=a.armed)
            print(json.dumps(out, default=str), flush=True)
            if out.get("executed") or time.time() - last_report >= a.report_s:
                last_report = time.time()      # C61: a failing report retries at the next interval, not every loop
                report_ok = False
                f.report()
                report_ok = True
            if report_ok:                      # healthy again (incl. the last report): a later error alerts afresh
                f._last_said.pop("loop", None)
        except Exception as e:  # noqa: BLE001 - a read error outside an action: log once, retry next loop
            if a.loop_s <= 0:
                raise
            f._say({"action": "error", "why": f"{type(e).__name__}: {e}"[:300]}, slot="loop")
        if a.loop_s <= 0:
            return 0
        time.sleep(a.loop_s)


if __name__ == "__main__":
    raise SystemExit(main())
