"""The <= $10 real round trip (design spec): a complete ROTATION on chain with the dust wallet.

  open A  : swap part of the quote token to the ratio of a range around the price (approve + swap), mint (approves + mint)
  collect : collect A's fees
  exit A  : decrease + collect + burn + swap the risky leg back to the quote token
  open B  : same as open A on a DIFFERENT pool (the rotation)
Every transaction goes through `Sender` (pause / exact approvals / caps / per-tx preflight / audit / zero residual).
Pure orchestration: builds plans with exec.txbuild, reads chain state with eth_call; signs nothing itself.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from eth_abi import encode as abi_encode

from lpbot import v3math
from lpbot.chain import abi
from lpbot.exec import encode
from lpbot.exec.txbuild import (build_collect, build_exit, build_open, build_swap, exit_target_leg,
                                swap_size_to_target)
from lpbot.types import Action, Position, PoolMeta, RangeDecision

TRANSFER_T0 = abi.topic("Transfer(address,address,uint256)")


@dataclass
class Leg:
    pool: str
    token_id: int | None = None
    txs: list[dict] = field(default_factory=list)
    notes: dict = field(default_factory=dict)


def balance(rpc, token: str, wallet: str) -> int:
    return abi.dec_uint(rpc.eth_call(token, abi.enc_call("balanceOf", ["address"], [wallet])))


def price(rpc, meta: PoolMeta) -> tuple[int, int]:
    sp, tick, _ = abi.dec_slot0(rpc.eth_call(meta.address, abi.enc_call("slot0")))
    return sp, tick


def quoter_out(rpc, chains_cfg: dict, meta: PoolMeta, zfo: bool, amount_in: int) -> int:
    t_in, t_out = (meta.token0, meta.token1) if zfo else (meta.token1, meta.token0)
    q = chains_cfg[meta.chain]["quoter_v2"]
    ret = rpc.eth_call(q, abi.call_quote(t_in.address, t_out.address, amount_in, meta.fee))
    out = abi.dec_quote(True, ret, zfo, amount_in).amount_out
    if not out:
        raise RuntimeError("QuoterV2 returned no output")
    return out


def range_around(meta: PoolMeta, tick: int, width_pct: float) -> tuple[int, int]:
    import math
    w = max(meta.tick_spacing, int(math.log1p(width_pct) / math.log(1.0001)))
    s = meta.tick_spacing
    lo, hi = (tick - w) // s * s, -(-(tick + w) // s) * s
    if hi <= lo:
        hi = lo + s
    return max(lo, -(887272 // s) * s), min(hi, (887272 // s) * s)


def position(rpc, chains_cfg: dict, meta: PoolMeta, token_id: int) -> Position:
    npm = chains_cfg[meta.chain]["npm"]
    d = encode.dec_positions_return(rpc.eth_call(npm, encode.enc_positions(token_id)))
    return Position("roundtrip", f"{meta.chain}:{meta.address}", d["tick_lower"], d["tick_upper"], d["liquidity"], 0, 0,
                    0, 0, d["tokens_owed0"], d["tokens_owed1"], is_virtual=False, token_id=token_id)


def minted_token_id(receipt: dict, npm: str, wallet: str) -> int | None:
    zero = "0x" + "0" * 64
    for lg in receipt.get("logs") or []:
        t = lg.get("topics") or []
        if (lg.get("address", "").lower() == npm.lower() and len(t) == 4 and t[0] == TRANSFER_T0 and t[1] == zero
                and int(t[2], 16) == int(wallet, 16)):
            return int(t[3], 16)
    return None


class RoundTrip:
    def __init__(self, sender, rpc, chains_cfg: dict, usd, *, width_pct: float = 0.05, slippage_bps: int = 50,
                 deadline_s: int = 120, clock=time.time):
        self.s, self.rpc, self.cfg, self.usd = sender, rpc, chains_cfg, usd
        self.width, self.slip, self.deadline_s, self.clock = width_pct, slippage_bps, deadline_s, clock
        self.wallet = sender.wallet

    def _quote_side(self, meta: PoolMeta) -> int:
        tgt = exit_target_leg(meta, self.cfg)
        if tgt is None:
            raise ValueError(f"{meta.address}: no stable / wrapped-native leg to fund from")
        return 0 if tgt else 1

    def open(self, meta: PoolMeta, budget_usd: float) -> Leg:
        """Fund a range around the current price from `budget_usd` of the pool's quote token held by the wallet."""
        from lpbot.exec.sender import CapExceeded
        caps, g = self.s.guard.caps, self.s.guard
        # an open is two plans (swap to ratio, then mint ~ the whole budget): refuse up front if the mint cannot fit,
        # or if swap (<= budget) + mint (budget) cannot fit today's remaining cap, before the swap goes out
        if budget_usd > caps.per_tx_usd:
            g.audit({"event": "refused", "stage": "open_caps", "pool": meta.address, "budget_usd": budget_usd})
            raise CapExceeded(f"open of ${budget_usd:.2f} > per-tx cap ${caps.per_tx_usd:.2f} (the mint is one tx)")
        if self.s.spent_today() + 2 * budget_usd > caps.per_day_usd:
            g.audit({"event": "refused", "stage": "open_caps", "pool": meta.address, "budget_usd": budget_usd})
            raise CapExceeded(f"open of ${budget_usd:.2f} (swap + mint) does not fit today's remaining cap")
        leg = Leg(f"{meta.chain}:{meta.address}")
        qi = self._quote_side(meta)
        toks = (meta.token0, meta.token1)
        q = toks[qi].address
        uq = self.usd(meta.chain, q)
        want = int(budget_usd / uq)
        have = balance(self.rpc, q, self.wallet)
        if have < want:
            raise RuntimeError(f"wallet holds {have} raw {toks[qi].symbol} < {want} needed for ${budget_usd}")
        sp, tick = price(self.rpc, meta)
        lo, hi = range_around(meta, tick, self.width)
        a = [0, 0]
        a[qi] = want
        zfo, amt = swap_size_to_target(meta, sp, lo, hi, a[0], a[1])
        b0 = [balance(self.rpc, t.address, self.wallet) for t in toks]
        if zfo is not None and amt > 0:
            out = quoter_out(self.rpc, self.cfg, meta, zfo, amt)
            leg.txs += self.s.execute(build_swap(meta, self.cfg, self.wallet, zfo, amt, out, self.slip))
        b1 = [balance(self.rpc, t.address, self.wallet) for t in toks]
        use = [0, 0]
        use[qi] = want - (amt if (zfo is not None and (zfo == (qi == 0))) else 0)
        use[1 - qi] = max(0, b1[1 - qi] - b0[1 - qi])              # exactly what the swap delivered
        sp, tick = price(self.rpc, meta)
        dec = RangeDecision(Action.OPEN, lo, hi, None, self.width, "roundtrip")
        plan = build_open(meta, self.cfg, self.wallet, dec, use[0], use[1], self.slip, int(self.clock()) + self.deadline_s,
                          current_sqrt_price=sp)
        txs = self.s.execute(plan)
        leg.txs += txs
        mint = next(t for t in txs if t["kind"] == "mint")
        leg.token_id = minted_token_id(mint["receipt"], self.cfg[meta.chain]["npm"], self.wallet)
        leg.notes = {"ticks": (lo, hi), "deposit": use, "swap": {"zfo": zfo, "amount_in": amt}}
        return leg

    def collect(self, meta: PoolMeta, leg: Leg) -> None:
        leg.txs += self.s.execute(build_collect(meta, self.cfg, self.wallet, leg.token_id))

    def exit(self, meta: PoolMeta, leg: Leg) -> None:
        pos = position(self.rpc, self.cfg, meta, leg.token_id)
        sp, _ = price(self.rpc, meta)
        tgt = exit_target_leg(meta, self.cfg)
        risky = meta.token1 if tgt else meta.token0
        before = balance(self.rpc, risky.address, self.wallet)

        def q(z, amount):                       # exact quoter quote for the exit swap
            return quoter_out(self.rpc, self.cfg, meta, z, amount)
        plan = build_exit(meta, self.cfg, self.wallet, pos, sp, self.slip, int(self.clock()) + self.deadline_s,
                          quote_out=q)
        leg.txs += self.s.execute(plan)
        leg.notes["risky_left"] = balance(self.rpc, risky.address, self.wallet) - before

    def run(self, meta_a: PoolMeta, meta_b: PoolMeta, budget_usd: float) -> dict:
        if meta_a.address == meta_b.address or meta_a.chain != meta_b.chain:
            raise ValueError("a rotation needs two different pools on the same chain")
        a = self.open(meta_a, budget_usd)
        self.collect(meta_a, a)
        self.exit(meta_a, a)
        qa = (meta_a.token0, meta_a.token1)[self._quote_side(meta_a)].address
        qb = (meta_b.token0, meta_b.token1)[self._quote_side(meta_b)].address
        if qa.lower() != qb.lower():
            raise RuntimeError("pool B is funded from a different quote token: convert first (not automated here)")
        left = balance(self.rpc, qb, self.wallet) * self.usd(meta_b.chain, qb)
        b = self.open(meta_b, min(budget_usd, left) * 0.98)        # whatever came back, minus a margin
        return {"a": a, "b": b, "gas_usd": sum(t.get("gas_usd", 0) for t in a.txs + b.txs),
                "tx_hashes": [t["tx_hash"] for t in a.txs + b.txs]}


def allowance(rpc, token: str, owner: str, spender: str) -> int:
    return abi.dec_uint(rpc.eth_call(token, "0xdd62ed3e" + abi_encode(["address", "address"], [owner, spender]).hex()))


def range_ok(meta: PoolMeta, lo: int, hi: int) -> bool:
    return lo % meta.tick_spacing == 0 and hi % meta.tick_spacing == 0 and v3math.MIN_TICK <= lo < hi <= v3math.MAX_TICK
