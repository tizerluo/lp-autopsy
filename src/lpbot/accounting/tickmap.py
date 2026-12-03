"""Local tick table replicating UniswapV3Pool's Tick / TickBitmap storage semantics (exact integers)."""
from __future__ import annotations

from lpbot.types import BurnEvent, FullSnapshot, MintEvent

_MASK256 = (1 << 256) - 1


class TickMap:
    """Per-tick liquidity_gross / liquidity_net / feeGrowthOutside0/1 plus the bitmap (word -> 256-bit int).

    Only ticks whose bitmap word was recorded in the snapshot are tracked ("covered" words); a Mint/Burn at a tick in an
    uncovered word is skipped (counted in `untracked_updates`), since its previous gross liquidity is unknown. `extend`
    adds words read later from chain (M4a C18: a pump walked AGT out of its registration window).
    """

    def __init__(self, tick_spacing: int, bitmap: dict[int, int], gross: dict[int, int], net: dict[int, int],
                 fg_out0: dict[int, int], fg_out1: dict[int, int]):
        self.tick_spacing = tick_spacing
        self.bitmap: dict[int, int] = bitmap
        self.liquidity_gross: dict[int, int] = gross
        self.liquidity_net: dict[int, int] = net
        self._out0, self._out1 = fg_out0, fg_out1
        self.covered_words: frozenset[int] = frozenset(bitmap)
        self.untracked_updates = 0

    @classmethod
    def from_snapshot(cls, snap: FullSnapshot, tick_spacing: int) -> "TickMap":
        gross, net, o0, o1 = {}, {}, {}, {}
        for t, info in snap.ticks.items():
            if info.initialized and info.liquidity_gross > 0:
                gross[t], net[t] = info.liquidity_gross, info.liquidity_net
                o0[t], o1[t] = info.fee_growth_outside0_x128, info.fee_growth_outside1_x128
        return cls(tick_spacing, dict(snap.bitmap), gross, net, o0, o1)

    # ------------------------------------------------------------------ queries
    def fee_growth_outside(self, tick: int) -> tuple[int, int]:
        return self._out0[tick], self._out1[tick]

    def is_initialized(self, tick: int) -> bool:
        return tick in self.liquidity_gross

    def covers(self, tick: int) -> bool:
        return ((tick // self.tick_spacing) >> 8) in self.covered_words

    def edge_distance(self, tick: int) -> int:
        """Ticks from `tick` to the nearest uncovered word on either side (0 when tick's own word is uncovered)."""
        w = (tick // self.tick_spacing) >> 8
        if w not in self.covered_words:
            return 0
        lo, hi = w, w
        while lo - 1 in self.covered_words:
            lo -= 1
        while hi + 1 in self.covered_words:
            hi += 1
        span = 256 * self.tick_spacing
        return min(tick - lo * span, (hi + 1) * span - tick)

    def extend(self, bitmap: dict[int, int], ticks: dict) -> list[int]:
        """Cover more words from an on-chain read (bitmap word -> bits, tick -> TickInfo) taken at a block the replay has
        fully applied and not passed. Words already covered keep their replayed state; returns the added word indexes."""
        new = sorted(w for w in bitmap if w not in self.covered_words)
        for w in new:
            self.bitmap[w] = bitmap[w]
        for t, info in ticks.items():
            if ((t // self.tick_spacing) >> 8) in new and info.initialized and info.liquidity_gross > 0:
                self.liquidity_gross[t], self.liquidity_net[t] = info.liquidity_gross, info.liquidity_net
                self._out0[t], self._out1[t] = info.fee_growth_outside0_x128, info.fee_growth_outside1_x128
        self.covered_words = self.covered_words | frozenset(new)
        return new

    # ------------------------------------------------------------------ mutation
    def _flip(self, tick: int) -> None:
        c = tick // self.tick_spacing
        self.bitmap[c >> 8] = self.bitmap.get(c >> 8, 0) ^ (1 << (c & 255))

    def update(self, tick: int, delta: int, upper: bool, current_tick: int, fg0: int, fg1: int) -> bool:
        """Tick.update: returns True if the tick flipped between initialized and uninitialized."""
        if delta == 0:
            return False
        if not self.covers(tick):
            self.untracked_updates += 1
            return False
        before = self.liquidity_gross.get(tick, 0)
        after = before + delta
        if after < 0:
            raise ValueError(f"tick {tick}: liquidity_gross would go negative ({before} {delta:+d})")
        if before == 0:
            if tick <= current_tick:
                self._out0[tick], self._out1[tick] = fg0, fg1
            else:
                self._out0[tick], self._out1[tick] = 0, 0
            self.liquidity_net[tick] = 0
        self.liquidity_net[tick] += -delta if upper else delta
        if after == 0:
            for d in (self.liquidity_gross, self.liquidity_net, self._out0, self._out1):
                d.pop(tick, None)
            self._flip(tick)
            return True
        self.liquidity_gross[tick] = after
        if before == 0:
            self._flip(tick)
            return True
        return False

    def apply_mint(self, ev: MintEvent, current_tick: int, fg0: int, fg1: int) -> None:
        self.update(ev.tick_lower, ev.amount, False, current_tick, fg0, fg1)
        self.update(ev.tick_upper, ev.amount, True, current_tick, fg0, fg1)

    def apply_burn(self, ev: BurnEvent, current_tick: int, fg0: int, fg1: int) -> None:
        self.update(ev.tick_lower, -ev.amount, False, current_tick, fg0, fg1)
        self.update(ev.tick_upper, -ev.amount, True, current_tick, fg0, fg1)

    def cross(self, tick: int, fg0: int, fg1: int) -> int:
        """Tick.cross: flip feeGrowthOutside against the globals; returns liquidity_net."""
        self._out0[tick] = (fg0 - self._out0[tick]) & _MASK256
        self._out1[tick] = (fg1 - self._out1[tick]) & _MASK256
        return self.liquidity_net[tick]


def band_depth(tm: TickMap, tick: int, liquidity: int, half_ticks: int) -> float:
    """Average active liquidity over the price band [tick - half_ticks, tick + half_ticks] (a step function of tick:
    `liquidity` holds at the current tick, crossing an initialized tick t upward adds liquidity_net[t], moving below an
    initialized tick t <= tick subtracts it). Measures the depth an exit actually trades through, so a wall that
    migrates a few ticks with the price does not read as a liquidity pull (M4a C4, events E1/E4/E5)."""
    if half_ticks <= 0:
        return float(liquidity)
    lo, hi = tick - half_ticks, tick + half_ticks
    inband = [t for t in tm.liquidity_net if lo < t <= hi]
    up = sorted(t for t in inband if t > tick)
    down = sorted((t for t in inband if t <= tick), reverse=True)
    acc, cur, prev = 0.0, liquidity, tick
    for t in up:
        acc += max(cur, 0) * (t - prev)
        cur += tm.liquidity_net[t]
        prev = t
    acc += max(cur, 0) * (hi - prev)
    cur, prev = liquidity, tick
    for t in down:
        acc += max(cur, 0) * (prev - t)
        cur -= tm.liquidity_net[t]
        prev = t
    acc += max(cur, 0) * (prev - lo)
    return acc / (2 * half_ticks)
