"""Shared data types — the contract between work packages.

Conventions (all WPs):
- Chain math is exact integer math (Python int): sqrtPriceX96, liquidity, feeGrowth*X128, token raw amounts.
- USD accounting is float. Never mix: convert raw -> float only at the accounting edge.
- Addresses are lowercase 0x-prefixed hex strings.
- Price P = token1_raw / token0_raw; ticks follow Uniswap v3 (P = 1.0001**tick).
- Timestamps are unix seconds (int). Blocks are chain-native L2 block numbers.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

Dex = Literal["pcs_v3", "uni_v3", "uni_v4", "pcs_infinity_cl"]
Chain = Literal["bsc", "robinhood"]


@dataclass(frozen=True)
class TokenMeta:
    address: str
    symbol: str
    decimals: int


@dataclass(frozen=True)
class PoolMeta:
    chain: Chain
    address: str
    dex: Dex
    token0: TokenMeta
    token1: TokenMeta
    fee: int                 # swap fee in pips (1e-6), e.g. 2500 = 0.25%
    tick_spacing: int
    fee_protocol: int        # raw slot0.feeProtocol (uni: uint8 two 4-bit denominators; pcs: uint32 two 16-bit shares in 1e-4)

    @property
    def lp_fee_share(self) -> tuple[float, float]:
        """Fraction of the swap fee kept by LPs, for (token0-in swaps, token1-in swaps).

        uni_v3: protocol takes 1/d where d = feeProtocol % 16 (token0) and feeProtocol >> 4 (token1); d == 0 -> none.
        pcs_v3: protocol takes p/10000 where p = feeProtocol % 65536 (token0) and feeProtocol >> 16 (token1).
        Note feeGrowthGlobal on-chain is already net of protocol fees.
        """
        if self.dex == "uni_v3":
            d0, d1 = self.fee_protocol % 16, self.fee_protocol >> 4
            return (1 - (1 / d0 if d0 else 0.0), 1 - (1 / d1 if d1 else 0.0))
        if self.dex in ("uni_v4", "pcs_infinity_cl"):
            # Packed uint24 protocolFee: low 12 bits = zeroForOne pips, high 12 bits = oneForZero pips (out of 1e6).
            p0, p1 = self.fee_protocol & 0xFFF, (self.fee_protocol >> 12) & 0xFFF
            if 0 < self.fee < 1_000_000:
                return (max(0.0, 1.0 - p0 / self.fee), max(0.0, 1.0 - p1 / self.fee))
            return (1.0, 1.0)
        p0, p1 = self.fee_protocol % 65536, self.fee_protocol >> 16
        return (1 - p0 / 10000, 1 - p1 / 10000)


# ----------------------------------------------------------------------------- events
@dataclass(frozen=True)
class SwapEvent:
    block: int
    log_index: int
    tx: str
    amount0: int             # pool perspective: + = into pool
    amount1: int
    sqrt_price_x96: int      # after the swap
    liquidity: int           # active liquidity after the swap
    tick: int                # after the swap
    ts: int | None = None    # may be interpolated from checkpoints (see fixtures README)
    protocol_fees0: int = 0  # pcs_v3 only (cumulative pool protocol fees, informational)
    protocol_fees1: int = 0


@dataclass(frozen=True)
class MintEvent:
    block: int
    log_index: int
    tx: str
    owner: str
    tick_lower: int
    tick_upper: int
    amount: int              # liquidity
    amount0: int
    amount1: int
    ts: int | None = None


@dataclass(frozen=True)
class BurnEvent:
    block: int
    log_index: int
    tx: str
    owner: str
    tick_lower: int
    tick_upper: int
    amount: int              # liquidity removed
    amount0: int
    amount1: int
    ts: int | None = None


PoolEvent = SwapEvent | MintEvent | BurnEvent


# ----------------------------------------------------------------------------- state
@dataclass(frozen=True)
class TickInfo:
    liquidity_gross: int
    liquidity_net: int
    fee_growth_outside0_x128: int
    fee_growth_outside1_x128: int
    initialized: bool


@dataclass(frozen=True)
class PoolState:
    """Atomic pool state at the END of `block` (eth_call semantics)."""
    block: int
    ts: int
    sqrt_price_x96: int
    tick: int
    liquidity: int
    fee_growth_global0_x128: int
    fee_growth_global1_x128: int
    fee_protocol: int


@dataclass(frozen=True)
class QuoteCase:
    """QuoterV2.quoteExactInputSingle result recorded at the same block as a FullSnapshot."""
    zero_for_one: bool
    amount_in: int
    amount_out: int | None   # None = quoter reverted
    sqrt_price_after: int | None
    ticks_crossed: int | None


@dataclass(frozen=True)
class FullSnapshot:
    state: PoolState
    bitmap: dict[int, int]           # word index (int16) -> 256-bit word
    ticks: dict[int, TickInfo]       # every initialized tick inside the bitmap words
    quotes: tuple[QuoteCase, ...] = ()


# ----------------------------------------------------------------------------- strategy / positions
class Action(str, Enum):
    HOLD = "hold"
    OPEN = "open"
    REMINT = "remint"
    EXIT = "exit"        # risk-driven, issued by the risk layer, never by strategy


@dataclass(frozen=True)
class RangeDecision:
    action: Action
    tick_lower: int | None
    tick_upper: int | None
    sigma_daily: float | None        # lagged estimate used (pool-price log units)
    half_width: float | None         # fractional half-width after snapping
    reason: str


@dataclass
class Position:
    """A (virtual or real) concentrated-liquidity position. Mutable: owned by the paper engine / exec layer."""
    slot: str
    pool: str
    tick_lower: int
    tick_upper: int
    liquidity: int
    opened_block: int
    opened_ts: int
    deposit0: int                    # raw token amounts put in at open (for HODL benchmark)
    deposit1: int
    fees0: int = 0                   # accrued, uncollected (raw)
    fees1: int = 0
    is_virtual: bool = True
    token_id: int | None = None      # NPM tokenId for real positions


# ----------------------------------------------------------------------------- risk
class GateStatus(str, Enum):
    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    REVIEW = "REVIEW"


@dataclass(frozen=True)
class GateResult:
    name: str
    status: GateStatus
    detail: str = ""
    value: float | None = None


class KillLevel(str, Enum):
    NONE = "none"
    FREEZE = "freeze"          # no new actions, keep position (ops / anchor deviation)
    NO_REMINT = "no_remint"    # keep position, block re-mints
    EXIT_SLOT = "exit_slot"    # exit this slot to stable, cooldown
    HALT_ALL = "halt_all"      # exit everything, stop, wait for owner


@dataclass(frozen=True)
class KillEvent:
    ts: int
    slot: str | None
    trigger: str               # config key of the rule that fired
    level: KillLevel
    value: float | None
    threshold: float | None
    detail: str = ""


# ----------------------------------------------------------------------------- exec (dust stage)
@dataclass(frozen=True)
class Call:
    to: str
    data: str                  # 0x calldata
    value: int = 0


@dataclass(frozen=True)
class TxPlan:
    chain: Chain
    calls: tuple[Call, ...]
    description: str
    expected: dict = field(default_factory=dict)   # e.g. {"amount_out_min": ..., "liquidity_min": ...}


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    block: int
    gas_estimate: int | None
    outputs: dict
    reasons: tuple[str, ...] = ()
