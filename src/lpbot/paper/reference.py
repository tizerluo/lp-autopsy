"""Independent pro-rata reference simulator for PA2 (architecture spec §6.2), derived from the frozen M1 `possim` logic but driven
by an explicit range schedule instead of its own re-mint rules.  It shares NO code with the engine/ledger (no replayer,
no ticks, no exact quotes): float sqrtP, fee = swap LP fee USD x L/(Lpool+L) when the post-swap price is inside the
range, rebalance cost = |a| x (fee tier + 2a/virtual) + gas, HODL = the (original) deposit basket.

Schedule semantics: an entry (T, sqrt_lower, sqrt_upper) is applied AFTER every swap row with ts <= T and before the
first row with ts > T.  The first entry opens the position (capital in the target ratio, no cost, as possim's first
re-mint); later entries re-mint (swap cost + gas).  With strictly increasing row timestamps the schedule of possim's
own daily mode reproduces possim exactly (tests).
"""
from __future__ import annotations

import math

import numpy as np

from lpbot.paper.ledger import BookKey


def _amounts(L: float, s: float, sa: float, sb: float) -> tuple[float, float]:
    """Token amounts (raw units) of liquidity L at sqrt price s in [sa, sb] (v3 formulas, floats)."""
    if sb == math.inf:
        return L / s, L * (s - sa)
    sc = min(max(s, sa), sb)
    return L * (1 / sc - 1 / sb), L * (sc - sa)


def simulate_schedule(ts, sp, fee_usd, Lpool, u1, capital, schedule, fee_tier, gas_usd, hodl_amounts=None) -> dict:
    """Pro-rata simulation of one position following `schedule` over the swap rows (ts, sp, fee_usd, Lpool, u1).

    ts: seconds (non-decreasing); sp: float sqrtP after each swap (raw token1/token0); fee_usd: LP fee of the swap in USD;
    Lpool: active pool liquidity at the swap; u1: USD per raw token1; capital USD; schedule: [(ts, sqrt_lower,
    sqrt_upper)] sorted by ts; fee_tier as a fraction (e.g. 0.0025); gas_usd per re-mint,
    either a constant or a callable of the scheduled action timestamp.
    hodl_amounts: optional (token0_raw, token1_raw) basket for the HODL leg (default: the first deposit).
    Returns possim's dict: pnl, fees, costs, rebalances, in_range_share, net_vs_hodl, hodl_pnl, divergence_ex_costs.
    """
    ts = np.asarray(ts, dtype=float)
    sp = np.asarray(sp, dtype=float)
    fee_usd = np.asarray(fee_usd, dtype=float)
    Lpool = np.asarray(Lpool, dtype=float)
    u1 = np.asarray(u1, dtype=float)
    n = len(sp)
    if n == 0 or not schedule:
        raise ValueError("need swap rows and a schedule")
    P = sp * sp
    sched = sorted(schedule, key=lambda e: e[0])
    k = 0

    L = sa = sb = 0.0
    hq0 = hq1 = 0.0
    have = False
    fees = costs = 0.0
    rebal = inr = 0

    def fit(i: int, value_usd: float, lo: float, hi: float):
        x, y = _amounts(1.0, sp[i], lo, hi)
        v = (x * P[i] + y) * u1[i]
        return value_usd / v, x * P[i] * u1[i] / v

    for i in range(n):
        if have and i > 0:
            if sa <= sp[i] <= sb:
                fees += fee_usd[i] * (L / (Lpool[i] + L))
                inr += 1
        # apply every entry that falls before the next row (all remaining ones after the last row)
        while k < len(sched) and (i == n - 1 or sched[k][0] < ts[i + 1]):
            action_ts, lo, hi = sched[k]
            k += 1
            if not have:
                L, tgt0 = fit(i, capital, lo, hi)
                sa, sb = lo, hi
                hq0, hq1 = _amounts(L, sp[i], sa, sb)
                have = True
                continue
            x, y = _amounts(L, sp[i], sa, sb)
            val = (x * P[i] + y) * u1[i]
            cur0 = x * P[i] * u1[i] / val if val > 0 else 0.5
            _, tgt0 = fit(i, val, lo, hi)
            a = abs(cur0 - tgt0) * val
            virt = 2 * Lpool[i] * sp[i] * u1[i]
            gas = gas_usd(action_ts) if callable(gas_usd) else gas_usd
            c = a * (fee_tier + (2 * a / virt if virt > 0 else 0.01)) + gas
            costs += c
            rebal += 1
            L, _ = fit(i, val - c, lo, hi)
            sa, sb = lo, hi
    if not have:
        raise ValueError("schedule never applied (first entry after the last swap row?)")
    x, y = _amounts(L, sp[-1], sa, sb)
    final = (x * P[-1] + y) * u1[-1]
    if hodl_amounts is not None:
        hq0, hq1 = float(hodl_amounts[0]), float(hodl_amounts[1])
    hodl = (hq0 * P[-1] + hq1) * u1[-1]
    return {"pnl": final + fees - capital, "fees": fees, "costs": costs, "rebalances": rebal,
            "in_range_share": inr / max(1, n - 1), "net_vs_hodl": final + fees - hodl,
            "hodl_pnl": hodl - capital, "divergence_ex_costs": final - hodl + costs}


# ----------------------------------------------------------------------------- PA2
PA2_RATIO = 1.5
PA2_SMALL = 0.6          # |reference| below this (% of capital per week) -> absolute rule
PA2_ABS = 0.3            # absolute difference allowed (% of capital per week)


def _tick_sqrt(tick: int) -> float:
    return 1.0001 ** (tick / 2.0)


def pa2_verdict(engine_net: float, ref_net: float, capital: float) -> dict:
    """§6.2 PA2: pass if engine/reference in [1/1.5, 1.5]; when |reference| < 0.6 % of capital use |difference| <= 0.3 %
    of capital instead (thresholds are applied to the window's own net, not rescaled to a week)."""
    diff = engine_net - ref_net
    ref_pct = ref_net / capital * 100.0 if capital > 0 else float("nan")
    abs_pct = abs(diff) / capital * 100.0 if capital > 0 else float("nan")
    ratio = engine_net / ref_net if ref_net != 0 else float("inf") if engine_net != 0 else 1.0
    if abs(ref_pct) < PA2_SMALL:
        rule, ok = "absolute", abs_pct <= PA2_ABS
    else:
        rule, ok = "ratio", (1.0 / PA2_RATIO <= ratio <= PA2_RATIO)
    return {"rule": rule, "pass": bool(ok), "ratio": ratio, "abs_diff": diff, "abs_diff_pct": abs_pct,
            "reference_pct": ref_pct, "engine_pct": engine_net / capital * 100.0 if capital > 0 else float("nan")}


def reconcile_book(engine, key: BookKey, a: int, b: int) -> dict:
    """Engine net vs reference net (USD) for one book over [a, b]. Skipped (applicable False) when the book exited, was
    never open in the window, or the engine saw fewer than one swap."""
    book = engine.ledger.books[key]
    out = {"key": tuple(key), "a": a, "b": b, "applicable": False}
    if book.state == "pending" or not book.marks:
        out["why"] = "book never opened"
        return out
    m_a = book.mark_at(a) or book.marks[0]
    a = m_a.ts                                   # the window starts at a stored mark
    m_b = engine.book_mark(key, b)
    if any(a <= t <= b for t in book.exit_times) or book.state == "idle" or book.idle_at(a):
        out["why"] = "exit inside the window (reference cannot model risk exits)"
        return out
    if m_b is None or m_b.ts <= a:
        out["why"] = "empty window"
        return out
    b = m_b.ts
    rows = engine.swap_series(key.pool, a, b)
    tier = engine.ctx[key.pool].meta.fee / 1e6
    ts = [a] + [r[0] for r in rows]
    sp = [m_a.sp] + [r[1] for r in rows]
    fee = [0.0] + [r[2] for r in rows]
    lpool = [float(m_a.liq)] + [float(r[3]) for r in rows]
    u1 = [m_a.u1] + [r[4] for r in rows]
    sched = [(t, _tick_sqrt(lo), _tick_sqrt(hi)) for t, lo, hi in engine.range_schedule(key, a, b)]
    capital = m_a.holdings
    ref = simulate_schedule(ts, sp, fee, lpool, u1, capital, sched, tier,
                            lambda at: engine.ledger.gas_for(engine.ctx[key.pool], at),
                            hodl_amounts=(book.deposit0, book.deposit1))
    # Same footing as the engine: the reference starts from the engine's holdings at `a` (capital) while the HODL basket is
    # the book's ORIGINAL deposit, so   net = pnl - (hodl_b - hodl_a)   with hodl_a taken from the engine's mark.
    hodl_end = ref["hodl_pnl"] + capital
    ref_net = ref["pnl"] - (hodl_end - m_a.hodl)
    eng_net = (m_b.equity - m_a.equity) - (m_b.hodl - m_a.hodl)
    out.update(applicable=True, a=a, b=b, capital=capital, engine_net=eng_net, reference_net=ref_net,
               engine_fees=m_b.fees - m_a.fees, reference_fees=ref["fees"],
               engine_costs=m_b.costs - m_a.costs, reference_costs=ref["costs"],
               rebalances_engine=len(sched) - 1, rebalances_reference=ref["rebalances"], n_swaps=len(rows))
    return out


def reconcile_pa2(engine, book_keys, week) -> dict:
    """PA2 over a set of books (the portfolio's primary-arm books). `week` = week start ts (window = the Monday-to-Monday
    week clipped to [engine start, engine now]) or an explicit (a, b). Returns
    {pass, applicable, rule, ratio, abs_diff, engine_net, reference_net, capital, per_book: [...], window}."""
    if isinstance(week, tuple):
        a, b = week
    else:
        a, b = int(week), min(int(week) + 7 * 86400, engine.now)
    a = max(a, engine.start_ts)
    per = [reconcile_book(engine, k, a, b) for k in book_keys]
    use = [p for p in per if p["applicable"]]
    res = {"window": (a, b), "per_book": per, "applicable": bool(use)}
    if not use:
        res.update({"pass": None, "rule": None, "ratio": None, "abs_diff": None, "engine_net": 0.0, "reference_net": 0.0,
                    "capital": 0.0})
        return res
    eng = sum(p["engine_net"] for p in use)
    ref = sum(p["reference_net"] for p in use)
    cap = sum(p["capital"] for p in use)
    res.update(pa2_verdict(eng, ref, cap))
    res.update(engine_net=eng, reference_net=ref, capital=cap)
    return res
