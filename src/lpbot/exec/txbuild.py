"""Transaction CONSTRUCTION for open / rebalance / exit. Builds unsigned `TxPlan`s; nothing here signs or sends.

Conventions
- `deadline` is an absolute unix timestamp (caller picks now + 120 s per architecture spec 5.3).
- `slippage_bps` applies to every minimum (decrease mins, swap amountOutMinimum, mint mins, expected liquidity).
- Approvals are EXACT (the amount the next step spends). They are issued right before the step that needs them.
- The swap leg is sized with the exact-integer v3 liquidity math at `current_sqrt_price` and a LOCAL quote
  (spot price net of the pool fee; no price-impact / tick-crossing). Pass `quote_out(zero_for_one, amount_in) -> int`
  (e.g. built from v3math.simulate_swap or QuoterV2 results) to override it. Everything is later re-checked by preflight.
- Amounts available after exit are taken conservatively: principal at the slippage-reduced minimum plus recorded fees.
"""
from __future__ import annotations

from collections.abc import Callable
from fractions import Fraction
from math import isqrt

from lpbot import v3math
from lpbot.exec import encode
from lpbot.types import Action, Call, Position, PoolMeta, RangeDecision, TxPlan

BPS = 10_000
QuoteFn = Callable[[bool, int], int]


def _minus_bps(x: int, bps: int) -> int:
    return x * (BPS - bps) // BPS


def _band(sqrt_price: int, slippage_bps: int) -> tuple[int, int]:
    """Sqrt-price ends of the price band price x (1 -+ slippage), from the full Q96 squares and rounded OUTWARD
    (C52 review P3): lo^2 <= sp^2 (1 - f) and hi^2 >= sp^2 (1 + f) exactly, so a legal endpoint price is never cut
    off by rounding. Clamped to the pool's sqrt-price domain."""
    sq = sqrt_price * sqrt_price
    lo = isqrt(sq * (BPS - slippage_bps) // BPS)
    n = -(-sq * (BPS + slippage_bps) // BPS)
    hi = isqrt(n)
    hi += hi * hi < n
    return max(lo, v3math.MIN_SQRT_RATIO), min(hi, v3math.MAX_SQRT_RATIO - 1)


def _least_over(pts: list[int], sa: int, sb: int, d0: int, d1: int) -> tuple[int, int, int]:
    """Least amount0 / amount1 / liquidity a mint of (d0, d1) takes at any of `pts`, less 1 bp (rounded down: the pool
    rounds the amounts it takes up, so it never takes less than this)."""
    u0s, u1s, ls = [], [], []
    for sp in pts:
        liq = v3math.get_liquidity_for_amounts(sp, sa, sb, d0, d1)
        a0, a1 = v3math.get_amounts_for_liquidity(sp, sa, sb, liq)
        u0s.append(a0)
        u1s.append(a1)
        ls.append(liq)
    return _minus_bps(min(u0s), 1), _minus_bps(min(u1s), 1), _minus_bps(min(ls), 1)


def _band_mins(sqrt_price: int, sa: int, sb: int, d0: int, d1: int, slippage_bps: int
               ) -> tuple[int, int, int, tuple[int, int]]:
    """Mint minimums as a PRICE tolerance (C52) -> (amount0_min, amount1_min, liquidity_min, (sqrt lo, sqrt hi)).

    The minimums are the least amount0 / amount1 / liquidity a mint of (d0, d1) takes anywhere in the band
    price x (1 +- slippage), less 1 bp. A flat x (1 - slippage) on the amounts at one exact price is far tighter than it
    looks in a narrow range: the binding leg flips with the price, so on 10-19 a +0.0076 % sqrt-price move inside the
    same tick cut the FXIon a 350-tick mint takes to 98.47 % of desired and the 99.5 % minimum reverted it. amount0 is
    non-increasing and amount1 non-decreasing in the price, and liquidity rises then falls, so the least over the band
    is at its ends (the centre is kept for safety).

    amount0_min bounds the price from above only while the band top is below the range top (above it the mint takes no
    token0), amount1_min bounds it from below only while the band bottom is above the range bottom. When the band
    covers BOTH range ends both minimums are 0 and the mint call guards no price at all (C52 review P2: a [-10, 10]
    range at 50 bp let a 171.8 % move through): the band is then narrowed to half way from the price to each range
    end, so both minimums are positive; if they still are not (dust amounts, no liquidity) the mint is refused. The
    returned band is the tolerance actually in force; preflight re-checks the pool price against it before the mint
    is sent (explicit price guard, `expected.mint.sqrt_price_min / max`)."""
    lo, hi = _band(sqrt_price, slippage_bps)
    m0, m1, ml = _least_over([lo, sqrt_price, hi], sa, sb, d0, d1)
    if m0 == 0 and m1 == 0 and sa < sqrt_price < sb:
        lo, hi = max(lo, sa + (sqrt_price - sa) // 2), min(hi, sb - (sb - sqrt_price) // 2)
        m0, m1, ml = _least_over([lo, sqrt_price, hi], sa, sb, d0, d1)
    if (m0 == 0 and m1 == 0) or ml == 0:
        raise ValueError("mint minimums degenerate (no price bound): amounts too small for the range")
    return m0, m1, ml, (lo, hi)


def _addrs(meta: PoolMeta, chains_cfg: dict) -> tuple[dict, str, str]:
    cfg = chains_cfg[meta.chain]
    return cfg, cfg["npm"].lower(), cfg["router"].lower()


def _check_slippage(bps: int) -> None:
    if not 0 <= bps < BPS:
        raise ValueError(f"slippage_bps out of range: {bps}")


def _check_ticks(meta: PoolMeta, lower: int | None, upper: int | None) -> tuple[int, int]:
    if lower is None or upper is None:
        raise ValueError("decision has no tick range")
    if lower >= upper or lower % meta.tick_spacing or upper % meta.tick_spacing:
        raise ValueError(f"ticks {lower},{upper} invalid for spacing {meta.tick_spacing}")
    if lower < v3math.MIN_TICK or upper > v3math.MAX_TICK:
        raise ValueError("ticks outside the allowed range")
    return lower, upper


def local_quote(meta: PoolMeta, sqrt_price: int, zero_for_one: bool, amount_in: int) -> int:
    """Spot-price quote net of the pool fee (floor). No price impact."""
    p = Fraction(sqrt_price * sqrt_price, 1 << 192)          # token1 per token0 (raw)
    phi = Fraction(1_000_000 - meta.fee, 1_000_000)
    out = amount_in * p * phi if zero_for_one else amount_in / p * phi
    return int(out)


def swap_size_to_target(meta: PoolMeta, sqrt_price: int, tick_lower: int, tick_upper: int, a0: int,
                        a1: int) -> tuple[bool | None, int]:
    """How much to swap so that (a0, a1) matches the token ratio the range [tick_lower, tick_upper) needs at `sqrt_price`.

    -> (zero_for_one, amount_in); (None, 0) if no swap is needed. Fee-aware closed form, ignores price impact.
    """
    sa, sb = v3math.get_sqrt_ratio_at_tick(tick_lower), v3math.get_sqrt_ratio_at_tick(tick_upper)
    big_l = 1 << 100
    x, y = v3math.get_amounts_for_liquidity(sqrt_price, sa, sb, big_l)
    p = Fraction(sqrt_price * sqrt_price, 1 << 192)
    if x == 0 and y == 0:
        return None, 0
    f1 = Fraction(y) / (y + x * p)                            # share of value that must sit in token1
    phi = Fraction(1_000_000 - meta.fee, 1_000_000)
    total = a1 + a0 * p
    if a1 < f1 * total:                                       # need more token1: sell token0
        s = (f1 * a0 * p - a1 * (1 - f1)) / (p * (phi * (1 - f1) + f1))
        s = max(0, min(a0, int(s)))
        return (True, s) if s > 0 else (None, 0)
    s = (a1 * (1 - f1) - f1 * p * a0) / ((1 - f1) + f1 * phi)  # need more token0: sell token1
    s = max(0, min(a1, int(s)))
    return (False, s) if s > 0 else (None, 0)


def _approve(token: str, spender: str, amount: int) -> Call:
    return Call(token.lower(), encode.enc_approve(spender, amount))


def _swap_call(meta: PoolMeta, router: str, wallet: str, zero_for_one: bool, amount_in: int, out_min: int) -> Call:
    t_in, t_out = (meta.token0, meta.token1) if zero_for_one else (meta.token1, meta.token0)
    return Call(router, encode.enc_exact_input_single(t_in.address, t_out.address, meta.fee, wallet, amount_in, out_min))


def _mint_parts(meta: PoolMeta, npm: str, wallet: str, lower: int, upper: int, d0: int, d1: int,
                slippage_bps: int, deadline: int, sqrt_price: int | None) -> tuple[list[Call], dict, list[dict]]:
    """approve token0/token1 (exact) + mint. With a price, mins/liquidity_min follow from the liquidity math."""
    approvals: list[dict] = []
    calls: list[Call] = []
    for tok, amt in ((meta.token0.address, d0), (meta.token1.address, d1)):
        if amt > 0:
            calls.append(_approve(tok, npm, amt))
            approvals.append({"token": tok.lower(), "spender": npm, "amount": amt})
    if sqrt_price is not None:
        sa, sb = v3math.get_sqrt_ratio_at_tick(lower), v3math.get_sqrt_ratio_at_tick(upper)
        liq = v3math.get_liquidity_for_amounts(sqrt_price, sa, sb, d0, d1)
        u0, u1 = v3math.get_amounts_for_liquidity(sqrt_price, sa, sb, liq)
        m0, m1, liq_min, band = _band_mins(sqrt_price, sa, sb, d0, d1, slippage_bps)
    else:   # no price known: mins unprotected, preflight must catch problems
        liq, u0, u1, m0, m1, liq_min, band = 0, 0, 0, 0, 0, 0, None
    calls.append(Call(npm, encode.enc_mint(meta.token0.address, meta.token1.address, meta.fee, lower, upper, d0, d1,
                                            m0, m1, wallet, deadline)))
    mint = {"token0": meta.token0.address.lower(), "token1": meta.token1.address.lower(), "fee": meta.fee,
            "tick_lower": lower, "tick_upper": upper, "amount0_desired": d0, "amount1_desired": d1,
            "amount0_min": m0, "amount1_min": m1, "liquidity_expected": liq, "liquidity_min": liq_min,
            "amount0_expected": u0, "amount1_expected": u1, "price_known": sqrt_price is not None}
    if band:
        mint.update(sqrt_price_build=sqrt_price, sqrt_price_min=band[0], sqrt_price_max=band[1])
    return calls, mint, approvals


def _kinds(calls: list[Call]) -> list[str]:
    return [encode.kind_of(c.data) or "?" for c in calls]


def build_open(meta: PoolMeta, chains_cfg: dict, wallet: str, decision: RangeDecision, amount0: int, amount1: int,
               slippage_bps: int, deadline: int, *, current_sqrt_price: int | None = None) -> TxPlan:
    """approve(token0) + approve(token1) + mint. `current_sqrt_price` enables mint minimums / liquidity_min."""
    _check_slippage(slippage_bps)
    if decision.action not in (Action.OPEN, Action.REMINT):
        raise ValueError(f"build_open needs an OPEN/REMINT decision, got {decision.action}")
    lower, upper = _check_ticks(meta, decision.tick_lower, decision.tick_upper)
    if amount0 < 0 or amount1 < 0 or amount0 + amount1 == 0:
        raise ValueError("need a positive amount")
    wallet = wallet.lower()
    _, npm, _router = _addrs(meta, chains_cfg)
    calls, mint, approvals = _mint_parts(meta, npm, wallet, lower, upper, amount0, amount1, slippage_bps, deadline,
                                         current_sqrt_price)
    return TxPlan(meta.chain, tuple(calls), f"open {meta.chain}:{meta.address} ticks [{lower},{upper})",
                  {"wallet": wallet, "pool": f"{meta.chain}:{meta.address}", "kinds": _kinds(calls), "mint": mint,
                   "approvals": approvals, "slippage_bps": slippage_bps, "deadline": deadline})


def _exit_calls(position: Position, npm: str, wallet: str, dec_min0: int, dec_min1: int, deadline: int) -> list[Call]:
    if position.token_id is None:
        raise ValueError("position has no token_id (virtual position?)")
    calls: list[Call] = []
    if position.liquidity > 0:
        calls.append(Call(npm, encode.enc_decrease(position.token_id, position.liquidity, dec_min0, dec_min1, deadline)))
    calls.append(Call(npm, encode.enc_collect(position.token_id, wallet)))
    calls.append(Call(npm, encode.enc_burn(position.token_id)))
    return calls


def _decrease_band_mins(position: Position, sqrt_price: int, slippage_bps: int) -> tuple[int, int, tuple[int, int]]:
    """Decrease minimums as a PRICE tolerance, the mint's C52 pattern on the way out (owner 10-21, package section 7)
    -> (amount0_min, amount1_min, (sqrt lo, sqrt hi)).

    A flat x (1 - slippage) on the amounts at the build price is about one tick of price in a 350-tick range: on 10-21
    00:02Z a one-tick move between build and preflight reverted the decrease ("Price slippage check"). The minimums
    here are the least amount0 / amount1 the position's liquidity releases anywhere in the band
    price x (1 +- slippage), less 1 bp: amount0 is non-increasing and amount1 non-decreasing in the price, so the least
    is at the band ends. When the band covers both range ends both minimums are 0 and the decrease guards no price, so
    the band is narrowed half way from the price to each range end like the mint's (`_band_mins`); at or beyond a range
    edge of a range narrower than the band it is halved until a minimum is positive (C82 review P4). The returned band is
    the tolerance in force; preflight re-checks the pool price against it (`expected.decrease.sqrt_price_min / max`).
    Minimums that are both still 0 (dust liquidity) are refused, as for the mint."""
    sa, sb = v3math.get_sqrt_ratio_at_tick(position.tick_lower), v3math.get_sqrt_ratio_at_tick(position.tick_upper)
    liq = position.liquidity

    def least(lo: int, hi: int) -> tuple[int, int]:
        a = [v3math.get_amounts_for_liquidity(sp, sa, sb, liq) for sp in (lo, sqrt_price, hi)]
        return _minus_bps(min(x[0] for x in a), 1), _minus_bps(min(x[1] for x in a), 1)
    lo, hi = _band(sqrt_price, slippage_bps)
    m0, m1 = least(lo, hi)
    if m0 == 0 and m1 == 0 and sa < sqrt_price < sb:
        lo, hi = max(lo, sa + (sqrt_price - sa) // 2), min(hi, sb - (sb - sqrt_price) // 2)
        m0, m1 = least(lo, hi)
    bps = slippage_bps
    while m0 == 0 and m1 == 0 and bps > 1:      # C82 review P4: at / beyond a range edge of a range narrower than the
        bps //= 2                               # band, halve the band until the leg the position holds is bounded
        lo, hi = _band(sqrt_price, bps)
        m0, m1 = least(lo, hi)
    if m0 == 0 and m1 == 0:
        raise ValueError("decrease minimums degenerate (no price bound): liquidity too small for the range")
    return m0, m1, (lo, hi)


def _released(meta: PoolMeta, position: Position, sqrt_price: int, slippage_bps: int) -> tuple[int, int, int, int]:
    """-> (principal0_min, principal1_min, avail0, avail1): decrease minimums and conservative holdings after collect."""
    sa, sb = v3math.get_sqrt_ratio_at_tick(position.tick_lower), v3math.get_sqrt_ratio_at_tick(position.tick_upper)
    p0, p1 = v3math.get_amounts_for_liquidity(sqrt_price, sa, sb, position.liquidity)
    m0, m1 = _minus_bps(p0, slippage_bps), _minus_bps(p1, slippage_bps)
    return m0, m1, m0 + position.fees0, m1 + position.fees1


def build_rebalance(meta: PoolMeta, chains_cfg: dict, wallet: str, position: Position, decision: RangeDecision,
                    current_sqrt_price: int, slippage_bps: int, deadline: int, *, extra0: int = 0, extra1: int = 0,
                    quote_out: QuoteFn | None = None) -> TxPlan:
    """decrease(all) + collect(max -> wallet) + burn + [approve router + swap to ratio] + approvals + mint.

    `extra0/extra1`: wallet balances (raw) that may be added to the re-mint. Raises ValueError on bad input.
    """
    _check_slippage(slippage_bps)
    if decision.action not in (Action.OPEN, Action.REMINT):
        raise ValueError(f"build_rebalance needs an OPEN/REMINT decision, got {decision.action}")
    lower, upper = _check_ticks(meta, decision.tick_lower, decision.tick_upper)
    wallet = wallet.lower()
    _, npm, router = _addrs(meta, chains_cfg)
    dm0, dm1, a0, a1 = _released(meta, position, current_sqrt_price, slippage_bps)
    a0 += extra0
    a1 += extra1
    calls = _exit_calls(position, npm, wallet, dm0, dm1, deadline)

    approvals: list[dict] = []
    swap_info = None
    zfo, amt = swap_size_to_target(meta, current_sqrt_price, lower, upper, a0, a1)
    if zfo is not None:
        q = (quote_out or (lambda z, a: local_quote(meta, current_sqrt_price, z, a)))(zfo, amt)
        out_min = _minus_bps(q, slippage_bps)
        t_in, t_out = (meta.token0, meta.token1) if zfo else (meta.token1, meta.token0)
        calls.append(_approve(t_in.address, router, amt))
        approvals.append({"token": t_in.address.lower(), "spender": router, "amount": amt})
        calls.append(_swap_call(meta, router, wallet, zfo, amt, out_min))
        swap_info = {"zero_for_one": zfo, "token_in": t_in.address.lower(), "token_out": t_out.address.lower(),
                     "amount_in": amt, "quote_out": q, "amount_out_min": out_min}
        # conservative holdings after the swap: the output side is only guaranteed at amount_out_min
        if zfo:
            a0, a1 = a0 - amt, a1 + out_min
        else:
            a0, a1 = a0 + out_min, a1 - amt
    mint_calls, mint, mint_appr = _mint_parts(meta, npm, wallet, lower, upper, a0, a1, slippage_bps, deadline,
                                              current_sqrt_price)
    calls += mint_calls
    approvals += mint_appr
    return TxPlan(meta.chain, tuple(calls),
                  f"rebalance {meta.chain}:{meta.address} token {position.token_id} -> ticks [{lower},{upper})",
                  {"wallet": wallet, "pool": f"{meta.chain}:{meta.address}", "token_id": position.token_id,
                   "kinds": _kinds(calls), "decrease": {"amount0_min": dm0, "amount1_min": dm1,
                                                       "token0": meta.token0.address.lower(),
                                                       "token1": meta.token1.address.lower()}, "swap": swap_info,
                   "mint": mint, "approvals": approvals, "slippage_bps": slippage_bps, "deadline": deadline})


def exit_target_leg(meta: PoolMeta, chains_cfg: dict) -> bool | None:
    """Which leg is the exit target? -> True if token0 is the target, False if token1, None when it cannot be told.

    Target = the stable leg; else the wrapped-native leg (when the other leg is not stable). The other leg is 'risky'.
    """
    cfg = chains_cfg[meta.chain]
    stables = {s.lower() for s in cfg.get("stables", [])}
    wn = cfg.get("wrapped_native", "").lower()
    t0, t1 = meta.token0.address.lower(), meta.token1.address.lower()
    if t0 in stables and t1 not in stables:
        return True
    if t1 in stables and t0 not in stables:
        return False
    if t0 not in stables and t1 not in stables:
        if t0 == wn and t1 != wn:
            return True
        if t1 == wn and t0 != wn:
            return False
    return None


def build_exit(meta: PoolMeta, chains_cfg: dict, wallet: str, position: Position, current_sqrt_price: int,
               slippage_bps: int, deadline: int, *, swap_to_target: bool = True,
               quote_out: QuoteFn | None = None, band: bool = False) -> TxPlan:
    """decrease(all) + collect + burn + optional swap of the risky leg to the stable / wrapped-native leg.

    `band=True` (the live kill exit, C82): decrease minimums from the price band (`_decrease_band_mins`) with the band
    declared for preflight's price guard, and no swap - the risky leg is sold afterwards from what actually arrived
    (the band minimums are too low to size a swap from). It cannot be combined with `swap_to_target`."""
    _check_slippage(slippage_bps)
    if band and swap_to_target:
        raise ValueError("build_exit(band=True) sizes no swap: pass swap_to_target=False and sell what arrives")
    wallet = wallet.lower()
    _, npm, router = _addrs(meta, chains_cfg)
    dm0, dm1, a0, a1 = _released(meta, position, current_sqrt_price, slippage_bps)
    dband = None
    if band and position.liquidity > 0:
        dm0, dm1, dband = _decrease_band_mins(position, current_sqrt_price, slippage_bps)
    calls = _exit_calls(position, npm, wallet, dm0, dm1, deadline)
    approvals: list[dict] = []
    swap_info = None
    tgt = exit_target_leg(meta, chains_cfg) if swap_to_target else None
    if tgt is not None:
        zfo = not tgt                          # target is token0 -> sell token1 (zero_for_one False)
        amt = a0 if zfo else a1
        if amt > 0:
            q = (quote_out or (lambda z, a: local_quote(meta, current_sqrt_price, z, a)))(zfo, amt)
            out_min = _minus_bps(q, slippage_bps)
            t_in, t_out = (meta.token0, meta.token1) if zfo else (meta.token1, meta.token0)
            calls.append(_approve(t_in.address, router, amt))
            approvals.append({"token": t_in.address.lower(), "spender": router, "amount": amt})
            calls.append(_swap_call(meta, router, wallet, zfo, amt, out_min))
            swap_info = {"zero_for_one": zfo, "token_in": t_in.address.lower(), "token_out": t_out.address.lower(),
                         "amount_in": amt, "quote_out": q, "amount_out_min": out_min}
    dec = {"amount0_min": dm0, "amount1_min": dm1, "token0": meta.token0.address.lower(),
           "token1": meta.token1.address.lower()}
    if dband:
        dec.update(sqrt_price_build=current_sqrt_price, sqrt_price_min=dband[0], sqrt_price_max=dband[1])
    return TxPlan(meta.chain, tuple(calls), f"exit {meta.chain}:{meta.address} token {position.token_id}",
                  {"wallet": wallet, "pool": f"{meta.chain}:{meta.address}", "token_id": position.token_id,
                   "kinds": _kinds(calls), "decrease": dec, "swap": swap_info,
                   "approvals": approvals, "slippage_bps": slippage_bps, "deadline": deadline})


def build_swap(meta: PoolMeta, chains_cfg: dict, wallet: str, zero_for_one: bool, amount_in: int, quote_out: int,
               slippage_bps: int, *, min_out_floor: int = 0) -> TxPlan:
    """approve(router, exact amount_in) + exactInputSingle through `meta`'s pool. `quote_out` should be an exact
    QuoterV2 quote (preflight re-checks the simulated output against it). `min_out_floor` raises amountOutMinimum to
    at least that (C82: the kill exit's build-time anchor, so slippage is not applied twice)."""
    _check_slippage(slippage_bps)
    if amount_in <= 0 or quote_out <= 0:
        raise ValueError("need positive amount_in and quote_out")
    wallet = wallet.lower()
    _, _npm, router = _addrs(meta, chains_cfg)
    out_min = max(_minus_bps(quote_out, slippage_bps), min_out_floor)
    t_in, t_out = (meta.token0, meta.token1) if zero_for_one else (meta.token1, meta.token0)
    calls = [_approve(t_in.address, router, amount_in), _swap_call(meta, router, wallet, zero_for_one, amount_in, out_min)]
    swap_info = {"zero_for_one": zero_for_one, "token_in": t_in.address.lower(), "token_out": t_out.address.lower(),
                 "amount_in": amount_in, "quote_out": quote_out, "amount_out_min": out_min}
    return TxPlan(meta.chain, tuple(calls), f"swap {meta.chain}:{meta.address} {t_in.symbol}->{t_out.symbol}",
                  {"wallet": wallet, "pool": f"{meta.chain}:{meta.address}", "kinds": _kinds(calls), "swap": swap_info,
                   "approvals": [{"token": t_in.address.lower(), "spender": router, "amount": amount_in}],
                   "slippage_bps": slippage_bps})


def build_collect(meta: PoolMeta, chains_cfg: dict, wallet: str, token_id: int) -> TxPlan:
    """collect(all owed fees -> wallet) of an NPM position."""
    wallet = wallet.lower()
    _, npm, _router = _addrs(meta, chains_cfg)
    calls = [Call(npm, encode.enc_collect(token_id, wallet))]
    return TxPlan(meta.chain, tuple(calls), f"collect {meta.chain}:{meta.address} token {token_id}",
                  {"wallet": wallet, "pool": f"{meta.chain}:{meta.address}", "token_id": token_id,
                   "kinds": _kinds(calls), "approvals": []})
