"""Position-accurate passive LP simulator (owner metric: net yield vs deposited-token HODL).

net = fees captured (pro-rata vs pool active L; only while post-swap price is in range)
    + position value vs holding the deposited tokens (realized divergence loss)
    - rebalance swap cost (fee tier + constant-L impact) - gas.
HODL (directional) PnL is reported separately = the drawdown the yield must cover.
Strategies are pre-declared (no best-of-grid selection):
  daily_k : every 24h re-mint at +-k*sigma_daily around the current price
  exit_k1 : re-mint at +-1*sigma_daily when out of range, 1h cooldown
  full    : full range, never touched
"""
import math
import numpy as np


def _amounts(L, s, sa, sb):
    if sb == math.inf:
        return L / s, L * (s - sa)
    sc = min(max(s, sa), sb)
    return L * (1 / sc - 1 / sb), L * (sc - sa)


def _range(s, w):
    if w is None:
        return 0.0, math.inf
    w = min(w, 0.95)
    return s * math.sqrt(1 - w), s * math.sqrt(1 + w)


def simulate(ts, sp, fee_usd, Lpool, u1, capital, width, mode, fee_tier, gas_usd,
             cooldown_s=3600.0, period_s=86400.0, lazy_frac=None):
    n = len(sp)
    P = sp * sp

    def remint(i, value_usd):
        """Re-mint at index i; returns L, sa, sb and the swap cost paid."""
        sa, sb = _range(sp[i], width(i) if callable(width) else width)
        x, y = _amounts(1.0, sp[i], sa, sb)
        v = (x * P[i] + y) * u1[i]
        return value_usd / v, sa, sb, x * P[i] * u1[i] / v

    L, sa, sb, f0 = remint(0, capital)
    hq0, hq1 = _amounts(L, sp[0], sa, sb)
    fees = costs = 0.0
    rebal = inr = 0
    t_last = ts[0]
    for i in range(1, n):
        s = sp[i]
        inside = sa <= s <= sb
        if inside:
            fees += fee_usd[i] * (L / (Lpool[i] + L))
            inr += 1
        due = (mode == "daily" and ts[i] - t_last >= period_s) or \
              (mode == "exit" and not inside and ts[i] - t_last >= cooldown_s)
        if due and lazy_frac is not None and inside:
            # lazy daily: skip the re-mint while price is still within lazy_frac of the half-width from centre
            centre = math.sqrt(sa * sb)
            if abs(math.log(s / centre)) <= lazy_frac * math.log(sb / centre):
                t_last = ts[i]
                due = False
        if due and width is not None:
            x, y = _amounts(L, s, sa, sb)
            val = (x * P[i] + y) * u1[i]
            cur0 = x * P[i] * u1[i] / val if val > 0 else 0.5
            L2, sa2, sb2, tgt0 = remint(i, val)
            a = abs(cur0 - tgt0) * val
            virt = 2 * Lpool[i] * s * u1[i]
            c = a * (fee_tier + (2 * a / virt if virt > 0 else 0.01)) + gas_usd
            costs += c
            rebal += 1
            L, sa, sb, _ = remint(i, val - c)
            t_last = ts[i]
    x, y = _amounts(L, sp[-1], sa, sb)
    final = (x * P[-1] + y) * u1[-1]
    hodl = (hq0 * P[-1] + hq1) * u1[-1]
    return {"pnl": final + fees - capital, "fees": fees, "costs": costs, "rebalances": rebal,
            "in_range_share": inr / max(1, n - 1), "net_vs_hodl": final + fees - hodl,
            "hodl_pnl": hodl - capital, "divergence_ex_costs": final - hodl + costs}


def grid(ts, sp, fee_usd, Lpool, u1, fee_tier, sigma_d, capital=1000.0, gas_usd=0.05):
    days = (ts[-1] - ts[0]) / 86400
    ann = 365 / days / capital * 100
    sig = max(sigma_d or 0.0, 2e-4)
    plan = [("daily_k0.25", .25 * sig, "daily"), ("daily_k0.5", .5 * sig, "daily"),
            ("daily_k1", sig, "daily"), ("daily_k2", 2 * sig, "daily"),
            ("exit_k1", sig, "exit"), ("full", None, "static")]
    out = {}
    for name, w, mode in plan:
        r = simulate(ts, sp, fee_usd, Lpool, u1, capital, w, mode, fee_tier, gas_usd)
        out[name] = {**r, "half_width": w, "net_yield_apr_pct": r["net_vs_hodl"] * ann,
                     "fee_apr_pct": r["fees"] * ann, "cost_apr_pct": r["costs"] * ann,
                     "hodl_apr_pct": r["hodl_pnl"] * ann}
    return out


def tight_potential(fee_usd, Lpool, sp, u1, days, half_widths=(1e-4, 5e-4, 2e-3)):
    """In-range fee APR of a tight band IF it stayed in range (upper bound, no sim)."""
    virt = 2 * Lpool * sp * u1
    y_virt = float(np.sum(fee_usd / np.maximum(virt, 1e-30))) / days  # per unit virtual value per day
    res = {}
    for w in half_widths:
        sa, sb = math.sqrt(1 - w), math.sqrt(1 + w)
        real = 2 - sa - 1 / sb
        res[f"pm{w*100:g}%"] = y_virt * (2 / real) * 365 * 100
    return res
