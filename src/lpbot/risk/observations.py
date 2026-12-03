"""Observation dataclasses: everything the kill switch consumes (produced by WP3 feeds / WP6 paper engine).

Conventions: timestamps are unix seconds; every `*_points` / series is a list of (ts, value) sorted or unsorted
(the kill switch sorts a copy). Fractions are plain fractions (0.08 = 8%), never percent, except `top10_pct`
which is the top-10 holder share in percent points.
"""
from __future__ import annotations

from dataclasses import dataclass, field

Point = tuple[int, float]


@dataclass
class TokenStatus:
    """Risky-token flags for one slot (gates.token_status / sell_tax_estimate feed these)."""
    paused: bool = False
    frozen: bool = False                    # transfers frozen for the token / our wallet / the pool
    blacklisted: bool = False               # pool or our wallet hit a blacklist
    implementation_changed: bool = False    # EIP-1967 impl/admin/code hash differs from the baseline
    sell_tax: float | None = None           # simulated sell tax as a fraction (None = unknown)


@dataclass
class SlotObs:
    slot: str
    klass: str                              # "stock" | "meme"
    chain: str = ""
    prices: list[Point] = field(default_factory=list)       # risky-token USD price points
    exit_cost_bps: float | None = None      # current full-position exit quote cost
    exit_cost_over_since: int | None = None  # ts since which the cost exceeded the no-remint threshold (optional;
    #                                          the kill switch tracks it itself when None)
    exit_cost_ts: int | None = None         # when exit_cost_bps was QUOTED (an injected hourly reading); None = computed
    #                                          at this evaluation (C89: the exit timer then runs on reading times)
    token: TokenStatus = field(default_factory=TokenStatus)
    top10_pct: list[Point] = field(default_factory=list)   # top-10 holder share (percent points), meme only
    tvl: list[Point] = field(default_factory=list)          # pool TVL (USD) points
    active_liq: list[Point] = field(default_factory=list)   # (ts, active in-range liquidity) step samples; the kill
    #                                                         switch needs history covering baseline_window_s
    anchor_dev: list[Point] = field(default_factory=list)   # (ts, relative price deviation vs sister pool), stock only
    stable: str | None = None               # key into PortfolioObs.stable_prices of the stable this slot exits into


@dataclass
class PortfolioObs:
    equity: list[Point] = field(default_factory=list)       # total USD incl. directional legs
    stable_prices: dict[str, float] = field(default_factory=dict)       # stable key -> USD price
    feed_last_update: dict[str, int] = field(default_factory=dict)      # chain -> ts of last feed update
    rpc_price_disagreement: dict[str, float] = field(default_factory=dict)  # chain -> |p_a/p_b - 1|
    gas_price: dict[str, float] = field(default_factory=dict)           # chain -> current gas price
    gas_baseline: dict[str, float] = field(default_factory=dict)        # chain -> normal gas price

    def gas_ratio(self, chain: str) -> float | None:
        base = self.gas_baseline.get(chain)
        cur = self.gas_price.get(chain)
        if not base or cur is None:
            return None
        return cur / base


@dataclass
class Observations:
    slots: dict[str, SlotObs] = field(default_factory=dict)
    portfolio: PortfolioObs = field(default_factory=PortfolioObs)
