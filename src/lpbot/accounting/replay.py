"""Event replay: keeps the pool state (price/tick/liquidity/feeGrowthGlobal) and tick map in sync with on-chain events,
and accrues exact-integer fees for virtual positions that do not influence the replayed path.

A recorded Swap event reveals neither exact-in vs exact-out nor the router's price limit, so each swap is re-simulated
with `simulate_swap` trying (1) exact_in, (2) exact_in + limit=event price, (3) exact_out, (4) exact_out + limit;
the first that reproduces the event in all five fields is accepted. Otherwise the limit-bounded exact_in result is used
for fee/tick bookkeeping and the state is FORCED to the event values (so errors never accumulate).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from lpbot.chain import abi
from lpbot.types import BurnEvent, FullSnapshot, MintEvent, PoolMeta, PoolState, SwapEvent
from lpbot.v3math import (MAX_TICK, MIN_TICK, Q128, SwapResult, SwapStep, get_amount0_delta, get_amount1_delta,
                          get_amounts_for_liquidity, get_sqrt_ratio_at_tick, mul_div, protocol_fee_cut, simulate_swap)

from lpbot.accounting.tickmap import TickMap

_MASK256 = (1 << 256) - 1

SIG_FLASH = "Flash(address,address,uint256,uint256,uint256,uint256)"
T_FLASH = abi.topic(SIG_FLASH)


@dataclass(frozen=True)
class FlashEvent:
    """Pool.flash: the paid fees (minus protocol share) go into feeGrowthGlobal."""
    block: int
    log_index: int
    tx: str
    amount0: int
    amount1: int
    paid0: int
    paid1: int
    ts: int | None = None


def decode_events(logs: list[dict]) -> list:
    """Decode raw pool logs (Swap/Mint/Burn via `abi.decode_pool_log`, plus Flash) in the given order."""
    out = []
    for lg in logs:
        if lg["topics"][0].lower() == T_FLASH:
            from eth_abi import decode
            a0, a1, p0, p1 = decode(["uint256"] * 4, bytes.fromhex(lg["data"][2:]))
            out.append(FlashEvent(int(lg["blockNumber"], 16), int(lg["logIndex"], 16), lg["transactionHash"].lower(),
                                  a0, a1, p0, p1))
            continue
        ev = abi.decode_pool_log(lg)
        if ev is not None:
            out.append(ev)
    return out


@dataclass(frozen=True)
class ReplayRecord:
    kind: str                                   # "swap" | "mint" | "burn" | "flash"
    block: int
    log_index: int
    mode: str | None = None                     # swaps: exact_in | exact_in_limit | exact_out | exact_out_limit | unmatched
    matched: bool = True
    steps: tuple[SwapStep, ...] = ()
    zero_for_one: bool | None = None
    virtual_fees: dict[str, tuple[int, int]] = field(default_factory=dict)   # pos_id -> (fees0, fees1) of THIS event
    note: str = ""


@dataclass
class _Virtual:
    tick_lower: int
    tick_upper: int
    liquidity: int
    sa: int
    sb: int
    fees0: int = 0
    fees1: int = 0


def _step_fee(v: _Virtual, st: SwapStep, z: bool) -> int:
    """Fee earned by virtual position `v` in one swap step: lp_fee * frac_inside * Lv / (Ls + Lv), floored."""
    lp_fee = st.fee_amount - st.protocol_fee
    if lp_fee <= 0 or st.liquidity <= 0:
        return 0
    lo, hi = sorted((st.sqrt_price_start, st.sqrt_price_end))
    den_l = st.liquidity + v.liquidity
    if lo == hi:
        return lp_fee * v.liquidity // den_l if v.sa <= lo < v.sb else 0
    if st.amount_in <= 0:
        return 0
    olo, ohi = max(lo, v.sa), min(hi, v.sb)
    if olo >= ohi:
        return 0
    if olo == lo and ohi == hi:
        inside = st.amount_in
    else:
        delta = get_amount0_delta if z else get_amount1_delta
        inside = min(delta(olo, ohi, st.liquidity, False), st.amount_in)
    return lp_fee * inside * v.liquidity // (st.amount_in * den_l)


class QuoteCoverageError(ValueError):
    """The local quote depended on bitmap words whose contents are unknown."""

    def __init__(self, words: tuple[int, ...]):
        self.words = words
        super().__init__(f"uncovered quote bitmap words: {list(words)}")


class _QuoteBitmap:
    """Trace the simulator's actual lookups; preserve missing-word-as-zero arithmetic for legacy diagnostics."""

    def __init__(self, bitmap: dict[int, int]):
        self.bitmap = bitmap
        self.words: set[int] = set()

    def get(self, word: int, default: int = 0) -> int:
        self.words.add(word)
        return self.bitmap.get(word, default)


class PoolReplayer:
    def __init__(self, meta: PoolMeta, snap: FullSnapshot, *, flash_fees_since: int | None = None):
        self.meta = meta
        self.flash_fees_since = flash_fees_since
        st = snap.state
        self.snap_block = st.block
        self._snap_ts = st.ts
        self.sqrt_price_x96, self.tick, self.liquidity = st.sqrt_price_x96, st.tick, st.liquidity
        self.fee_growth_global0_x128, self.fee_growth_global1_x128 = st.fee_growth_global0_x128, st.fee_growth_global1_x128
        self.fee_protocol = st.fee_protocol
        self.ticks = TickMap.from_snapshot(snap, meta.tick_spacing)
        self.last_key: tuple[int, int] | None = None
        self._virtual: dict[str, _Virtual] = {}
        self.n_matched = 0
        self.n_unmatched = 0
        self.mode_counts: Counter[str] = Counter()
        self.discrepancies: list[str] = []
        self._pending_cov: list[tuple[int, dict, dict]] = []     # (block, bitmap, ticks), applied once past `block`
        self.coverage_log: list[tuple[int, list[int]]] = []

    # ------------------------------------------------------------------ coverage
    def schedule_coverage(self, block: int, bitmap: dict[int, int], ticks: dict) -> bool:
        """Queue an on-chain read of extra bitmap words + their ticks taken at the END of `block`: it is merged before
        the first event after `block`, so every event <= block was applied before (their skipped Mint/Burn in those
        words are inside the read) and every later one is tracked. Refused (False) if the replay already passed it."""
        done = self.last_key[0] if self.last_key else self.snap_block
        if block < done or any(b >= block for b, _, _ in self._pending_cov):
            return False
        self._pending_cov.append((block, bitmap, ticks))
        return True

    def _merge_coverage(self, before_block: int) -> None:
        while self._pending_cov and self._pending_cov[0][0] < before_block:
            blk, bm, tk = self._pending_cov.pop(0)
            self.coverage_log.append((blk, self.ticks.extend(bm, tk)))

    @property
    def coverage_pending(self) -> bool:
        return bool(self._pending_cov)

    # ------------------------------------------------------------------ state
    @property
    def state(self) -> PoolState:
        blk = self.last_key[0] if self.last_key else self.snap_block
        return PoolState(blk, self._snap_ts, self.sqrt_price_x96, self.tick, self.liquidity,
                         self.fee_growth_global0_x128, self.fee_growth_global1_x128, self.fee_protocol)

    # ------------------------------------------------------------------ virtual positions
    def add_virtual(self, pos_id: str, tick_lower: int, tick_upper: int, liquidity: int) -> None:
        if pos_id in self._virtual:
            raise ValueError(f"virtual position {pos_id!r} already exists")
        if not (MIN_TICK <= tick_lower < tick_upper <= MAX_TICK) or liquidity <= 0:
            raise ValueError("invalid virtual position")
        self._virtual[pos_id] = _Virtual(tick_lower, tick_upper, liquidity, get_sqrt_ratio_at_tick(tick_lower),
                                         get_sqrt_ratio_at_tick(tick_upper))

    def virtual_fees(self, pos_id: str) -> tuple[int, int]:
        v = self._virtual[pos_id]
        return v.fees0, v.fees1

    def remove_virtual(self, pos_id: str) -> tuple[int, int]:
        v = self._virtual.pop(pos_id)
        return v.fees0, v.fees1

    def position_amounts(self, pos_id: str) -> tuple[int, int]:
        v = self._virtual[pos_id]
        return get_amounts_for_liquidity(self.sqrt_price_x96, v.sa, v.sb, v.liquidity)

    # ------------------------------------------------------------------ simulation
    def _simulate(self, z: bool, amount: int, limit: int | None) -> SwapResult:
        return simulate_swap(dex=self.meta.dex, sqrt_price_x96=self.sqrt_price_x96, tick=self.tick,
                             liquidity=self.liquidity, fee=self.meta.fee, fee_protocol=self.fee_protocol,
                             tick_spacing=self.meta.tick_spacing, bitmap=self.ticks.bitmap,
                             liquidity_net=self.ticks.liquidity_net, zero_for_one=z, amount_specified=amount,
                             sqrt_price_limit_x96=limit)

    def quote(self, zero_for_one: bool, amount_specified: int, sqrt_price_limit_x96: int | None = None, *,
              require_coverage: bool = False,
              coverage_check: Callable[[tuple[int, ...]], bool] | None = None) -> SwapResult:
        """Exact local quote; optionally refuse uncovered paths. Real-event _simulate/apply stay unchanged.

        coverage_check records misses and returns whether the engine's since key enforces them at the caller's time.
        Even when disabled, trace every bitmap lookup (including lookahead) plus the inclusive start/end tick words.
        """
        bitmap = _QuoteBitmap(self.ticks.bitmap)
        start_word = (self.tick // self.meta.tick_spacing) >> 8
        result = None
        try:
            result = simulate_swap(dex=self.meta.dex, sqrt_price_x96=self.sqrt_price_x96, tick=self.tick,
                                   liquidity=self.liquidity, fee=self.meta.fee, fee_protocol=self.fee_protocol,
                                   tick_spacing=self.meta.tick_spacing, bitmap=bitmap,
                                   liquidity_net=self.ticks.liquidity_net, zero_for_one=zero_for_one,
                                   amount_specified=amount_specified, sqrt_price_limit_x96=sqrt_price_limit_x96)
        finally:
            end_word = start_word if result is None else (result.tick // self.meta.tick_spacing) >> 8
            words = bitmap.words | set(range(min(start_word, end_word), max(start_word, end_word) + 1))
            missing = tuple(sorted(words - self.ticks.covered_words))
            enforced = coverage_check(missing) if missing and coverage_check is not None else False
        if missing and (require_coverage or enforced):
            raise QuoteCoverageError(missing)
        return result

    # ------------------------------------------------------------------ apply
    def apply(self, ev) -> ReplayRecord:
        if ev.block <= self.snap_block:
            raise ValueError(f"event at block {ev.block} is not after the snapshot block {self.snap_block}")
        key = (ev.block, ev.log_index)
        if self.last_key is not None and key <= self.last_key:
            raise ValueError(f"out-of-order event {key} (last applied {self.last_key})")
        self._merge_coverage(ev.block)
        if isinstance(ev, SwapEvent):
            rec = self._apply_swap(ev)
        elif isinstance(ev, MintEvent):
            rec = self._apply_liquidity(ev, +1)
        elif isinstance(ev, BurnEvent):
            rec = self._apply_liquidity(ev, -1)
        elif isinstance(ev, FlashEvent):
            rec = self._apply_flash(ev)
        else:
            raise TypeError(f"unsupported event {type(ev).__name__}")
        self.last_key = key
        return rec

    def _apply_liquidity(self, ev, sign: int) -> ReplayRecord:
        (self.ticks.apply_mint if sign > 0 else self.ticks.apply_burn)(
            ev, self.tick, self.fee_growth_global0_x128, self.fee_growth_global1_x128)
        if ev.tick_lower <= self.tick < ev.tick_upper:
            self.liquidity += sign * ev.amount
            if self.liquidity < 0:
                raise ValueError("active liquidity went negative")
        return ReplayRecord("mint" if sign > 0 else "burn", ev.block, ev.log_index)

    def _apply_flash(self, ev: FlashEvent) -> ReplayRecord:
        enabled = self.flash_fees_since is not None and ev.ts is not None and ev.ts >= self.flash_fees_since
        lp_fees = [0, 0]
        for z, paid in ((True, ev.paid0), (False, ev.paid1)):
            if paid > 0 and self.liquidity > 0:
                lp_fee = paid - protocol_fee_cut(self.meta.dex, paid, self.fee_protocol, z)
                lp_fees[0 if z else 1] = lp_fee
                growth = mul_div(lp_fee, Q128, self.liquidity)
                if z:
                    self.fee_growth_global0_x128 = (self.fee_growth_global0_x128 + growth) & _MASK256
                else:
                    self.fee_growth_global1_x128 = (self.fee_growth_global1_x128 + growth) & _MASK256
        vf: dict[str, tuple[int, int]] = {}
        if enabled:
            for pid, v in self._virtual.items():
                # Same-price swap-step rule; each virtual position is an independent counterfactual.
                f0 = f1 = 0
                if self.liquidity > 0 and v.sa <= self.sqrt_price_x96 < v.sb:
                    den = self.liquidity + v.liquidity
                    f0, f1 = (fee * v.liquidity // den for fee in lp_fees)
                v.fees0 += f0
                v.fees1 += f1
                vf[pid] = (f0, f1)
        return ReplayRecord("flash", ev.block, ev.log_index, virtual_fees=vf)

    def _apply_swap(self, ev: SwapEvent) -> ReplayRecord:
        if ev.amount0 > 0:
            z = True
        elif ev.amount1 > 0:
            z = False
        else:
            z = ev.sqrt_price_x96 < self.sqrt_price_x96
        out_amt = ev.amount1 if z else ev.amount0           # <= 0
        in_amt = ev.amount0 if z else ev.amount1
        exp = (ev.amount0, ev.amount1, ev.sqrt_price_x96, ev.tick, ev.liquidity)
        res = mode = None
        for name, amount, limit in (("exact_in", in_amt, None), ("exact_in_limit", in_amt, ev.sqrt_price_x96),
                                    ("exact_out", out_amt, None), ("exact_out_limit", out_amt, ev.sqrt_price_x96)):
            try:
                r = self._simulate(z, amount, limit)
            except (ValueError, KeyError, ZeroDivisionError, OverflowError):
                continue
            if (r.amount0, r.amount1, r.sqrt_price_x96, r.tick, r.liquidity) == exp:
                res, mode = r, name
                break
        matched = res is not None
        note = ""
        if not matched:
            mode = "unmatched"
            try:
                res = self._simulate(z, in_amt, ev.sqrt_price_x96)
                got = (res.amount0, res.amount1, res.sqrt_price_x96, res.tick, res.liquidity)
                note = f"swap {ev.block}:{ev.log_index} z={z} expected {exp} replayed {got}"
            except (ValueError, KeyError, ZeroDivisionError, OverflowError) as e:
                res = None
                note = f"swap {ev.block}:{ev.log_index} z={z} expected {exp}; simulate failed: {e!r}"
            self.discrepancies.append(note)
        self.mode_counts[mode] += 1
        self.n_matched += matched
        self.n_unmatched += not matched

        steps = res.steps if res is not None else ()
        g0, g1 = self.fee_growth_global0_x128, self.fee_growth_global1_x128
        for st in steps:
            if z:
                g0 = (g0 + st.fee_growth_delta_x128) & _MASK256
            else:
                g1 = (g1 + st.fee_growth_delta_x128) & _MASK256
            if st.crossed and st.initialized:
                self.ticks.cross(st.tick_next, g0, g1)
        vf: dict[str, tuple[int, int]] = {}
        for pid, v in self._virtual.items():
            f = sum(_step_fee(v, st, z) for st in steps)
            if z:
                v.fees0 += f
            else:
                v.fees1 += f
            vf[pid] = (f, 0) if z else (0, f)
        self.fee_growth_global0_x128, self.fee_growth_global1_x128 = g0, g1
        # force the event's state (identical to the replay when matched)
        self.sqrt_price_x96, self.tick, self.liquidity = ev.sqrt_price_x96, ev.tick, ev.liquidity
        return ReplayRecord("swap", ev.block, ev.log_index, mode, matched, steps, z, vf, note)
