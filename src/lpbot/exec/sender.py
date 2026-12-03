"""Guarded SEND path for the dust stage (design spec).

Every transaction goes through, in order (any failure stops before signing):
  1. pause check     - a revert / receipt timeout / non-zero residual allowance writes `SEND_PAUSED`; ordinary calls
                       stop until a human runs `send-resume`. The sole exception is the revoke-only channel below;
  2. armed check     - the Sender must be constructed with armed=True (CLI flag), the chain id must match;
  3. exact approvals - (owner hard rule) no approve >= 2**128, and every non-zero approve must equal an approval the
                       plan declares in plan.expected["approvals"] (what the next step spends);
  4. spend caps      - USD value the tx can pull out of the wallet (mint: desired amounts, swap: amountIn, + native
                       value + worst-case gas) <= per_tx_usd, and today's (UTC) total incl. this tx <= per_day_usd;
                       an approve's amount must itself fit the per-tx cap; unpriceable tokens / unknown calls refuse;
  5. preflight       - eth_call of this single call at the latest state (the earlier calls of the plan are already
                       mined, so the simulation is exact) with the plan's output expectations, then eth_estimateGas;
  6. sign + send     - legacy EIP-155 tx; the hash is written to the audit log BEFORE broadcast; wait for the receipt;
  7. receipt         - status 0 (reverted after a passing preflight) or no receipt in time -> pause + raise.
Before a plan can start, its declared (token, spender) pairs are fsynced to the audit. On success or a KNOWN failure,
read/revoke/read every pair: the revoke-only channel accepts only exact approve(spender, 0), zero native value,
and a durably declared pair. It retains preflight, gas price and per-tx gas USD caps; it bypasses pause and the daily
net capital cap, while its gas remains booked in the ordinary ledger. A known failure before ANY broadcast stays
retryable only when every declared allowance reads back zero. Otherwise the failure remains paused after cleanup.
An UNKNOWN outcome (broadcast error, missing/bad receipt, interrupted action) sends no revoke: residual_pending is
audited and alerted. `send-revoke` first confirms all in-flight broadcasts have bound mined receipts (a hashless
broadcast needs an operator-supplied BID=HASH), then cleans recorded pairs while paused. `send-resume` does this
before removing the pause; a bare SendGuard.resume cannot bypass unresolved scopes. A surviving or unreadable
allowance remains pending. A crash leaves its scope durable; the next execute/follower step pauses for recovery.
Normal sends and recovery share strict receipt validation: from/to/hash are mandatory and bound, status is 0/1,
block and gas quantities are unsigned hex, and used gas fits the recorded limit. Validation precedes `mined` and a
separate `receipt_bound` proof. E2's ordinary `mined` reconciliation is only accounting; it cannot clear unknown
recovery work. Manual recovery rechecks old unbound receipts without rewriting existing accounting records.

The audit log (`exec_audit.jsonl`, append + fsync) is also the cap ledger. Daily counter = NET new capital deployed
today (owner decision 2026-10-19, E11): sum of `spend_usd` of today's broadcast records (gross: amounts the tx can pull
out of the wallet + worst-case gas) minus sum of `returned_usd` of today's `returned` records - the USD value of the ERC20
transfers INTO the wallet in the receipt of each of our own mined (status 1) txs (collect after a decrease, swap output).
So capital an exit / switch / remint hands back can be re-deployed the same UTC day without counting twice: an exit +
reopen of the same $90 costs its friction (slippage, fees, gas) once. Genuinely new capital is still limited by
per_day_usd; the per-tx cap stays on the GROSS spend of each tx. Transfers into the wallet from anything but our own
mined txs (deposits) never count; unpriceable tokens count 0 (conservative). A logged transfer is credited only as far
as the wallet's balance of that token rose across the receipt's hash-bound block, additionally capped by its latest
balance. Each block's token increase is allocated once across our receipts; outgoing logs do not inflate it.
Unreadable history or latest balances credit 0 (fail closed; C41 review A and E2 scheme C). RPC numeric results are
still trusted: hash binding fixes block identity, and the latest cap bounds fabricated history by current holdings.
One day per tx (C41 review B): a tx's spend and its returns are both booked on the UTC day of its block (header
timestamp; the receipt day if the header cannot be read); a broadcast that has not confirmed yet is reserved on the
current day, every day, until its receipt is on record (`resolve_in_flight`). Stage by stage (C41 review C): a plan is
cap-checked in stages cut after each call that returns principal (collect, swap); before its first tx the whole plan
must fit with only the chain-guaranteed minimum returns credited, and each later stage is re-checked against the
counter holding the VERIFIED returns of the earlier ones. Key material only lives in the `PrivateKey` handed in.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from coincurve import PrivateKey

from lpbot.chain import abi
from lpbot.chain.rpc import CHAINS, Rpc, RpcError
from lpbot.exec import encode
from lpbot.exec.allowlist import MAX_EXACT_APPROVAL
from lpbot.exec.preflight import preflight
from lpbot.exec.txsign import CHAIN_IDS, address_of, sign_legacy
from lpbot.types import Call, TxPlan

PAUSE_FILE = "SEND_PAUSED"
AUDIT_FILE = "exec_audit.jsonl"
ZERO_SPEND_KINDS = {"decrease", "collect", "burn"}         # value flows INTO the wallet


class SendRefused(RuntimeError):
    """Refused before signing (nothing broadcast)."""


class SendPaused(SendRefused):
    pass


class CapExceeded(SendRefused):
    pass


class SendFailed(RuntimeError):
    """Broadcast but failed on chain (revert / no receipt): sending is paused."""


def bound_receipt(rc: dict, tx_hash: str, wallet: str, to: str, gas_limit: int | None = None) -> dict:
    """Strict mined evidence shared by normal sends and operator recovery. No defaults for missing RPC fields.

    The RPC still supplies the numeric facts; this verifies shape and binding before they can authorize a new nonce.
    Accounting-only `mined` records are deliberately not a substitute for this evidence.
    """
    def quantity(name: str) -> int:
        value = rc.get(name)
        if (not isinstance(value, str) or len(value) > 66
                or not re.fullmatch(r"0x[0-9a-fA-F]+", value)):
            raise ValueError("invalid receipt quantity")
        return int(value, 16)

    if not isinstance(rc, dict):
        raise ValueError("receipt is not an object")
    for field, expected, size in (("transactionHash", tx_hash, 64), ("from", wallet, 40), ("to", to, 40)):
        value = rc.get(field)
        if (not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{" + str(size) + r"}", value)
                or value.lower() != expected.lower()):
            raise ValueError("invalid receipt identity")
    status, block = quantity("status"), quantity("blockNumber")
    used, price = quantity("gasUsed"), quantity("effectiveGasPrice")
    if status not in (0, 1) or used <= 0 or price <= 0 or (gas_limit is not None and used > gas_limit):
        raise ValueError("invalid receipt status or gas")
    return {"status": status, "block": block, "gas_used": used, "gas_price": price}


@dataclass(frozen=True)
class Caps:
    per_tx_usd: float = 100.0          # owner precedent (External CLI Wallet policy), confirmed 2026-10-15
    per_day_usd: float = 200.0
    gas_limit_mult: float = 1.25       # gas limit = estimate x mult (the worst case counted against the caps)
    max_gas_price_gwei: dict = field(default_factory=lambda: {"bsc": 5.0, "robinhood": 1.0})
    receipt_timeout_s: float = 180.0


class UrlRpc(Rpc):
    """Rpc against an explicit endpoint (local anvil fork in tests, or a private RPC)."""

    def __init__(self, chain: str, url: str):
        super().__init__(chain, use_hyperrpc=False)
        self.cfg = dataclasses.replace(CHAINS[chain], public_rpc=url, logs_rpc=url)


# ----------------------------------------------------------------------------- guard: pause + caps + audit
class SendGuard:
    def __init__(self, state_dir: Path, caps: Caps | None = None, clock: Callable[[], float] = time.time):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.caps = caps or Caps()
        self.clock = clock

    @property
    def pause_path(self) -> Path:
        return self.dir / PAUSE_FILE

    @property
    def audit_path(self) -> Path:
        return self.dir / AUDIT_FILE

    def paused(self) -> str | None:
        return (self.pause_path.read_text() or "sending paused (empty pause marker)") if self.pause_path.exists() else None

    def pause(self, reason: str) -> None:
        if not self.pause_path.exists():
            self.pause_path.write_text(f"{_iso(self.clock())} {reason}\n")
        self.audit({"event": "pause", "reason": reason})

    def resume(self, note: str) -> None:
        """Human action only (CLI `send-resume`): clears the pause, logged with the operator's note."""
        if not note.strip():
            raise ValueError("a resume needs a note saying what was investigated")
        if self.recovery_in_flight() or self.pending_residuals() or self.residual_unknown():
            raise SendPaused("residual recovery required: use send-revoke / send-resume with an armed Sender")
        prev = self.paused()
        if self.pause_path.exists():
            self.pause_path.unlink()
        self.audit({"event": "resume", "note": note, "was": prev})

    def audit(self, rec: dict) -> None:
        rec = {"ts": int(self.clock()), "iso": _iso(self.clock()), **rec}
        with open(self.audit_path, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def records(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [json.loads(x) for x in self.audit_path.read_text().splitlines() if x.strip()]

    def pending_residuals(self) -> list[dict]:
        """Uncleared declarations, persisted BEFORE a plan can grant an allowance (also survive a crash)."""
        pending = {}
        for r in self.records():
            identity = r.get("chain"), r.get("wallet")
            if not all(identity):
                continue
            if r.get("event") in ("allowance_scope", "residual_pending"):
                for p in r.get("pairs") or []:
                    key = (*identity, p["token"].lower(), p["spender"].lower())
                    pending[key] = dict(zip(("chain", "wallet", "token", "spender"), key))
            elif r.get("event") == "residual_cleared":
                pending.pop((*identity, r["token"].lower(), r["spender"].lower()), None)
        return list(pending.values())

    def residual_unknown(self) -> bool:
        unknown = set()
        for r in self.records():
            identity = r.get("chain"), r.get("wallet")
            if r.get("event") == "residual_pending" and r.get("unknown"):
                unknown.add(identity)
            elif r.get("event") == "residual_recovered":
                unknown.discard(identity)
        return bool(unknown)

    def gross_spent_today(self) -> float:
        """Gross spend booked on today (UTC): a confirmed tx counts on the day of its block (the `mined` record's
        `day`, the same day its returns are booked on - C41 review B); a broadcast with no `mined` record yet (in
        flight, receipt timeout, unknown outcome) is reserved on whatever day it is now, until it confirms. Records
        written before broadcasts carried a `bid` count on their broadcast day."""
        day = _iso(self.clock())[:10]
        recs = self.records()
        mined = {r["bid"]: r for r in recs if r.get("event") == "mined" and r.get("bid")}
        tot = 0.0
        for r in recs:
            if r.get("event") != "broadcast":
                continue
            b = r.get("bid")
            if b is None:
                d = r.get("iso", "")[:10]
            elif b in mined:
                d = mined[b].get("day") or mined[b].get("iso", "")[:10]
            else:
                d = day
            if d == day:
                tot += float(r.get("spend_usd") or 0)
        return tot

    @staticmethod
    def booking_days(recs: list[dict]) -> dict[str, str]:
        """tx hash -> the one UTC day its spend AND its returns are booked on. A tx with a `bid`: the day of its block
        (`mined.day`; not yet mined -> absent: nothing of it can be returned yet). A legacy tx (records written before
        broadcasts carried a `bid`): the day of its broadcast - the `broadcast` record just before its `sent` record
        (the signer writes one, then the other, for each tx), falling back to the `sent` record's own day - and never
        the receipt day, so a broadcast before 00:00Z mined after it cannot spend on one day and return on the next
        (C41 review B, round 3)."""
        mined = {r["bid"]: r for r in recs if r.get("event") == "mined" and r.get("bid")}
        out, last_bc = {}, None
        for r in recs:
            ev = r.get("event")
            if ev == "broadcast":
                last_bc = r
                if r.get("tx_hash") and not r.get("bid"):         # a legacy signer that knew the hash up front
                    out.setdefault(r["tx_hash"], r.get("iso", "")[:10])
            elif ev == "sent" and r.get("tx_hash"):
                b = r.get("bid")
                if b:
                    m = mined.get(b)
                    if m is not None:
                        out[r["tx_hash"]] = m.get("day") or m.get("iso", "")[:10]
                elif r["tx_hash"] not in out:
                    bc = last_bc if last_bc is not None and last_bc.get("desc") == r.get("desc") \
                        and not last_bc.get("bid") else None
                    out[r["tx_hash"]] = (bc or r).get("iso", "")[:10]
                last_bc = None
        for r in recs:                                     # a late `mined` record whose `sent` is missing
            b, h = r.get("bid"), r.get("tx_hash")
            if r.get("event") == "mined" and b and h and h not in out:
                out[h] = r.get("day") or r.get("iso", "")[:10]
        return out

    def in_flight(self) -> list[dict]:
        """Broadcast records (with a `bid`) that no `mined` record has resolved yet."""
        recs = self.records()
        mined = {r.get("bid") for r in recs if r.get("event") == "mined"}
        return [r for r in recs if r.get("event") == "broadcast" and r.get("bid") and r["bid"] not in mined]

    def broadcasts(self) -> list[dict]:
        """Bind old pre-bid broadcasts to their adjacent sent record without changing cap booking arithmetic."""
        recs, out, last = self.records(), [], None
        hashes = {r["bid"]: r["tx_hash"] for r in recs if r.get("event") == "sent" and r.get("bid")}
        for i, r in enumerate(recs):
            if r.get("event") == "broadcast":
                last = {**r, "bid": r.get("bid") or f"legacy_{i}"}
                last["tx_hash"] = hashes.get(r.get("bid")) or r.get("tx_hash")
                out.append(last)
            elif r.get("event") == "sent" and not r.get("bid") and last is not None:
                if last.get("desc") == r.get("desc"):
                    last["tx_hash"] = r.get("tx_hash")
                last = None
        return out

    def recovery_in_flight(self, *, require_bound: bool = False) -> list[dict]:
        """Old mined rows remain valid accounting, but cannot clear an unknown-outcome quarantine.

        On manual recovery ALL unbound old receipts must be read again. With no unknown/pending work, historical
        settled ledgers retain their normal startup behavior (no synthetic pause just for upgrading).
        """
        recs = self.records()
        bids = {r.get("bid") for r in recs if r.get("event") == "mined" and r.get("bid")}
        hashes = {r.get("tx_hash") for r in recs if r.get("event") == "mined" and r.get("tx_hash")}
        proof = {r.get("bid"): r for r in recs if r.get("event") == "receipt_bound"}
        require_bound = require_bound or self.residual_unknown()
        out = []
        for b in self.broadcasts():
            if not b.get("chain") and b["bid"].startswith("legacy_"):
                continue
            p = proof.get(b["bid"], {})
            bound = False
            if p.get("version") == 1 and p.get("chain") == b.get("chain"):
                try:
                    nums = {k: p[k] for k in ("status", "block", "gas_used", "gas_price")}
                    if any(type(v) is not int for v in nums.values()):
                        raise ValueError("invalid binding quantities")
                    bound_receipt({"transactionHash": p.get("tx_hash"), "from": p.get("wallet"), "to": p.get("to"),
                                   "status": hex(nums["status"]), "blockNumber": hex(nums["block"]),
                                   "gasUsed": hex(nums["gas_used"]), "effectiveGasPrice": hex(nums["gas_price"])},
                                  b.get("tx_hash"), b.get("wallet") or p.get("wallet"), b.get("to"), b.get("gas_limit"))
                    bound = True
                except (ValueError, TypeError, AttributeError, KeyError):
                    pass
            mined = b["bid"] in bids or (b["bid"].startswith("legacy_") and b.get("tx_hash") in hashes)
            if not mined or (require_bound and not bound):
                out.append(b)
        return out

    def returned_today(self) -> float:
        """USD our own mined txs of today handed back to the wallet (one `returned` record per tx hash), booked on the
        tx's booking day (`booking_days`: its block day; a legacy tx's broadcast day) - the day its spend is booked on -
        also for a record written later by Sender.reconcile_returns."""
        day = _iso(self.clock())[:10]
        recs = self.records()
        days = self.booking_days(recs)
        latest: dict[str, float] = {}
        for r in recs:
            # the tx's booking day, not the record's: a legacy record may carry its receipt day (C41 review B round 3);
            # a return whose tx is not on record as sent is credited nothing. Per tx the LATEST record counts: a
            # re-check of an unverified one (reconcile_returns) supersedes it, under the same verification rule
            if r.get("event") == "returned" and days.get(r.get("tx_hash")) == day:
                latest[r["tx_hash"]] = max(0.0, float(r.get("returned_usd") or 0))
        return sum(latest.values())

    def spent_today(self) -> float:
        """The daily cap counter: net new capital deployed today = gross spend - returns (may be < 0 after an exit)."""
        return self.gross_spent_today() - self.returned_today()

    def check(self, spend_usd: float, approve_usd: float = 0.0) -> None:
        c = self.caps
        if spend_usd > c.per_tx_usd + 1e-9:
            raise CapExceeded(f"tx spend ${spend_usd:.2f} > per-tx cap ${c.per_tx_usd:.2f}")
        if approve_usd > c.per_tx_usd + 1e-9:
            raise CapExceeded(f"approval worth ${approve_usd:.2f} > per-tx cap ${c.per_tx_usd:.2f}")
        today = self.spent_today()
        if today + spend_usd > c.per_day_usd + 1e-9:
            raise CapExceeded(f"daily spend ${today:.2f} + ${spend_usd:.2f} > daily cap ${c.per_day_usd:.2f}")


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------------------- spend valuation
UsdFn = Callable[[str, str], "float | None"]      # (chain, token) -> USD per RAW unit, None if unknown


def call_spend_usd(call: Call, usd: UsdFn, chain: str, native_usd_per_wei: float | None) -> tuple[float, float, str]:
    """-> (spend_usd, approve_usd, kind). Raises SendRefused for unknown calls or unpriceable tokens."""
    try:
        d = encode.decode_calldata(call.data)
    except ValueError as e:
        raise SendRefused(f"cannot decode call to {call.to}: {e}") from None

    def px(token: str) -> float:
        p = usd(chain, token)
        if p is None:
            raise SendRefused(f"no USD price for token {token} on {chain}")
        return p
    value_usd = 0.0
    if call.value:
        if native_usd_per_wei is None:
            raise SendRefused("no native USD price for a call with value")
        value_usd = call.value * native_usd_per_wei
    k, a = d.kind, d.args
    if k == "approve":
        return value_usd, a["amount"] * px(call.to), k
    if k == "mint":
        return value_usd + a["amount0_desired"] * px(a["token0"]) + a["amount1_desired"] * px(a["token1"]), 0.0, k
    if k == "swap":
        return value_usd + a["amount_in"] * px(a["token_in"]), 0.0, k
    if k in ZERO_SPEND_KINDS:
        return value_usd, 0.0, k
    if k == "multicall":
        tot = value_usd
        for inner in a["data"]:
            s, _, _ = call_spend_usd(Call(call.to, inner), usd, chain, native_usd_per_wei)
            tot += s
        return tot, 0.0, k
    raise SendRefused(f"call kind {k!r} is not sendable")


RETURNING_KINDS = {"collect", "swap"}            # calls that hand principal back to the wallet in their receipt


def _returning(call: Call) -> bool:
    try:
        d = encode.decode_calldata(call.data)
    except ValueError:
        return False
    if d.kind == "multicall":
        return any(encode.kind_of(x) in RETURNING_KINDS for x in d.args["data"])
    return d.kind in RETURNING_KINDS


def plan_stages(plan: TxPlan) -> list[tuple[int, int]]:
    """[a, b) call ranges of a plan, cut after every call that returns principal (collect, swap, a multicall holding
    one): exit proceeds are verified before the calls that redeploy them are cap-checked (C41 review C)."""
    out, a = [], 0
    for i, c in enumerate(plan.calls):
        if _returning(c):
            out.append((a, i + 1))
            a = i + 1
    if a < len(plan.calls):
        out.append((a, len(plan.calls)))
    return out


def min_returns_usd(plan: TxPlan, a: int, b: int, usd: UsdFn, chain: str) -> float:
    """Lower bound of what calls a..b-1 return, as enforced on chain: a swap's amountOutMinimum, and for a collect the
    decrease minimums the plan declares (`expected.decrease` with its token0 / token1). Anything else, or an
    unpriceable token: 0 (conservative)."""
    tot = 0.0
    dec = plan.expected.get("decrease") or {}
    for i in range(a, b):
        try:
            d = encode.decode_calldata(plan.calls[i].data)
        except ValueError:
            continue
        if d.kind == "swap":
            p = usd(chain, d.args["token_out"])
            tot += d.args["amount_out_min"] * p if p else 0.0
        elif d.kind == "collect" and dec.get("token0") and dec.get("token1"):
            for t, k in ((dec["token0"], "amount0_min"), (dec["token1"], "amount1_min")):
                p = usd(chain, t)
                tot += int(dec.get(k) or 0) * p if p else 0.0
    return tot


def receipt_returns(rc: dict, wallet: str, usd: UsdFn, chain: str) -> tuple[float, list[dict], list[str]]:
    """ERC20 Transfer logs of a receipt whose recipient is `wallet` (and whose sender is not): -> (USD value, the
    transfers, unpriceable token addresses). ERC721 transfers (4 topics, e.g. the NPM's NFT) are not value."""
    w = wallet.lower()
    tot, out, unpriced = 0.0, [], []
    for lg in rc.get("logs") or []:
        t = lg.get("topics") or []
        if len(t) != 3 or t[0].lower() != abi.T_ERC20_TRANSFER:
            continue
        frm, to = "0x" + t[1][-40:].lower(), "0x" + t[2][-40:].lower()
        if to != w or frm == w:
            continue
        token, amount = lg["address"].lower(), int(lg.get("data") or "0x0", 16)
        p = usd(chain, token)
        if p is None:
            unpriced.append(token)
            continue
        tot += amount * p
        out.append({"token": token, "from": frm, "amount": str(amount), "usd": round(amount * p, 6)})
    return tot, out, unpriced


def receipt_flows(rc: dict, wallet: str) -> dict[str, list[int]]:
    """Per token, raw [into the wallet, out of the wallet] summed over the receipt's ERC20 Transfer logs (3 topics)."""
    w = wallet.lower()
    out: dict[str, list[int]] = {}
    for lg in rc.get("logs") or []:
        t = lg.get("topics") or []
        if len(t) != 3 or t[0].lower() != abi.T_ERC20_TRANSFER:
            continue
        frm, to = "0x" + t[1][-40:].lower(), "0x" + t[2][-40:].lower()
        if (frm == w) == (to == w):
            continue
        f = out.setdefault(lg["address"].lower(), [0, 0])
        f[0 if to == w else 1] += int(lg.get("data") or "0x0", 16)
    return out


def verified_returns(rpc, rc: dict, wallet: str, usd: UsdFn, chain: str,
                     *, allocated: dict[str, int] | None = None) -> dict:
    """E2 scheme C: min(logged in, remaining block increase, latest wallet balance).

    The receipt's blockHash must match the canonical header at blockNumber. Both historical balance reads use
    EIP-1898 hashes (receipt block and its header's parentHash), on the node or archive without numeric fallback.
    Latest balances come only from the primary node. `allocated` is the durable raw-token allocation to OTHER
    own receipts in that block; subtract it from min(positive delta, latest) before granting this receipt credit.
    Unreadable/unsupported reads credit 0. This still trusts a single RPC's numbers: hashes bind identity, not
    numerical truth; the latest cap limits false historical values to the wallet's currently reported holdings.
    """
    logged, tr, unpriced = receipt_returns(rc, wallet, usd, chain)
    flows = receipt_flows(rc, wallet)
    blk = int(rc.get("blockNumber") or "0x0", 16)
    credited, unverified, short, archived = 0.0, [], [], []
    allocations = []
    tokens = sorted({x["token"] for x in tr})
    block_hash, parent_hash = rc.get("blockHash"), None
    if tokens:
        try:
            if blk <= 0 or not isinstance(block_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", block_hash):
                raise RpcError("receipt has no block identity")
            block_hash = block_hash.lower()
            header = rpc.call("eth_getBlockByNumber", [hex(blk), False])
            if (header["hash"].lower() != block_hash or int(header["number"], 16) != blk
                    or not re.fullmatch(r"0x[0-9a-fA-F]{64}", header["parentHash"])):
                raise RpcError("receipt/header block identity mismatch")
            parent_hash = header["parentHash"].lower()
        except Exception:  # noqa: BLE001 - no authenticated block identity means no credit
            return {"returned_usd": 0.0, "logged_usd": logged, "transfers": tr, "unpriced": unpriced,
                    "unverified": tokens, "short": [], "archive": [], "allocations": [],
                    "block": blk, "block_hash": None, "parent_hash": None}
    arch = getattr(rpc, "eth_call_archive", None)
    for token in tokens:
        din = flows.get(token, [0, 0])[0]
        sel = abi.enc_call("balanceOf", ["address"], [wallet])
        try:
            current = {"blockHash": block_hash, "requireCanonical": True}
            parent = {"blockHash": parent_hash, "requireCanonical": True}
            try:
                delta = abi.dec_uint(rpc.eth_call(token, sel, current)) - abi.dec_uint(rpc.eth_call(token, sel, parent))
            except Exception:  # noqa: BLE001 - pruned on the node: the archive endpoint, if any
                if arch is None:
                    raise
                delta = abi.dec_uint(arch(token, sel, current)) - abi.dec_uint(arch(token, sel, parent))
                archived.append(token)
            latest = abi.dec_uint(rpc.eth_call(token, sel, "latest"))
        except Exception:  # noqa: BLE001 - unreadable history OR latest = unverified = 0
            unverified.append(token)
            continue
        used = (allocated or {}).get(token, 0)
        ok = min(din, max(0, min(max(0, delta), latest) - used))
        if ok < din:
            short.append({"token": token, "logged": str(din), "verified": str(ok)})
        credited += ok * usd(chain, token)
        allocations.append({"token": token, "amount": str(ok), "block_delta": str(max(0, delta)),
                            "latest_balance": str(latest), "already_allocated": str(used)})
    return {"returned_usd": credited, "logged_usd": logged, "transfers": tr, "unpriced": unpriced,
            "unverified": unverified, "short": short, "archive": archived, "allocations": allocations,
            "block": blk, "block_hash": block_hash, "parent_hash": parent_hash}


def exact_approval_violations(plan: TxPlan) -> list[str]:
    """Owner hard rule: approvals exact and declared. Every approve in the plan must be < 2**128 and either 0 or
    equal to a declared plan.expected['approvals'] entry (token, spender, amount); declared ones must all be present."""
    out: list[str] = []
    want = sorted((w["token"].lower(), w["spender"].lower(), int(w["amount"]))
                  for w in plan.expected.get("approvals") or [])
    have = []
    for i, c in enumerate(plan.calls):
        try:
            d = encode.decode_calldata(c.data)
        except ValueError:
            continue
        if d.kind != "approve":
            continue
        amt = d.args["amount"]
        if amt >= MAX_EXACT_APPROVAL:
            out.append(f"call {i}: unlimited approval ({amt}) is forbidden")
        if amt:
            have.append((c.to.lower(), d.args["spender"], amt))
    if sorted(have) != want:
        out.append(f"approvals in calls {sorted(have)} != declared exact approvals {want}")
    return out


# ----------------------------------------------------------------------------- broadcasters (who signs)
class LocalKeyBroadcaster:
    """Signs locally (key from exec.keystore, in memory only) and broadcasts with eth_sendRawTransaction."""

    def __init__(self, key: PrivateKey):
        self.key = key
        self.address = address_of(key)

    def broadcast(self, rpc: Rpc, chain_id: int, call: Call, gas: int, gas_price: int, pre_audit) -> str:
        nonce = int(rpc.call("eth_getTransactionCount", [self.address, "pending"]), 16)
        st = sign_legacy(self.key, nonce=nonce, gas_price=gas_price, gas=gas, to=call.to, value=call.value,
                         data=call.data, chain_id=chain_id)
        pre_audit({"tx_hash": st.hash, "nonce": nonce})              # hash on record BEFORE it leaves the machine
        try:
            rpc.call("eth_sendRawTransaction", [st.raw])
        except RpcError as e:                                          # retried POST may report "already known"
            if rpc.call("eth_getTransactionReceipt", [st.hash]) is None and "known" not in str(e).lower():
                raise SendFailed(f"broadcast error for {st.hash}: {str(e)[:200]}") from None
        return st.hash


class OnchainosBroadcaster:
    """External CLI Wallet (onchainos CLI) as signer: `onchainos wallet contract-call` with our exact calldata and gas
    limit. The CLI holds the key; lpbot's guard (pause / exact approvals / caps / per-tx preflight / audit / zero
    residual) runs before it exactly as for the local key. A response without a tx hash (e.g. a "confirming" prompt
    that would need --force) is never auto-confirmed: it fails closed."""

    def __init__(self, address: str, chain_arg: str, run=None, binary: str = "onchainos", mev_protection: bool = False):
        import subprocess
        self.address, self.chain_arg, self.binary = address.lower(), chain_arg, binary
        self.run = run or subprocess.run
        self.mev = mev_protection

    def broadcast(self, rpc: Rpc, chain_id: int, call: Call, gas: int, gas_price: int, pre_audit) -> str:
        if gas_price <= 0:
            raise SendRefused("gas price unknown")
        cmd = [self.binary, "wallet", "contract-call", "--chain", self.chain_arg, "--to", call.to, "--from", self.address,
               "--amt", str(call.value), "--input-data", call.data, "--gas-limit", str(gas),
               "--biz-type", "defi", "--strategy", "lpbot"]
        if self.mev:
            cmd.append("--mev-protection")
        pre_audit({"tx_hash": None, "via": "onchainos"})
        r = self.run(cmd, capture_output=True, text=True, timeout=120)
        h = parse_tx_hash(r.stdout)
        if r.returncode != 0 or h is None:
            raise SendFailed(f"onchainos contract-call returned no tx hash (rc {r.returncode}): "
                             f"{(r.stdout or '')[-300:]} {(r.stderr or '')[-200:]}")
        return h


class ImpersonatedBroadcaster:
    """REHEARSAL ONLY: sends as `address` on a LOCAL anvil fork via anvil_impersonateAccount (no key involved), so
    the exact live round trip can be replayed against the funded wallet's real balances before firing. Refuses to
    run against anything that is not an anvil node on localhost."""

    def __init__(self, address: str):
        self.address = address.lower()

    def broadcast(self, rpc: Rpc, chain_id: int, call: Call, gas: int, gas_price: int, pre_audit) -> str:
        url = rpc.cfg.public_rpc
        if not url.startswith(("http://127.0.0.1", "http://localhost")) or "anvil" not in str(
                rpc.call("web3_clientVersion", [])).lower():
            raise SendRefused("impersonation is only allowed on a local anvil fork")
        rpc.call("anvil_impersonateAccount", [self.address])
        pre_audit({"tx_hash": None, "via": "anvil-impersonation"})
        tx = {"from": self.address, "to": call.to, "data": call.data, "value": hex(call.value), "gas": hex(gas),
              "gasPrice": hex(gas_price)}
        return rpc.call("eth_sendTransaction", [tx]).lower()


def parse_tx_hash(out: str) -> str | None:
    """First 32-byte hex value under a hash-like key in the CLI's JSON output (any nesting); else None."""
    import re
    try:
        data = json.loads(out)
    except Exception:  # noqa: BLE001
        return None
    stack = [data]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            for k, v in x.items():
                if isinstance(v, str) and re.fullmatch(r"0x[0-9a-fA-F]{64}", v) and "hash" in k.lower():
                    return v.lower()
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(x, list):
            stack.extend(x)
    return None


# ----------------------------------------------------------------------------- sender
class Sender:
    def __init__(self, rpc: Rpc, chain: str, signer, guard: SendGuard, usd: UsdFn, *, armed: bool = False,
                 sleep: Callable[[float], None] = time.sleep, poll_s: float = 1.0):
        """`signer`: a LocalKeyBroadcaster / OnchainosBroadcaster, or a coincurve PrivateKey (-> local)."""
        if not armed:
            raise SendRefused("Sender not armed (explicit --armed required)")
        if isinstance(signer, PrivateKey):
            signer = LocalKeyBroadcaster(signer)
        self.rpc, self.chain, self.signer, self.guard, self.usd = rpc, chain, signer, guard, usd
        self.wallet = signer.address.lower()
        self.sleep, self.poll_s = sleep, poll_s
        cid = int(rpc.call("eth_chainId", []), 16)
        if cid != CHAIN_IDS[chain]:
            raise SendRefused(f"chain id {cid} != expected {CHAIN_IDS[chain]} for {chain}")
        self.chain_id = cid
        self._state_unknown = False
        self._recovery_settled = False

    # -- reads
    def native_usd_per_wei(self) -> float | None:
        from lpbot.config import load
        wn = load("chains")[self.chain]["wrapped_native"]
        return self.usd(self.chain, wn)                      # WBNB / WETH are 18-dec wrappers of the native coin

    def allowance(self, token: str, spender: str) -> int:
        from eth_abi import encode as abi_encode
        data = "0xdd62ed3e" + abi_encode(["address", "address"], [self.wallet, spender]).hex()
        return abi.dec_uint(self.rpc.eth_call(token, data))

    def receipt(self, h: str) -> dict | None:
        return self.rpc.call("eth_getTransactionReceipt", [h])

    def _record_receipt_bound(self, h: str, bid: str, to: str, values: dict) -> None:
        """A separate nonce-recovery permission; ordinary E2 accounting rows cannot create it."""
        self.guard.audit({"event": "receipt_bound", "version": 1, **self._identity(), "bid": bid,
                          "tx_hash": h.lower(), "to": to.lower(), **values})

    def _identity(self) -> dict:
        return {"chain": self.chain, "wallet": self.wallet}

    def _recorded_pairs(self) -> set[tuple[str, str]]:
        pairs = set()
        for r in self.guard.records():
            if r.get("chain") != self.chain or r.get("wallet", "").lower() != self.wallet:
                continue
            if r.get("event") in ("allowance_scope", "residual_pending"):
                pairs.update((p["token"].lower(), p["spender"].lower()) for p in r.get("pairs") or [])
            elif r.get("event") in ("residual", "residual_cleared"):
                pairs.add((r["token"].lower(), r["spender"].lower()))
            elif r.get("event") == "broadcast" and r.get("kind") == "approve" and r.get("spender"):
                pairs.add((r["to"].lower(), r["spender"].lower()))
        return pairs

    def _adopt_legacy_approvals(self) -> None:
        """Pre-E1 audit did not record spenders/wallets. Recover them from bound own Approval receipts once.

        No transaction/calldata lookup or guessed router allowlist is needed. A successful approval without a
        readable Approval event cannot authorize a revoke; recovery stays paused for operator investigation.
        """
        recs = self.guard.records()
        adopted = {r.get("tx_hash") for r in recs if r.get("event") == "legacy_approval_adopted"
                   and r.get("chain") == self.chain and r.get("wallet") == self.wallet}
        topic = "0x8c5be1e5ebec7d5bd14f71427d1e84f3dd0314c0f7b2291e5b200ac8c7c3b925"
        for b in self.guard.broadcasts():
            if b.get("chain") != self.chain or b.get("kind") != "approve" or b.get("wallet"):
                continue
            h = b.get("tx_hash")
            if h in adopted:
                continue
            try:
                rc = self.receipt(h) if h else None
                bound_receipt(rc, h, self.wallet, b["to"], b.get("gas_limit"))
                pairs = set()
                for log in rc.get("logs") or []:
                    topics = log.get("topics") or []
                    if (log.get("address", "").lower() == b["to"].lower() and len(topics) == 3
                            and topics[0].lower() == topic and len(topics[1]) == len(topics[2]) == 66
                            and ("0x" + topics[1][-40:]).lower() == self.wallet):
                        spender = ("0x" + topics[2][-40:]).lower()
                        if not re.fullmatch(r"0x[0-9a-f]{40}", spender):
                            raise ValueError("invalid spender")
                        pairs.add((b["to"].lower(), spender))
                if int(rc["status"], 16) == 1 and not pairs:
                    raise ValueError("successful legacy approval has no Approval evidence")
            except Exception:  # noqa: BLE001 - old metadata is not permission to guess an approval target
                self.mark_residual_pending("recovery_unsettled")
                self._residual_pause("state_unknown")
                raise SendPaused("legacy approval evidence unavailable; no revoke sent") from None
            self.guard.audit({"event": "allowance_scope", **self._identity(),
                              "pairs": [{"token": t, "spender": s} for t, s in sorted(pairs)]})
            self.guard.audit({"event": "legacy_approval_adopted", **self._identity(), "tx_hash": h})

    def mark_residual_pending(self, reason: str, pairs=None) -> None:
        """Unknown outcome: durable structured evidence and an operator alert, never a second transaction.

        Only fixed reason codes enter the alert. Neither the RPC exception nor old pause/inflight text is copied.
        """
        allowed = {"broadcast_unknown", "receipt_unknown", "follower_inflight_unknown", "recovery_unsettled",
                   "cleanup_failed", "plan_interrupted"}
        reason = reason if reason in allowed else "plan_interrupted"
        pairs = self._recorded_pairs() if pairs is None else set(pairs)
        body = {**self._identity(), "pairs": [{"token": t, "spender": s} for t, s in sorted(pairs)],
                "reason": reason, "unknown": reason != "cleanup_failed"}
        # A stopped follower may check the same marker every loop: persist/alert once per unchanged condition.
        last = next((r for r in reversed(self.guard.records()) if r.get("event") == "residual_pending"
                     and r.get("chain") == self.chain and r.get("wallet") == self.wallet), None)
        if last and all(last.get(k) == v for k, v in body.items()) and self.guard.residual_unknown():
            return
        self.guard.audit({"event": "residual_pending", **body})
        alert = {"ts": int(self.guard.clock()), "kind": "residual_pending", **body,
                 "recovery": "send-revoke --state DIR --note TEXT"}
        with open(self.guard.dir / "live_alerts.log", "a") as f:
            f.write(json.dumps(alert) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _residual_pause(self, status: str) -> None:
        """Keep the original pause cause and make the cleanup result visible to the operator."""
        prev = self.guard.paused() or f"{_iso(self.guard.clock())} plan failed\n"
        prev = re.sub(r"\s*residuals=(?:cleared|still_pending|state_unknown)", "", prev).strip()
        temp = self.guard.dir / (PAUSE_FILE + ".tmp")
        with open(temp, "w") as f:
            f.write(f"{prev} residuals={status}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, self.guard.pause_path)
        self.guard.audit({"event": "residual_status", **self._identity(), "status": status})

    def _settle_for_revoke(self, settled: dict[str, str] | None = None) -> None:
        """Resolve every known broadcast before taking a new nonce. A missing hash needs explicit operator input.

        Unlike ordinary return reconciliation this path requires a bound, mined receipt. It also handles a crash
        between the pre-broadcast audit and `sent`. It never infers settlement from a timeout or a nonce change.
        """
        recs = self.guard.records()
        hashes = {r["bid"]: r["tx_hash"] for r in recs if r.get("event") == "sent" and r.get("bid")}
        owners = {b["tx_hash"].lower(): b["bid"] for b in self.guard.broadcasts() if b.get("tx_hash")}
        mined_bids = {r.get("bid") for r in recs if r.get("event") == "mined" and r.get("bid")}
        mined_hashes = {r.get("tx_hash") for r in recs if r.get("event") == "mined" and r.get("tx_hash")}
        for b in self.guard.recovery_in_flight(require_bound=True):
            if b.get("chain") != self.chain or b.get("wallet", self.wallet).lower() != self.wallet:
                raise SendPaused("another chain/wallet has an unresolved broadcast")
            h = hashes.get(b["bid"]) or b.get("tx_hash") or (settled or {}).get(b["bid"])
            try:
                if not isinstance(h, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", h):
                    raise ValueError("transaction hash required")
                if owners.get(h.lower(), b["bid"]) != b["bid"]:
                    raise ValueError("receipt already belongs to another broadcast")
                rc = self.receipt(h)
                values = bound_receipt(rc, h, self.wallet, b["to"], b.get("gas_limit"))
                nu = self.native_usd_per_wei()
                if nu is None:
                    raise ValueError("gas evidence missing")
            except Exception:  # noqa: BLE001 - lack of settlement evidence is never permission to send
                self.mark_residual_pending("recovery_unsettled")
                self._residual_pause("state_unknown")
                raise SendPaused("in-flight transaction is not confirmed settled; no revoke sent") from None
            already_mined = b["bid"] in mined_bids or (b["bid"].startswith("legacy_") and h in mined_hashes)
            if not already_mined:
                if not hashes.get(b["bid"]):
                    self.guard.audit({"event": "sent", "tx_hash": h.lower(), "bid": b["bid"],
                                      "desc": b.get("desc"), "late": True})
                self.guard.audit({"event": "mined", "tx_hash": h.lower(), "bid": b["bid"],
                                  "status": values["status"], "block": values["block"],
                                  "gas_used": values["gas_used"],
                                  "gas_usd": round(values["gas_used"] * values["gas_price"] * nu, 6), "late": True,
                                  **self._block_day(values["block"])})
            self._record_receipt_bound(h, b["bid"], b["to"], values)
            owners[h.lower()] = b["bid"]
        self._state_unknown = False

    def revoke_pending(self, note: str, settled: dict[str, str] | None = None) -> list[dict]:
        """Human recovery: confirm settlement, read/revoke only recorded pairs, retain the pause."""
        if not note.strip():
            raise ValueError("recovery needs an investigation note")
        self.guard.pause("operator residual recovery")
        self.guard.audit({"event": "residual_recovery", **self._identity(), "note": note})
        self._settle_for_revoke(settled)
        self._adopt_legacy_approvals()
        self._recovery_settled = True
        try:
            done = self.reset_residuals(self._recorded_pairs(), "operator recovery")
        finally:
            self._recovery_settled = False
        self.guard.audit({"event": "residual_recovered", **self._identity()})
        self._residual_pause("cleared")
        return done

    def resume(self, note: str, settled: dict[str, str] | None = None) -> list[dict]:
        done = self.revoke_pending(note, settled)
        self.guard.resume(note)
        return done

    # -- one call
    def send_call(self, call: Call, expected: dict, desc: str, plan_approvals: set[tuple[str, str, int]]) -> dict:
        return self._send_call(call, expected, desc, plan_approvals)

    def revoke_call(self, call: Call, allowed_pairs: set[tuple[str, str]], desc: str = "reset allowance") -> dict:
        """The only pause/cap exception: exact approve(spender, 0) to a durable declared token/spender pair."""
        try:
            a = encode.decode_calldata(call.data)
            pair = (call.to.lower(), a.args["spender"])
            if (a.kind != "approve" or a.args["amount"] != 0 or call.value != 0
                    or call.data.lower() != encode.enc_approve(pair[1], 0).lower()
                    or pair not in allowed_pairs or pair not in self._recorded_pairs()):
                raise ValueError("not an authorized zero approval")
        except (ValueError, KeyError, TypeError):
            raise SendRefused("revoke-only requires a declared token/spender and exact approve(0)") from None
        if (self._state_unknown or self.guard.recovery_in_flight()
                or (self.guard.residual_unknown() and not self._recovery_settled)):
            raise SendPaused("state unknown: resolve all in-flight transactions before revoking")
        return self._send_call(call, {}, desc, set(), revoke=True)

    def _send_call(self, call: Call, expected: dict, desc: str, plan_approvals: set[tuple[str, str, int]],
                   *, revoke: bool = False) -> dict:
        g = self.guard
        p = g.paused()
        if p and not revoke:
            raise SendPaused(f"sending is paused: {p.strip()}")
        spend, appr_usd, kind = ((0.0, 0.0, "approve") if revoke else
                                call_spend_usd(call, self.usd, self.chain, self.native_usd_per_wei()))
        if kind == "approve":
            a = encode.decode_calldata(call.data).args
            if a["amount"] >= MAX_EXACT_APPROVAL:
                raise SendRefused("unlimited approval is forbidden")
            if a["amount"] and (call.to.lower(), a["spender"], a["amount"]) not in plan_approvals:
                raise SendRefused("approve amount is not a declared exact approval of the plan")
        sub = TxPlan(self.chain, (call,), desc, expected)
        pf = preflight(self.rpc, sub, self.wallet)
        if not pf.ok:
            g.audit({"event": "refused", "stage": "preflight", "desc": desc, "kind": kind, "reasons": list(pf.reasons)})
            raise SendRefused(f"preflight failed: {'; '.join(pf.reasons)}")
        tx = {"from": self.wallet, "to": call.to, "data": call.data, "value": hex(call.value)}
        try:
            est = int(self.rpc.call("eth_estimateGas", [tx]), 16)
        except RpcError as e:
            g.audit({"event": "refused", "stage": "estimate_gas", "desc": desc, "kind": kind, "error": str(e)[:300]})
            raise SendRefused(f"estimateGas failed: {e}") from None
        gas = int(est * self.guard.caps.gas_limit_mult) + 1
        gas_price = int(self.rpc.call("eth_gasPrice", []), 16)
        cap_gwei = self.guard.caps.max_gas_price_gwei.get(self.chain)
        if cap_gwei is not None and gas_price > cap_gwei * 1e9:
            raise SendRefused(f"gas price {gas_price / 1e9:.3f} gwei > cap {cap_gwei} gwei")
        nu = self.native_usd_per_wei()
        if nu is None:
            raise SendRefused("no native USD price: cannot bound the gas cost")
        gas_usd_max = gas * gas_price * nu
        total = spend + gas_usd_max
        try:
            if revoke:
                if gas <= 0 or gas_price <= 0 or not math.isfinite(gas_usd_max) or gas_usd_max < 0:
                    raise SendRefused("invalid revoke gas bound")
                if gas_usd_max > g.caps.per_tx_usd + 1e-9:
                    raise CapExceeded("revoke gas USD exceeds per-tx cap")
            else:
                g.check(total, appr_usd)
        except CapExceeded as e:
            g.audit({"event": "refused", "stage": "caps", "desc": desc, "kind": kind, "spend_usd": total,
                     "error": str(e)})
            raise
        base = {**self._identity(), "desc": desc, "kind": kind, "to": call.to.lower(), "gas_limit": gas,
                "gas_price": gas_price, "spend_usd": round(total, 6), "gas_usd_max": round(gas_usd_max, 6),
                "preflight_block": pf.block, "preflight": pf.outputs.get(kind), "bid": os.urandom(8).hex()}
        if kind == "approve":
            a = encode.decode_calldata(call.data).args
            base.update(spender=a["spender"], approval_amount=str(a["amount"]), revoke_only=revoke)
            if a["amount"]:
                g.audit({"event": "allowance_scope", **self._identity(),
                         "pairs": [{"token": call.to.lower(), "spender": a["spender"]}]})
        # the cap ledger counts the spend from here on, whatever happens next (on today until its block confirms)
        try:
            self._state_unknown = True
            h = self.signer.broadcast(self.rpc, self.chain_id, call, gas, gas_price,
                                      lambda extra: g.audit({"event": "broadcast", **base, **extra}))
        except Exception:  # noqa: BLE001 - subprocess/transport failures can also occur after bytes were sent
            g.pause("broadcast failed, state unknown")
            self.mark_residual_pending("broadcast_unknown")
            raise SendFailed("broadcast failed, state unknown") from None
        g.audit({"event": "sent", "tx_hash": h, "desc": desc, "bid": base["bid"]})
        rc = self._wait(h)
        if rc is None:
            g.pause(f"no receipt for {h} within {self.guard.caps.receipt_timeout_s:.0f}s")
            self.mark_residual_pending("receipt_unknown")
            raise SendFailed(f"no receipt for {h}")
        try:
            values = bound_receipt(rc, h, self.wallet, call.to, gas)
        except (ValueError, TypeError):
            g.pause("invalid receipt identity, status or gas; state unknown")
            self.mark_residual_pending("receipt_unknown")
            raise SendFailed("invalid receipt; state unknown") from None
        rec = {"event": "mined", "tx_hash": h, "bid": base["bid"], "status": values["status"],
               "block": values["block"], "gas_used": values["gas_used"],
               "gas_usd": round(values["gas_used"] * values["gas_price"] * nu, 6), **self._block_day(values["block"])}
        g.audit(rec)
        self._record_receipt_bound(h, base["bid"], call.to, values)
        self._state_unknown = False
        if rec["status"] != 1:
            g.pause(f"on-chain revert after a passing preflight: {h}")
            raise SendFailed(f"reverted on chain: {h}")
        self._book_returns(h, rc, rec["day"])
        return {**rec, "kind": kind, "receipt": rc}

    def _block_day(self, blk: int) -> dict:
        """The UTC day a tx's spend and returns are booked on: its block's timestamp (C41 review B). If the header
        cannot be read, the day the receipt was seen (never earlier than the block; spend and returns still share it)."""
        try:
            ts = int(self.rpc.call("eth_getBlockByNumber", [hex(blk), False])["timestamp"], 16)
            return {"block_ts": ts, "day": _iso(ts)[:10], "day_src": "block"}
        except Exception:  # noqa: BLE001
            return {"block_ts": None, "day": _iso(self.guard.clock())[:10], "day_src": "receipt_clock"}

    def _allocated_returns(self, h: str, rc: dict) -> dict[str, int]:
        """Durable raw-token credit already assigned to other own receipts in this block, across restarts.

        New records identify wallet/chain/blockHash. Legacy records lack that evidence: on the same recorded block
        number reserve their verified logged token amounts conservatively, rather than reuse a possible allocation.
        A recheck excludes only its own previous record, since the new returned record supersedes that one.
        """
        recs = self.guard.records()
        mined = {r["tx_hash"]: r for r in recs if r.get("event") == "mined" and r.get("tx_hash")}
        latest = {r["tx_hash"]: r for r in recs if r.get("event") == "returned" and r.get("tx_hash")}
        block = int(rc.get("blockNumber") or "0x0", 16)
        raw_hash = rc.get("blockHash")
        block_hash = raw_hash.lower() if isinstance(raw_hash, str) else ""
        allocated: dict[str, int] = {}
        for other, rec in latest.items():
            if other == h:
                continue
            if "allocations" in rec:
                if (rec.get("chain") != self.chain or rec.get("wallet") != self.wallet
                        or not block_hash or rec.get("block_hash") != block_hash):
                    continue
                amounts = {x["token"]: int(x["amount"]) for x in rec["allocations"]}
            else:
                if mined.get(other, {}).get("block") != block or float(rec.get("returned_usd") or 0) <= 0:
                    continue
                amounts = {}
                for transfer in rec.get("transfers") or []:
                    token = transfer["token"]
                    if token not in (rec.get("unverified") or []):
                        amounts[token] = amounts.get(token, 0) + int(transfer["amount"])
                for short in rec.get("short") or []:
                    token = short["token"]
                    if token in amounts:
                        amounts[token] = min(amounts[token], int(short["verified"]))
            for token, amount in amounts.items():
                allocated[token] = allocated.get(token, 0) + max(0, amount)
        return allocated

    def _book_returns(self, h: str, rc: dict, day: str, recheck: int = 0) -> None:
        allocated = self._allocated_returns(h, rc)
        try:
            v = verified_returns(self.rpc, rc, self.wallet, self.usd, self.chain, allocated=allocated)
        except Exception as error:  # noqa: BLE001 - RPC/receipt/price failures grant no new credit
            self.guard.audit({"event": "return_verification_failed", "tx_hash": h,
                              "error_class": type(error).__name__, "credited_usd": 0})
            v = {"returned_usd": 0.0, "logged_usd": 0.0, "transfers": [], "unpriced": [],
                 "unverified": ["receipt"], "short": [], "archive": [], "allocations": [],
                 "block": None, "block_hash": None, "parent_hash": None}
        self.guard.audit({"event": "returned", "tx_hash": h, "day": day, "returned_usd": round(v["returned_usd"], 6),
                          "logged_usd": round(v["logged_usd"], 6), "transfers": v["transfers"],
                          "unpriced": v["unpriced"], "unverified": v["unverified"], "short": v["short"],
                          "archive": v["archive"], "wallet": self.wallet, "chain": self.chain,
                          "block": v["block"], "block_hash": v["block_hash"], "parent_hash": v["parent_hash"],
                          "allocations": v["allocations"], **({"recheck": recheck} if recheck else {})})

    def resolve_in_flight(self) -> int:
        """In-flight reserve (C41 review B): a broadcast whose receipt never arrived (timeout -> paused) or was never
        recorded (crash) stays reserved on today's counter. When its hash is on record (`sent`) and the chain now has
        its receipt, write the `mined` record late (block day), so the spend moves to the day it really confirmed and its
        returns can be booked. Returns how many were resolved."""
        recs = self.guard.records()
        hashes = {r["bid"]: r["tx_hash"] for r in recs if r.get("event") == "sent" and r.get("bid") and r.get("tx_hash")}
        n = 0
        for b in self.guard.in_flight():
            h = hashes.get(b["bid"])
            if not h:
                continue
            try:
                rc = self.receipt(h)
            except Exception:  # noqa: BLE001 - still in flight
                continue
            if not rc or rc.get("blockNumber") is None:
                continue
            gas_used = int(rc["gasUsed"], 16)
            egp = int(rc.get("effectiveGasPrice") or hex(int(b.get("gas_price") or 0)), 16)
            nu = self.native_usd_per_wei() or 0.0
            self.guard.audit({"event": "mined", "tx_hash": h, "bid": b["bid"], "status": int(rc["status"], 16),
                              "block": int(rc["blockNumber"], 16), "gas_used": gas_used,
                              "gas_usd": round(gas_used * egp * nu, 6), "late": True,
                              **self._block_day(int(rc["blockNumber"], 16))})
            n += 1
        return n

    def reconcile_returns(self) -> int:
        """Book the returns of today's mined (status 1) txs that have no `returned` record yet - a crash between the
        receipt and the booking, a late-resolved in-flight tx, or txs mined before this accounting existed (the
        2026-10-19 00:50Z E11 exit). One receipt read per such tx; "today's" and the booked day are the tx's booking
        day (`SendGuard.booking_days`: its block day; a legacy tx's broadcast day). A booking left unverified (state
        pruned on the node) is re-checked at most RECHECKS times. Attempt/time are fsynced BEFORE reading receipts;
        missing receipts and RPC errors also consume an attempt, across restarts. Available receipts are allocated
        in block/transactionIndex order, with earlier durable allocations reserved. RPC failures add no credit and
        cannot escape into spent_today/execute (including exits). Local audit/storage failures still stop execution.
        Returns how many were booked."""
        try:
            self.resolve_in_flight()
        except OSError:
            raise
        except Exception as error:  # noqa: BLE001 - reconciliation RPC failures are not an execution gate
            self.guard.audit({"event": "return_reconcile_failed", "stage": "in_flight",
                              "error_class": type(error).__name__, "credited_usd": 0})
        recs = self.guard.records()
        day = _iso(self.guard.clock())[:10]
        days = self.guard.booking_days(recs)
        last: dict[str, dict] = {}
        attempts: dict[str, dict] = {}
        for r in recs:
            if r.get("event") == "returned" and r.get("tx_hash"):
                last[r["tx_hash"]] = r
            elif r.get("event") == "return_recheck_attempt" and r.get("tx_hash"):
                attempts[r["tx_hash"]] = r
        pending, done = [], set()
        for r in recs:
            h = r.get("tx_hash")
            if r.get("event") != "mined" or r.get("status") != 1 or not h or h in done or days.get(h) != day:
                continue
            prev = last.get(h)
            if prev is not None and not prev.get("unverified"):
                continue
            attempt = attempts.get(h, {})
            used = max(int(attempt.get("attempt") or 0), int(prev.get("recheck") or 0) + 1 if prev else 0)
            last_at = max(float(attempt.get("ts") or 0), float(prev.get("ts") or 0) if prev else 0)
            if used >= self.RECHECKS + 1 or (used and self.guard.clock() - last_at < self.RECHECK_EVERY_S):
                continue
            done.add(h)
            # audit() flushes + fsyncs before any receipt read, including a retry that may itself fail or crash.
            self.guard.audit({"event": "return_recheck_attempt", "tx_hash": h, "day": day, "attempt": used + 1})
            try:
                rc = self.receipt(h)
                if not rc or int(rc.get("status") or "0x0", 16) != 1:
                    raise RpcError("receipt missing or not successful")
                block = int(rc["blockNumber"], 16)
                index = int(rc.get("transactionIndex") or "0x0", 16)
                pending.append((block, index, h, rc, used))
            except Exception as error:  # noqa: BLE001 - preserve the previous safe ledger, grant no new credit
                self.guard.audit({"event": "return_recheck_failed", "tx_hash": h, "attempt": used + 1,
                                  "error_class": type(error).__name__, "credited_usd": 0})
        for _, _, h, rc, used in sorted(pending, key=lambda x: x[:3]):
            self._book_returns(h, rc, day, recheck=used)
        return len(pending)

    RECHECKS, RECHECK_EVERY_S = 3, 600.0      # re-verifications of an unverified booking, spaced (archive down)

    def spent_today(self) -> float:
        """The daily cap counter after booking any missing returns of today's txs (see SendGuard.spent_today)."""
        self.reconcile_returns()
        return self.guard.spent_today()

    def _wait(self, h: str) -> dict | None:
        """Receipt or None after the timeout. A failing receipt query is "not yet" (retried), never an escape: once a
        tx is broadcast the only exits are a receipt or a pause."""
        t_end = time.monotonic() + self.guard.caps.receipt_timeout_s
        while True:
            try:
                rc = self.receipt(h)
            except Exception as e:  # noqa: BLE001
                self.guard.audit({"event": "receipt_query_error", "tx_hash": h, "error": str(e)[:200]})
                rc = None
            if rc is not None:
                return rc
            if time.monotonic() > t_end:
                return None
            self.sleep(self.poll_s)

    # -- a plan
    def execute(self, plan: TxPlan) -> list[dict]:
        """All calls of `plan` in order (one tx each), then the zero-residual allowance check."""
        if plan.chain != self.chain:
            raise SendRefused(f"plan for {plan.chain} on a {self.chain} sender")
        if (plan.expected.get("wallet") or self.wallet).lower() != self.wallet.lower():
            raise SendRefused("plan was built for another wallet")
        bad = exact_approval_violations(plan)
        if bad:
            self.guard.audit({"event": "refused", "stage": "exact_approvals", "desc": plan.description, "reasons": bad})
            raise SendRefused("; ".join(bad))
        declared = {(w["token"].lower(), w["spender"].lower(), int(w["amount"]))
                    for w in plan.expected.get("approvals") or []}
        if self.guard.paused():
            raise SendPaused("sending is paused; use send-revoke / send-resume")
        if self.guard.recovery_in_flight() or self.guard.pending_residuals() or self.guard.residual_unknown():
            self.guard.pause("unfinished allowance scope requires operator recovery")
            self.mark_residual_pending("plan_interrupted")
            self._residual_pause("state_unknown")
            raise SendPaused("unfinished plan: operator residual recovery required")
        pairs = {(t, s) for t, s, _ in declared}
        audit_start = len(self.guard.records())
        self.guard.audit({"event": "allowance_scope", **self._identity(),
                          "pairs": [{"token": t, "spender": s} for t, s in sorted(pairs)]})
        out = []
        try:
            self.reconcile_returns()
            self.precheck_caps(plan)
            for a, b in plan_stages(plan):
                if a:
                    self.precheck_stage(plan, a, b)
                for i in range(a, b):
                    out.append(self.send_call(plan.calls[i], plan.expected, f"{plan.description} [{i}]", declared))
        except Exception:
            unknown = self._state_unknown or self.guard.in_flight() or self.guard.residual_unknown()
            broadcast = any(r.get("event") == "broadcast" for r in self.guard.records()[audit_start:])
            if (unknown or broadcast) and not self.guard.paused():
                self.guard.pause("plan failed before completion")
            if unknown:
                if not self.guard.residual_unknown():
                    self.mark_residual_pending("plan_interrupted", pairs)
                self._residual_pause("state_unknown")
            else:
                try:
                    self.reset_residuals(pairs, plan.description, pause_on_residual=True)
                except Exception:  # noqa: BLE001 - retain the original failure; cleanup has its own durable status
                    pass
            raise
        self.reset_residuals(pairs, plan.description)
        return out

    def precheck_caps(self, plan: TxPlan) -> None:
        """Whole plan against the caps BEFORE its first tx (gas excluded here; each tx re-checks with gas), so a plan
        whose later step would be refused never starts (no stranded approvals, no wasted gas). Per tx: the GROSS spend
        and any approval <= per_tx_usd. Daily: stage by stage (`plan_stages`), each earlier stage credited only the
        returns the chain guarantees (a swap's amountOutMinimum, the decrease minimums a collect pays out) - a lower
        bound of what `precheck_stage` will later see verified (C41 review C)."""
        nu = self.native_usd_per_wei()
        c = self.guard.caps
        for i, call in enumerate(plan.calls):
            spend, appr, _ = call_spend_usd(call, self.usd, self.chain, nu)
            e = None
            if spend > c.per_tx_usd + 1e-9:
                e = f"tx spend ${spend:.2f} > per-tx cap ${c.per_tx_usd:.2f}"
            elif appr > c.per_tx_usd + 1e-9:
                e = f"approval worth ${appr:.2f} > per-tx cap ${c.per_tx_usd:.2f}"
            if e:
                self.guard.audit({"event": "refused", "stage": "plan_caps", "desc": plan.description, "call": i,
                                  "error": e})
                raise CapExceeded(f"plan step {i}: {e}")
        run = self.guard.spent_today()
        for a, b in plan_stages(plan):
            gross = self._stage_gross(plan, a, b, nu)
            if run + gross > c.per_day_usd + 1e-9:
                e = (f"daily spend ${run:.2f} + plan ${gross:.2f} (calls {a}-{b - 1}) > daily cap ${c.per_day_usd:.2f}"
                     + (" after the guaranteed returns of the earlier calls" if a else ""))
                self.guard.audit({"event": "refused", "stage": "plan_caps", "desc": plan.description, "error": e})
                raise CapExceeded(e)
            run += gross - min_returns_usd(plan, a, b, self.usd, self.chain)

    def precheck_stage(self, plan: TxPlan, a: int, b: int) -> None:
        """Before calls a..b-1 of a plan whose earlier calls have been mined: their gross spend against today's
        counter, which now holds the VERIFIED returns of those calls (exit proceeds first, then the redeploy)."""
        gross = self._stage_gross(plan, a, b, self.native_usd_per_wei())
        today = self.guard.spent_today()
        if today + gross > self.guard.caps.per_day_usd + 1e-9:
            e = (f"daily spend ${today:.2f} (after the verified returns of calls 0-{a - 1}) + calls {a}-{b - 1} "
                 f"${gross:.2f} > daily cap ${self.guard.caps.per_day_usd:.2f}")
            self.guard.audit({"event": "refused", "stage": "plan_stage_caps", "desc": plan.description, "error": e})
            raise CapExceeded(e)

    def _stage_gross(self, plan: TxPlan, a: int, b: int, nu) -> float:
        return sum(call_spend_usd(plan.calls[i], self.usd, self.chain, nu)[0] for i in range(a, b))

    def reset_residuals(self, pairs: set[tuple[str, str]], desc: str, *, pause_on_residual: bool = False) -> list[dict]:
        """Read/revoke/read every declared pair, even while paused or out of daily capital allowance.

        A known failure on one token does not strand the others. An unknown send immediately stops all further sends.
        Failure cleanup pauses BEFORE any revoke; a zero-broadcast refusal with all-zero reads needs no pause.
        """
        done, failed = [], []
        for token, spender in sorted(pairs):
            try:
                left = self.allowance(token, spender)
                if left:
                    if pause_on_residual and not self.guard.paused():
                        self.guard.pause("plan failed with residual allowance")
                    self.guard.audit({"event": "residual", **self._identity(), "token": token,
                                      "spender": spender, "allowance": str(left)})
                    done.append(self.revoke_call(Call(token, encode.enc_approve(spender, 0)), pairs,
                                                 f"{desc} reset allowance"))
                if self.allowance(token, spender) != 0:
                    raise SendFailed("residual allowance survives reset")
                self.guard.audit({"event": "residual_cleared", **self._identity(),
                                  "token": token, "spender": spender})
            except Exception:  # noqa: BLE001 - preserve pending pairs even if allowance reads/preflight fail
                failed.append((token, spender))
                self.guard.pause("residual allowance still pending")
                if self._state_unknown or self.guard.in_flight():
                    self.mark_residual_pending("receipt_unknown", pairs)
                    self._residual_pause("state_unknown")
                    raise SendFailed("residual state unknown; no further transactions") from None
        if failed:
            self.mark_residual_pending("cleanup_failed", failed)
            self._residual_pause("still_pending")
            raise SendFailed("residual allowance still pending")
        if self.guard.paused():
            self._residual_pause("cleared")
        return done
