"""Virtual position book (architecture spec §6.1). One `Book` per (slot, pool, arm, scale).

Accounting model (all token amounts are exact ints, USD are floats):
  holdings   = liquidity position amounts at the current price + `loose` tokens (rounding leftovers, swap leftovers,
               exit proceeds waiting for re-entry)
  fees       = Σ over swaps of the replayer's exact virtual fees, valued in USD at ACCRUAL time (M1 convention);
               fees are collected and kept OUT of the position (never compounded)
  gas        = explicit USD cost (paid outside the holdings)
  swap cost  = fee tier + price impact of the rebalance swap; it is *embedded* in the holdings (tokens lost at execution)
               and tracked separately only for the cost line of the report:  cost = swap_cost + gas + kill_extra
  equity_t   = holdings value + cumulative fees − cumulative gas        (= capital − costs right after open+close)
  hodl_t     = USD value of the ORIGINAL deposit basket (set at the first open, never changed)
  net [a,b]  = (equity_b − equity_a) − (hodl_b − hodl_a);   weekly net % = net / equity_a × 100
  net_w [a,b] = (equity_b − equity_a) − (a0_a·(u0_b − u0_a) + a1_a·(u1_b − u1_a)): against holding the tokens the book
               had AT a (fees − divergence − costs of the window alone; the rotation score, M4a C19)
Same convention as M1/possim: possim's `net_vs_hodl = final + fees − hodl` with costs deducted from the position, i.e. the
same totals.  Rebalance swaps use the replayer's exact local `quote` (fee tier + price impact); the new position is open
at the PRE-trade price (virtual positions never alter the pool path).
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from typing import Callable, NamedTuple

from lpbot.accounting import PoolReplayer
from lpbot.risk.gates import price_impact_bps
from lpbot.types import PoolMeta, Position, TokenMeta
from lpbot.v3math import (Q96, get_amounts_for_liquidity, get_liquidity_for_amounts, get_sqrt_ratio_at_tick)

UNIT_L = 10 ** 24            # reference liquidity for "amounts per unit L" ratios


class BookKey(NamedTuple):
    slot: str
    pool: str                # "chain:address"
    arm: str
    scale: str


@dataclass
class CashBalance:
    """Paper USDT wallet balance outside the pool's two assets; marked at the existing stable-token $1 basis."""

    token: TokenMeta
    amount: int

    @property
    def usd(self) -> float:
        return self.amount / 10 ** self.token.decimals


@dataclass(frozen=True)
class Mark:
    """Valuation snapshot of a book (cumulative quantities)."""
    ts: int
    equity: float
    hodl: float
    holdings: float
    fees: float
    swap_cost: float
    gas: float
    kill_cost: float
    sp: float                # float sqrtP (real units, raw token1/token0)
    u0: float                # USD per raw token0 / token1 at the mark
    u1: float
    liq: int                 # pool active liquidity at the mark
    a0: float = 0.0          # raw token0 / token1 held (position + loose) at the mark
    a1: float = 0.0

    @property
    def costs(self) -> float:
        return self.swap_cost + self.gas + self.kill_cost

    @property
    def net(self) -> float:
        return self.equity - self.hodl


@dataclass
class LedgerEntry:
    ts: int
    key: BookKey
    kind: str                # open | remint | reenter | exit | remint_rejected | open_rejected | switch
    data: dict = field(default_factory=dict)


@dataclass
class PoolCtx:
    """Everything the ledger needs to know about one pool at the current replay time."""
    key: str
    meta: PoolMeta
    rp: PoolReplayer
    quote_idx: int | None    # 0/1 = index of the stable / wrapped-native token (the exit side); None = unknown
    quote_coverage_check: Callable[[int | None, str, tuple[int, ...]], bool] | None = field(default=None, repr=False)

    @property
    def sp(self) -> int:
        return self.rp.sqrt_price_x96


@dataclass
class Book:
    key: BookKey
    capital: float
    position: Position | None = None
    pos_id: str | None = None
    loose0: int = 0
    loose1: int = 0
    pos_fee0: int = 0                    # fees accrued by the CURRENT position (raw)
    pos_fee1: int = 0
    fees_raw0: int = 0                   # cumulative fees (raw), all positions
    fees_raw1: int = 0
    fees_usd: float = 0.0
    swap_cost: float = 0.0
    gas: float = 0.0
    kill_cost: float = 0.0
    deposit0: int | None = None          # the ORIGINAL deposit basket (HODL benchmark)
    deposit1: int | None = None
    state: str = "pending"               # pending (never opened) | open | idle (exited, proceeds held)
    seq: int = 0
    n_open: int = 0
    n_remint: int = 0
    n_exit: int = 0
    n_rejected: int = 0
    fee_mismatch: int = 0
    marks: list[Mark] = field(default_factory=list)
    range_history: list[tuple[int, int, int]] = field(default_factory=list)   # (ts, tick_lower, tick_upper) per (re)mint
    exit_times: list[int] = field(default_factory=list)
    reenter_times: list[int] = field(default_factory=list)
    cash: CashBalance | None = None

    def idle_at(self, ts: int) -> bool:
        """True if the book had exited (before ts) and not yet re-entered (by ts)."""
        return sum(t < ts for t in self.exit_times) > sum(t <= ts for t in self.reenter_times)

    def idle_within(self, a: int, b: int) -> bool:
        """True if the book was idle at any time in [a, b]: idle at a, or an exit / re-entry inside the window."""
        return self.idle_at(a) or any(a <= t <= b for t in self.exit_times) or any(a < t <= b for t in self.reenter_times)

    def mark_at(self, ts: int) -> Mark | None:
        """Latest stored mark with mark.ts <= ts (None if the book has no mark that early)."""
        i = bisect.bisect_right([m.ts for m in self.marks], ts) - 1
        return self.marks[i] if i >= 0 else None


# ----------------------------------------------------------------------------- helpers
def window_stats(m_a: Mark | None, m_b: Mark | None) -> dict:
    """USD and % statistics over [a, b] from two marks (architecture spec §6.1). % are of equity_a."""
    if m_a is None or m_b is None:
        return {"equity_a": 0.0, "equity_b": 0.0, "net": 0.0, "fees": 0.0, "costs": 0.0, "hodl": 0.0, "total": 0.0,
                "net_pct": None, "fee_pct": None, "cost_pct": None, "hodl_pct": None, "total_pct": None,
                "net_w": 0.0, "net_w_pct": None}
    d_eq, d_h = m_b.equity - m_a.equity, m_b.hodl - m_a.hodl
    st = {"equity_a": m_a.equity, "equity_b": m_b.equity, "net": d_eq - d_h, "fees": m_b.fees - m_a.fees,
          "costs": m_b.costs - m_a.costs, "hodl": d_h, "total": d_eq}
    net_w = d_eq - (m_a.a0 * (m_b.u0 - m_a.u0) + m_a.a1 * (m_b.u1 - m_a.u1))
    return {**st, **pcts(st), "net_w": net_w, "net_w_pct": net_w / m_a.equity * 100.0 if m_a.equity > 0 else None}


def pcts(st: dict) -> dict:
    """Add *_pct keys (of equity_a) to a stats dict holding USD net/fees/costs/hodl/total and equity_a."""
    e = st["equity_a"]
    f = (lambda v: v / e * 100.0) if e > 0 else (lambda v: None)
    return {"net_pct": f(st["net"]), "fee_pct": f(st["fees"]), "cost_pct": f(st["costs"]),
            "hodl_pct": f(st["hodl"]), "total_pct": f(st["total"])}


def unit_amounts(sp: int, tick_lower: int, tick_upper: int) -> tuple[int, int]:
    """Token amounts of UNIT_L liquidity in [tick_lower, tick_upper) at price sp."""
    return get_amounts_for_liquidity(sp, get_sqrt_ratio_at_tick(tick_lower), get_sqrt_ratio_at_tick(tick_upper), UNIT_L)


@dataclass
class _SwapPlan:
    zero_for_one: bool
    amount_in: int
    amount_out: int
    slip_bps: float          # price impact vs the fee-adjusted mid price
    cost_usd: float          # value in − value out at the pre-trade mid prices


@dataclass(frozen=True)
class WalletOpenPlan:
    """One read-only wallet sizing/swap/mint plan shared by the entry gate and execution."""

    request: _WalletOpenRequest
    deposit: tuple[int, int] = (0, 0)
    holdings: tuple[int, int] = (0, 0)
    wallet: tuple[int, int] = (0, 0)
    liquidity: int = 0
    minted: tuple[int, int] = (0, 0)
    swap: _SwapPlan | None = None
    reason: str | None = None


class _WalletOpenRequest(NamedTuple):
    pool: str
    sqrt_price_x96: int
    ts: int
    tick_lower: int
    tick_upper: int
    capital: float
    u0: float
    u1: float


def _mid_rate(sp: int, fee_pips: int, z: bool) -> float:
    """Output raw units per input raw unit at the mid price net of the fee tier."""
    p = (sp / Q96) ** 2
    return (p if z else 1.0 / p) * (1.0 - fee_pips / 1e6)


# fail-safe exit cost when the risky leg cannot be fully quoted: the whole holdings are treated as lost, so the kill
# switch, the mint caps and the switch cost all see "cannot exit" instead of "no data" (external review of 5db1aca)
UNQUOTABLE_EXIT_BPS = 1e4


def _quote_leg(ctx: PoolCtx, z: bool, amount: int, *, ts: int | None = None,
               consumer: str = "ledger._quote_leg",
               on_failure: Callable[[str], None] | None = None) -> tuple[int, int] | None:
    """(consumed input, output) of an exact-input swap quote that consumes ALL of `amount`, or None if it cannot be
    quoted. A partial fill (the swap reaches the price boundary / runs out of liquidity first) is None too: exit and
    rebalance legs must sell everything they plan to, never report the cost of the part that filled.
    on_failure reports a diagnostic reason code; it does not alter the quote or its failure policy."""
    def reject(reason):
        if on_failure is not None:
            on_failure(reason)
        return None

    if amount <= 0:
        return reject("non_positive_amount")
    try:
        if ctx.quote_coverage_check is None:
            res = ctx.rp.quote(z, amount)
        else:
            res = ctx.rp.quote(z, amount, coverage_check=lambda words: ctx.quote_coverage_check(ts, consumer, words))
    except (ValueError, KeyError, ZeroDivisionError, OverflowError) as exc:
        return reject(f"quote_error:{type(exc).__name__}")
    cin = res.amount0 if z else res.amount1
    out = -(res.amount1 if z else res.amount0)
    return (cin, out) if cin == amount and out >= 0 else reject("partial_fill" if cin != amount else "invalid_output")


def _plan_rebalance(ctx: PoolCtx, h0: int, h1: int, tl: int, tu: int, u0: float, u1: float,
                    max_iter: int = 10, *, ts: int | None = None,
                    consumer: str = "ledger._plan_rebalance") -> tuple[_SwapPlan | None, bool]:
    """Swap needed so that holdings (h0, h1) fit the ratio of range [tl, tu) at the current price.
    Returns (plan | None if no swap is needed, ok). ok=False means the swap could not be quoted."""
    sp = ctx.sp
    n0, n1 = unit_amounts(sp, tl, tu)
    d = n1 * h0 - n0 * h1                        # > 0: too much token0 -> sell token0 (zero_for_one)
    if d == 0:
        return None, True
    z = d > 0
    hS, hB, nS, nB = (h0, h1, n0, n1) if z else (h1, h0, n1, n0)
    uS, uB = (u0, u1) if z else (u1, u0)
    r_mid = _mid_rate(sp, ctx.meta.fee, z)
    r = r_mid
    x_prev, last = None, None
    for _ in range(max_iter):
        x = (nB * hS - nS * hB) / (nS * r + nB)         # fixed point of: holdings after the swap fit the range ratio
        xi = min(int(x), hS)
        if xi <= 0:
            break
        if x_prev is not None and abs(xi - x_prev) <= max(1, 1e-9 * xi):
            break                                       # converged: keep the last exact quote
        q = _quote_leg(ctx, z, xi, ts=ts, consumer=consumer)
        if q is None:
            return None, False
        cin, out = q
        last, x_prev = (xi, cin, out), xi
        r = out / cin if cin > 0 else r
    if last is None:
        return None, True
    _, cin, out = last
    if cin * uS < 1e-12:
        return None, True
    rate = out / cin
    slip = (1.0 - rate / r_mid) * 1e4 if r_mid > 0 else 0.0
    return _SwapPlan(z, cin, out, slip, cin * uS - out * uB), True


class Ledger:
    """All books + the append-only action log. Mutating methods take the PoolCtx and the USD-per-raw pair (u0, u1)
    valid at the action time; they never read the clock."""

    def __init__(self, gas_usd: float = 0.10, slippage_cap_bps: float = 50.0, kill_extra_bps: float = 50.0,
                 *, gas_since: int | None = None, gas_usd_by_chain: dict[str, float] | None = None):
        self.gas_usd, self.slippage_cap_bps, self.kill_extra_bps = gas_usd, slippage_cap_bps, kill_extra_bps
        if gas_since is not None and (type(gas_since) not in (int, float) or not math.isfinite(gas_since)):
            raise ValueError("gas_since must be a finite timestamp or null")
        self.gas_since = gas_since
        self.gas_usd_by_chain = {}
        for chain, value in (gas_usd_by_chain or {}).items():
            if not isinstance(chain, str) or type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("per-chain gas must have string keys and finite nonnegative amounts")
            self.gas_usd_by_chain[chain] = float(value)
        self.books: dict[BookKey, Book] = {}
        self.entries: list[LedgerEntry] = []
        self.by_pos_id: dict[str, Book] = {}

    def gas_for(self, ctx: PoolCtx, ts: int | None) -> float:
        """One action's gas estimate at its own chain/time; unknown time retains the legacy amount."""
        if self.gas_since is not None and ts is not None and ts >= self.gas_since:
            return self.gas_usd_by_chain.get(ctx.meta.chain, self.gas_usd)
        return self.gas_usd

    def empty_copy(self) -> Ledger:
        """A preview ledger with the same time/chain policy and no books or receipts."""
        return Ledger(self.gas_usd, self.slippage_cap_bps, self.kill_extra_bps,
                      gas_since=self.gas_since, gas_usd_by_chain=self.gas_usd_by_chain)

    # ------------------------------------------------------------------ books
    def add_book(self, key: BookKey, capital: float) -> Book:
        if key in self.books:
            raise ValueError(f"duplicate book {key}")
        b = self.books[key] = Book(key, float(capital))
        return b

    def log(self, ts: int, key: BookKey, kind: str, **data) -> LedgerEntry:
        e = LedgerEntry(ts, key, kind, data)
        self.entries.append(e)
        return e

    # ------------------------------------------------------------------ valuation
    @staticmethod
    def amounts(book: Book, ctx: PoolCtx) -> tuple[int, int]:
        a0 = a1 = 0
        if book.position is not None:
            a0, a1 = ctx.rp.position_amounts(book.pos_id)
        return a0 + book.loose0, a1 + book.loose1

    @staticmethod
    def holdings(book: Book, ctx: PoolCtx, u0: float, u1: float) -> float:
        a0, a1 = Ledger.amounts(book, ctx)
        value = a0 * u0 + a1 * u1
        return value if book.cash is None else value + book.cash.usd

    def valuation(self, book: Book, ctx: PoolCtx, ts: int, u0: float, u1: float) -> Mark:
        a0, a1 = self.amounts(book, ctx)
        h = a0 * u0 + a1 * u1
        if book.cash is not None:
            h += book.cash.usd
        hodl = 0.0 if book.deposit0 is None else book.deposit0 * u0 + book.deposit1 * u1
        return Mark(ts, h + book.fees_usd - book.gas, hodl, h, book.fees_usd, book.swap_cost, book.gas, book.kill_cost,
                    ctx.sp / Q96, u0, u1, ctx.rp.liquidity, float(a0), float(a1))

    def mark(self, book: Book, ctx: PoolCtx, ts: int, u0: float, u1: float, replace: bool = False) -> Mark | None:
        """Store a valuation mark (skipped for never-opened books). A second mark at the same ts is dropped unless
        `replace` (used for post-action marks at switches)."""
        if book.state == "pending":
            return None
        m = self.valuation(book, ctx, ts, u0, u1)
        if book.marks and book.marks[-1].ts >= ts:
            if not replace or book.marks[-1].ts > ts:
                return book.marks[-1]
            book.marks[-1] = m
            return m
        book.marks.append(m)
        return m

    # ------------------------------------------------------------------ fees
    @staticmethod
    def accrue(book: Book, f0: int, f1: int, u0: float, u1: float) -> float:
        """Add one event's virtual fees (raw) valued at accrual-time USD prices; returns the USD amount."""
        book.pos_fee0 += f0
        book.pos_fee1 += f1
        book.fees_raw0 += f0
        book.fees_raw1 += f1
        usd = f0 * u0 + f1 * u1
        book.fees_usd += usd
        if book.position is not None:
            book.position.fees0, book.position.fees1 = book.pos_fee0, book.pos_fee1
        return usd

    # ------------------------------------------------------------------ position plumbing
    def _new_position(self, book: Book, ctx: PoolCtx, ts: int, tl: int, tu: int, liquidity: int) -> None:
        book.seq += 1
        book.pos_id = f"{book.key.slot}|{book.key.pool}|{book.key.arm}|{book.key.scale}|{book.seq}"
        ctx.rp.add_virtual(book.pos_id, tl, tu, liquidity)
        self.by_pos_id[book.pos_id] = book
        book.pos_fee0 = book.pos_fee1 = 0
        book.position = Position(book.key.slot, ctx.key, tl, tu, liquidity, ctx.rp.state.block, ts,
                                 book.deposit0 or 0, book.deposit1 or 0, 0, 0, True)
        book.state = "open"
        book.range_history.append((ts, tl, tu))

    def _drop_position(self, book: Book, ctx: PoolCtx) -> tuple[int, int, int, int]:
        """Remove the virtual position; returns (amount0, amount1, fees0, fees1) at the current price."""
        a0, a1 = ctx.rp.position_amounts(book.pos_id)
        f0, f1 = ctx.rp.remove_virtual(book.pos_id)
        if (f0, f1) != (book.pos_fee0, book.pos_fee1):
            book.fee_mismatch += 1
        self.by_pos_id.pop(book.pos_id, None)
        book.position, book.pos_id = None, None
        book.pos_fee0 = book.pos_fee1 = 0
        return a0, a1, f0, f1

    # ------------------------------------------------------------------ open (capital -> position)
    def open_initial(self, book: Book, ctx: PoolCtx, ts: int, tl: int, tu: int, u0: float, u1: float,
                     capital: float | None = None) -> LedgerEntry:
        """First open: `capital` USD arrives as tokens in the target ratio of the range (no swap, no gas — as M1).
        The deposited basket is the HODL benchmark for the rest of the book's life."""
        cap = book.capital if capital is None else capital
        sp = ctx.sp
        n0, n1 = unit_amounts(sp, tl, tu)
        v = n0 * u0 + n1 * u1
        if v <= 0 or cap <= 0:
            raise ValueError("cannot size position")
        scale = cap / v
        d0, d1 = round(n0 * scale), round(n1 * scale)
        liq = get_liquidity_for_amounts(sp, get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu), d0, d1)
        if liq <= 0:
            raise ValueError("liquidity rounds to zero")
        p0, p1 = get_amounts_for_liquidity(sp, get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu), liq)
        book.deposit0, book.deposit1 = d0, d1
        book.loose0, book.loose1 = max(0, d0 - p0), max(0, d1 - p1)
        self._new_position(book, ctx, ts, tl, tu, liq)
        book.n_open += 1
        e = self.log(ts, book.key, "open", tick_lower=tl, tick_upper=tu, liquidity=liq, deposit0=d0, deposit1=d1,
                     capital_usd=cap, loose0=book.loose0, loose1=book.loose1)
        self.mark(book, ctx, ts, u0, u1)
        return e

    # ------------------------------------------------------------------ remint / re-entry
    def plan_open_wallet(self, ctx: PoolCtx, ts: int, tl: int, tu: int, u0: float, u1: float,
                         capital: float) -> WalletOpenPlan:
        """Preview exactly open_wallet's integer input, swap, liquidity and minted amounts without mutation."""
        request = _WalletOpenRequest(ctx.key, ctx.sp, ts, tl, tu, capital, u0, u1)
        qi = ctx.quote_idx
        if qi is None or (u0, u1)[qi] <= 0:
            return WalletOpenPlan(request, reason="quote wallet unavailable")
        deposit = [0, 0]
        deposit[qi] = int(capital / (u0, u1)[qi])
        h0, h1 = deposit
        keep0 = keep1 = 0
        value = h0 * u0 + h1 * u1
        if value > capital > 0:
            fraction = capital / value
            keep0, keep1 = h0 - int(h0 * fraction), h1 - int(h1 * fraction)
            h0, h1 = h0 - keep0, h1 - keep1
        swap, ok = _plan_rebalance(ctx, h0, h1, tl, tu, u0, u1, ts=ts, consumer="ledger.open_wallet.rebalance")
        if not ok or (swap is not None and swap.slip_bps > self.slippage_cap_bps):
            why = "swap cannot be fully quoted" if not ok else f"slippage {swap.slip_bps:.1f}bp > cap {self.slippage_cap_bps:g}bp"
            return WalletOpenPlan(request, reason=why)
        if swap is not None:
            if swap.zero_for_one:
                h0, h1 = h0 - swap.amount_in, h1 + swap.amount_out
            else:
                h0, h1 = h0 + swap.amount_out, h1 - swap.amount_in
        sa, sb = get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu)
        liquidity = get_liquidity_for_amounts(ctx.sp, sa, sb, h0, h1)
        if liquidity <= 0:
            return WalletOpenPlan(request, reason="liquidity rounds to zero")
        minted = get_amounts_for_liquidity(ctx.sp, sa, sb, liquidity)
        return WalletOpenPlan(request, tuple(deposit), (h0, h1), (keep0, keep1), liquidity, minted, swap)

    def wallet_open_exit_cost_bps(self, ctx: PoolCtx, plan: WalletOpenPlan) -> float:
        if plan.reason is not None or plan.liquidity <= 0:
            return UNQUOTABLE_EXIT_BPS
        return self._minted_exit_cost_bps(ctx, plan.minted, plan.request.u0, plan.request.u1, ts=plan.request.ts)

    def open_wallet(self, book: Book, ctx: PoolCtx, ts: int, tl: int, tu: int, u0: float, u1: float,
                    capital: float, *, plan: WalletOpenPlan | None = None) -> LedgerEntry:
        """Execute the SAME plan the management entry gate checked; no second swap quote or sizing pass."""
        plan = self.plan_open_wallet(ctx, ts, tl, tu, u0, u1, capital) if plan is None else plan
        if plan.request != (ctx.key, ctx.sp, ts, tl, tu, capital, u0, u1):
            raise ValueError("wallet plan does not match the current action")
        if plan.reason is not None:
            book.n_rejected += 1
            return self.log(ts, book.key, "open_rejected", reason=plan.reason, tick_lower=tl, tick_upper=tu)
        book.deposit0, book.deposit1 = plan.deposit
        book.loose0, book.loose1 = (plan.wallet[i] + max(0, plan.holdings[i] - plan.minted[i]) for i in (0, 1))
        swap = plan.swap
        cost = 0.0 if swap is None else swap.cost_usd
        book.swap_cost += cost
        gas = self.gas_for(ctx, ts)
        book.gas += gas
        self._new_position(book, ctx, ts, tl, tu, plan.liquidity)
        book.n_open += 1
        entry = self.log(ts, book.key, "open", tick_lower=tl, tick_upper=tu, liquidity=plan.liquidity,
                         swap_cost_usd=cost, gas_usd=gas, collected_fees0=0, collected_fees1=0,
                         swap=None if swap is None else {"zero_for_one": swap.zero_for_one, "amount_in": swap.amount_in,
                                                        "amount_out": swap.amount_out, "slip_bps": swap.slip_bps},
                         loose0=book.loose0, loose1=book.loose1, wallet0=plan.wallet[0], wallet1=plan.wallet[1],
                         capital_usd=plan.deposit[0] * u0 + plan.deposit[1] * u1,
                         deposit0=plan.deposit[0], deposit1=plan.deposit[1])
        self.mark(book, ctx, ts, u0, u1)
        return entry

    def remint_cost_usd(self, book: Book, ctx: PoolCtx, tl: int, tu: int, u0: float, u1: float,
                        max_usd: float | None = None, *, ts: int | None = None,
                        wallet_keep: tuple[int, int] = (0, 0)) -> float | None:
        """Read-only deploy estimate: its exact capped rebalance swap cost plus gas, or None if deploy would refuse."""
        h0, h1 = self.amounts(book, ctx)
        h0, h1 = h0 - wallet_keep[0], h1 - wallet_keep[1]
        value = h0 * u0 + h1 * u1
        if max_usd is not None and value > max_usd > 0:
            fraction = max_usd / value
            h0, h1 = int(h0 * fraction), int(h1 * fraction)
        plan, ok = _plan_rebalance(ctx, h0, h1, tl, tu, u0, u1, ts=ts, consumer="management.payback.rebalance")
        if not ok or (plan is not None and plan.slip_bps > self.slippage_cap_bps):
            return None
        if plan is not None:
            if plan.zero_for_one:
                h0, h1 = h0 - plan.amount_in, h1 + plan.amount_out
            else:
                h0, h1 = h0 + plan.amount_out, h1 - plan.amount_in
        liquidity = get_liquidity_for_amounts(ctx.sp, get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu), h0, h1)
        if liquidity <= 0:
            return None
        return self.gas_for(ctx, ts) + (plan.cost_usd if plan is not None else 0.0)

    def deploy(self, book: Book, ctx: PoolCtx, ts: int, tl: int, tu: int, u0: float, u1: float,
               max_usd: float | None = None, *, wallet_keep: tuple[int, int] | None = None) -> LedgerEntry:
        """Move the book's holdings into range [tl, tu): 'remint' when a position exists (remove -> collect fees ->
        value -> swap leg priced with the replayer's exact quote -> open) or 'reenter' from held proceeds after an
        exit. Costs: swap cost (embedded) + gas. Rejected (kind '*_rejected', state untouched) when the swap's price
        impact exceeds the slippage cap or cannot be quoted.  `max_usd` caps the deployed holdings (the rest stays loose)."""
        kind = "remint" if book.position is not None else "reenter"
        if book.position is not None:
            a0, a1 = ctx.rp.position_amounts(book.pos_id)
        else:
            a0 = a1 = 0
        keep0, keep1 = (0, 0) if wallet_keep is None else wallet_keep
        h0, h1 = a0 + book.loose0 - keep0, a1 + book.loose1 - keep1
        if max_usd is not None:
            val = h0 * u0 + h1 * u1
            if val > max_usd > 0:
                f = max_usd / val
                extra0, extra1 = h0 - int(h0 * f), h1 - int(h1 * f)
                h0, h1 = h0 - extra0, h1 - extra1
                keep0, keep1 = keep0 + extra0, keep1 + extra1
        plan, ok = _plan_rebalance(ctx, h0, h1, tl, tu, u0, u1, ts=ts, consumer="ledger.deploy.rebalance")
        if not ok or (plan is not None and plan.slip_bps > self.slippage_cap_bps):
            book.n_rejected += 1
            why = "swap cannot be fully quoted" if not ok else f"slippage {plan.slip_bps:.1f}bp > cap {self.slippage_cap_bps:g}bp"
            return self.log(ts, book.key, f"{kind}_rejected", reason=why, tick_lower=tl, tick_upper=tu)
        n_h0, n_h1 = h0, h1
        swap_cost = 0.0
        if plan is not None:
            if plan.zero_for_one:
                n_h0, n_h1 = h0 - plan.amount_in, h1 + plan.amount_out
            else:
                n_h0, n_h1 = h0 + plan.amount_out, h1 - plan.amount_in
            swap_cost = plan.cost_usd
        sp = ctx.sp
        sa, sb = get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu)
        liq = get_liquidity_for_amounts(sp, sa, sb, n_h0, n_h1)
        if liq <= 0:
            book.n_rejected += 1
            return self.log(ts, book.key, f"{kind}_rejected", reason="liquidity rounds to zero", tick_lower=tl,
                            tick_upper=tu)
        p0, p1 = get_amounts_for_liquidity(sp, sa, sb, liq)
        fees = (0, 0)
        if book.position is not None:
            _, _, f0, f1 = self._drop_position(book, ctx)
            fees = (f0, f1)
        book.loose0, book.loose1 = keep0 + max(0, n_h0 - p0), keep1 + max(0, n_h1 - p1)
        book.swap_cost += swap_cost
        gas = self.gas_for(ctx, ts)
        book.gas += gas
        self._new_position(book, ctx, ts, tl, tu, liq)
        if kind == "remint":
            book.n_remint += 1
        else:
            book.n_open += 1
            book.reenter_times.append(ts)
        return self.log(ts, book.key, kind, tick_lower=tl, tick_upper=tu, liquidity=liq, swap_cost_usd=swap_cost,
                        gas_usd=gas, collected_fees0=fees[0], collected_fees1=fees[1],
                        swap=None if plan is None else {"zero_for_one": plan.zero_for_one, "amount_in": plan.amount_in,
                                                        "amount_out": plan.amount_out, "slip_bps": plan.slip_bps},
                        loose0=book.loose0, loose1=book.loose1,
                        **({} if wallet_keep is None else {"wallet0": keep0, "wallet1": keep1}))

    # ------------------------------------------------------------------ paper-only USDT settlement
    def _cash_quote(self, connector: PoolCtx | None, source: TokenMeta, target: TokenMeta, amount: int,
                    u_in: float, u_out: float, ts: int, consumer: str, *, entry: bool = False):
        if source.address.lower() == target.address.lower():
            return amount, amount, 0.0, 0.0
        if connector is None:
            return None
        m = connector.meta
        if {source.address.lower(), target.address.lower()} != {m.token0.address.lower(), m.token1.address.lower()}:
            return None
        z = source.address.lower() == m.token0.address.lower()
        quote = _quote_leg(connector, z, amount, ts=ts, consumer=consumer)
        if quote is None:
            return None
        cin, out = quote
        if entry:
            mid = _mid_rate(connector.sp, m.fee, z)
            slip = (1 - out / (cin * mid)) * 1e4 if mid > 0 else 1e4
            if slip > self.slippage_cap_bps:
                return None
        return cin, out, cin * u_in - out * u_out, self.gas_for(connector, ts)

    def settle_to_usdt(self, book: Book, ctx: PoolCtx, ts: int, usdt: TokenMeta | None,
                       connector: PoolCtx | None, u0: float, u1: float, trigger: str) -> LedgerEntry | None:
        """After a risk exit, exchange only the available quote proceeds. Failures leave the original assets intact."""
        qi = ctx.quote_idx
        if qi is None or usdt is None:
            return self.log(ts, book.key, "settle_usdt_rejected", trigger=trigger,
                            unsold={"loose0": book.loose0, "loose1": book.loose1,
                                    "reason": "USDT token or quote side unavailable"})
        amount = (book.loose0, book.loose1)[qi]
        if amount <= 0:
            return None
        source = (ctx.meta.token0, ctx.meta.token1)[qi]
        quote = self._cash_quote(connector, source, usdt, amount, (u0, u1)[qi], 1 / 10 ** usdt.decimals,
                                 ts, "management.exit_usdt")
        if quote is None or (book.cash is not None and book.cash.token.address.lower() != usdt.address.lower()):
            return self.log(ts, book.key, "settle_usdt_rejected", trigger=trigger,
                            unsold={"token": source.address, "amount": amount, "reason": "USDT conversion cannot be fully quoted"})
        cin, out, cost, gas = quote
        if qi == 0:
            book.loose0 -= cin
        else:
            book.loose1 -= cin
        if book.cash is None:
            book.cash = CashBalance(usdt, out)
        else:
            book.cash.amount += out
        book.swap_cost += cost
        book.gas += gas
        return self.log(ts, book.key, "settle_usdt", trigger=trigger, token=usdt.address, amount_in=cin,
                        amount_out=out, swap_cost_usd=cost, gas_usd=gas,
                        connector_pool=None if connector is None else connector.key)

    def restore_quote(self, book: Book, ctx: PoolCtx, ts: int, connector: PoolCtx | None,
                      u0: float, u1: float) -> LedgerEntry | None:
        """Convert the paper USDT wallet back to this pool's quote before reentry; no mutation on failure."""
        if book.cash is None or book.cash.amount <= 0:
            return None
        qi = ctx.quote_idx
        target = None if qi is None else (ctx.meta.token0, ctx.meta.token1)[qi]
        cash = book.cash
        quote = None if target is None else self._cash_quote(
            connector, cash.token, target, cash.amount, 1 / 10 ** cash.token.decimals, (u0, u1)[qi],
            ts, "management.reenter_quote", entry=True)
        if quote is None:
            return self.log(ts, book.key, "restore_quote_rejected", trigger="cash_restore",
                            unsold={"token": cash.token.address, "amount": cash.amount,
                                    "reason": "reverse USDT conversion cannot be fully quoted"})
        cin, out, cost, gas = quote
        if qi == 0:
            book.loose0 += out
        else:
            book.loose1 += out
        cash.amount -= cin
        if cash.amount == 0:
            book.cash = None
        book.swap_cost += cost
        book.gas += gas
        return self.log(ts, book.key, "restore_quote", trigger="cash_restore", amount_in=cin, amount_out=out,
                        swap_cost_usd=cost, gas_usd=gas, connector_pool=None if connector is None else connector.key)

    # ------------------------------------------------------------------ exit
    def mint_exit_cost_bps(self, book: Book, ctx: PoolCtx, tl: int, tu: int, u0: float, u1: float,
                           max_usd: float, *, ts: int | None = None) -> float:
        """Depth-only exit cost of the position about to be minted, in bps of its value.

        Preview open_initial/deploy's exact sizing and rebalance without changing the book or replayer. Kept-aside
        capital, rounding leftovers and accrued fees are outside the new position. Virtual swaps/mints use the
        current replay price, just as deploy does. Missing/partial quotes refuse the mint, never bypass its cap.
        """
        if ctx.quote_idx is None or max_usd <= 0:
            return UNQUOTABLE_EXIT_BPS
        sp = ctx.sp
        if book.state == "pending":
            n0, n1 = unit_amounts(sp, tl, tu)
            value = n0 * u0 + n1 * u1
            if value <= 0:
                return UNQUOTABLE_EXIT_BPS
            scale = min(book.capital, max_usd) / value
            h0, h1 = round(n0 * scale), round(n1 * scale)
        else:
            h0, h1 = self.amounts(book, ctx)
            value = h0 * u0 + h1 * u1
            if value > max_usd:
                scale = max_usd / value
                h0, h1 = int(h0 * scale), int(h1 * scale)
            plan, ok = _plan_rebalance(ctx, h0, h1, tl, tu, u0, u1, ts=ts,
                                       consumer="ledger.mint_exit_cost_bps.rebalance")
            if not ok:
                return UNQUOTABLE_EXIT_BPS
            if plan is not None:
                if plan.zero_for_one:
                    h0, h1 = h0 - plan.amount_in, h1 + plan.amount_out
                else:
                    h0, h1 = h0 + plan.amount_out, h1 - plan.amount_in
        sa, sb = get_sqrt_ratio_at_tick(tl), get_sqrt_ratio_at_tick(tu)
        liquidity = get_liquidity_for_amounts(sp, sa, sb, h0, h1)
        if liquidity <= 0:
            return UNQUOTABLE_EXIT_BPS
        amounts = get_amounts_for_liquidity(sp, sa, sb, liquidity)
        return self._minted_exit_cost_bps(ctx, amounts, u0, u1, ts=ts)

    @staticmethod
    def _minted_exit_cost_bps(ctx: PoolCtx, amounts: tuple[int, int], u0: float, u1: float,
                              *, ts: int | None = None) -> float:
        if ctx.quote_idx is None:
            return UNQUOTABLE_EXIT_BPS
        total = amounts[0] * u0 + amounts[1] * u1
        if total <= 0:
            return UNQUOTABLE_EXIT_BPS
        ri = 1 - ctx.quote_idx
        if amounts[ri] <= 0:
            return 0.0
        q = _quote_leg(ctx, ri == 0, amounts[ri], ts=ts, consumer="ledger.mint_exit_cost_bps.exit")
        if q is None:
            return UNQUOTABLE_EXIT_BPS
        cin, out = q
        uS, uB = (u0, u1) if ri == 0 else (u1, u0)
        risky_usd = cin * uS
        # entry_gate removes the fee from a risky-leg quote. Apply that SAME conversion before weighting by the
        # risky leg's share of the whole new position; removing a full fee tier from whole-position bps is wrong.
        cost_bps = (risky_usd - out * uB) / risky_usd * 1e4
        return price_impact_bps(cost_bps, ctx.meta.fee) * risky_usd / total

    def exit_cost_bps(self, book: Book, ctx: PoolCtx, u0: float, u1: float, *, ts: int | None = None,
                      consumer: str = "ledger.exit_cost_bps") -> float | None:
        """Quote cost (bps of the WHOLE holdings value) of exiting the position into the quote token now;
        UNQUOTABLE_EXIT_BPS (fail-safe) when the risky leg cannot be fully quoted."""
        if book.position is None or ctx.quote_idx is None:
            return None
        a0, a1 = ctx.rp.position_amounts(book.pos_id)
        h = (a0 + book.loose0, a1 + book.loose1)
        total = h[0] * u0 + h[1] * u1
        ri = 1 - ctx.quote_idx
        if h[ri] <= 0:
            return 0.0
        z = ri == 0
        if total <= 0:
            return None
        q = _quote_leg(ctx, z, h[ri], ts=ts, consumer=consumer)
        if q is None:
            return UNQUOTABLE_EXIT_BPS
        cin, out = q
        uS, uB = (u0, u1) if z else (u1, u0)
        return (cin * uS - out * uB) / total * 1e4

    def exit(self, book: Book, ctx: PoolCtx, ts: int, u0: float, u1: float, trigger: str = "") -> LedgerEntry | None:
        """Risk exit: remove, collect fees, swap the risky leg to the quote token with the exact quote plus
        `kill_exec_extra_slippage_bps`, pay gas, then hold the proceeds (state 'idle') until re-entry. If the risky leg
        cannot be fully quoted nothing is swapped and no swap cost is reported: the risky tokens stay in the book (still
        marked, still at risk) and the entry carries `unsold` so the shortfall is visible."""
        if book.state != "open":
            return None
        a0, a1, f0, f1 = self._drop_position(book, ctx)
        h = [a0 + book.loose0, a1 + book.loose1]
        swap_cost = extra = 0.0
        swapped = unsold = None
        if ctx.quote_idx is not None:
            ri = 1 - ctx.quote_idx
            z = ri == 0
            q = _quote_leg(ctx, z, h[ri], ts=ts, consumer="ledger.exit") if h[ri] > 0 else None
            if q is not None:
                cin, out = q
                out_net = out * int(round((1.0 - self.kill_extra_bps / 1e4) * 10 ** 6)) // 10 ** 6
                uS, uB = (u0, u1) if z else (u1, u0)
                swap_cost = cin * uS - out * uB
                extra = (out - out_net) * uB
                h[ri] -= cin
                h[ctx.quote_idx] += out_net
                swapped = {"zero_for_one": z, "amount_in": cin, "amount_out": out, "amount_out_net": out_net}
            elif h[ri] > 0:
                unsold = {"token_idx": ri, "amount": h[ri], "reason": "risky leg cannot be fully quoted"}
        book.loose0, book.loose1 = h
        book.swap_cost += swap_cost
        book.kill_cost += extra
        gas = self.gas_for(ctx, ts)
        book.gas += gas
        book.state = "idle"
        book.n_exit += 1
        book.exit_times.append(ts)
        return self.log(ts, book.key, "exit", trigger=trigger, swap_cost_usd=swap_cost, kill_extra_usd=extra,
                        gas_usd=gas, collected_fees0=f0, collected_fees1=f1, swap=swapped, unsold=unsold,
                        loose0=book.loose0, loose1=book.loose1)
