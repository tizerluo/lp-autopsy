"""Pure shadow discovery features; never selects runner candidates or performs reads.

Symbol matches are unverified naming hints, not proof of a token's issuer, backing
or contract identity. The wash score describes a five-factor trading shape; it is
not a finding that transactions are wash trades. Missing required factors never
receive a score assembled from the remaining factors.
Only explicit removed=False samples with a complete, strictly decoded v3 ABI
body can contribute to wash features; any bad sample leaves its whole pool unscored.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from eth_abi import decode
from eth_abi.exceptions import DecodingError

from lpbot.chain.abi import T_SWAP_PCS, T_SWAP_UNI
from lpbot.rotation.onchain_universe import APR_CAP_MULTIPLIER, APR_METHOD, sigma_from_snapshots
from lpbot.v3math.tickmath import MAX_TICK, MIN_TICK


DAY_S = 24 * 3600
MIN_HISTORY_SPAN_S = 22 * 3600
MIN_HISTORY_POINTS = 8
MAX_HISTORY_GAP_S = 4 * 3600
MAX_HISTORY_AGE_S = 3 * 3600
LOW_SIGMA = 0.03
LOW_PRICE_WIDTH = 0.05
MIN_WASH_SAMPLES = 20
MIN_STEADY_SAMPLES = 20
MIN_MEME_SAMPLES = 20
# Heuristic scales only, not chain rules, eligibility gates or proof of manipulation.
TURNOVER_SATURATION = 50.0
WIDTH_ZERO_SCORE = 0.10
TOP_FROM_COUNT = 5

STABLE_SYMBOLS = frozenset({"USDG", "USDC", "USDT", "SUSD", "USD1", "FDUSD", "DAI", "USDE", "PYUSD", "USDT0", "BSC-USD"})
MAJOR_SYMBOLS = frozenset({"WETH", "ETH", "WBNB", "BNB", "BTCB", "BTC", "WBTC", "CAKE", "SOL", "WSOL", "XRP"})
STOCK_TICKERS = frozenset({
    "NVDA", "TSLA", "AAPL", "META", "CRCL", "MSTR", "GME", "AMC", "INTC", "RBLX", "HOOD", "COIN", "AMZN",
    "GOOGL", "GOOG", "MSFT", "PLTR", "HIMS", "AMD", "NFLX", "SPCX", "SPY", "FXI", "QQQ", "IWM", "DIA",
    "EEM", "EFA", "TLT", "GLD", "SLV", "VOO", "IVV", "VTI", "ARKK", "SOXX", "SMH", "HYG", "XLK", "XLF", "XLE", "XLV",
})
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_SWAP_ABI = {
    T_SWAP_UNI.lower(): ("int256", "int256", "uint160", "uint128", "int24"),
    T_SWAP_PCS.lower(): ("int256", "int256", "uint160", "uint128", "int24", "uint128", "uint128"),
}


def _number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def _nonnegative(value):
    value = _number(value)
    return value if value is not None and value >= 0 else None


def _history_coverage(timestamps, now):
    """Check sampling times independently of any pool's prices, using the same 24h rules."""
    details = {"history_points_24h": 0, "history_span_h": None, "history_max_gap_h": None,
               "history_latest_age_h": None}
    if _number(now) is None:
        return False, details
    ordered = sorted({ts for ts in timestamps if _number(ts) is not None and now - DAY_S <= ts <= now})
    if not ordered:
        return False, details
    span = ordered[-1] - ordered[0]
    gap = max((b - a for a, b in zip(ordered, ordered[1:])), default=0)
    age = now - ordered[-1]
    details.update(history_points_24h=len(ordered), history_span_h=span / 3600,
                   history_max_gap_h=gap / 3600, history_latest_age_h=age / 3600)
    complete = (len(ordered) >= MIN_HISTORY_POINTS and span >= MIN_HISTORY_SPAN_S
                and gap <= MAX_HISTORY_GAP_S and age <= MAX_HISTORY_AGE_S)
    return complete, details


def _history_features(history, now):
    _, details = _history_coverage((), now)
    if _number(now) is None or not isinstance(history, (list, tuple)):
        return None, None, details, ["invalid_snapshot_history"]
    points = {}
    for item in history:
        if not isinstance(item, dict):
            return None, None, details, ["invalid_snapshot_history"]
        ts, sp = _number(item.get("ts")), _number(item.get("sp"))
        if ts is None or sp is None or sp <= 0:
            return None, None, details, ["invalid_snapshot_history"]
        if ts > now:
            return None, None, details, ["future_snapshot"]
        if now - DAY_S <= ts <= now:
            if ts in points and points[ts] != sp:
                return None, None, details, ["conflicting_snapshot_prices"]
            points[ts] = sp
    try:
        sigma = _nonnegative(sigma_from_snapshots(history, now))
    except (ArithmeticError, AttributeError, TypeError, ValueError):
        sigma = None
    complete, details = _history_coverage(points, now)
    if not complete:
        return sigma, None, details, ["price_history_24h_incomplete"]
    try:
        prices = list(points.values())
        width = math.expm1(2 * (math.log(max(prices)) - math.log(min(prices))))
    except (ArithmeticError, ValueError):
        width = None
    width = _nonnegative(width)
    return sigma, width, details, [] if width is not None else ["price_width_nonfinite"]


def _stock_hint(symbol):
    if symbol in STOCK_TICKERS:
        return "stock_ticker_hint"
    if symbol.endswith("ON") and symbol[:-2] in STOCK_TICKERS:
        return "ticker_on_hint"
    if symbol.endswith("B") and symbol[:-1] in STOCK_TICKERS:
        return "ticker_b_hint"
    return None


def _categories(chain, row, sigma, width):
    symbols = [value.strip().upper() if isinstance(value, str) else "" for value in (row.get("base"), row.get("quote"))]
    category, reasons = [], []
    if all(symbol in STABLE_SYMBOLS | MAJOR_SYMBOLS for symbol in symbols):
        category.append("major_stable_pair")
        reasons.extend(["major_stable_symbol_pair", "symbol_hint_identity_unverified"])
    hints = {_stock_hint(symbol) for symbol in symbols} - {None}
    if hints:
        category.append("tokenized_stock_hint")
        reasons.extend(sorted(hints))
        if chain == "robinhood" and "stock_ticker_hint" in hints:
            reasons.append("robinhood_bare_ticker_hint")
        reasons.append("symbol_hint_identity_unverified")
    if sigma is not None and width is not None and sigma <= LOW_SIGMA and width <= LOW_PRICE_WIDTH:
        category.append("low_volatility")
        reasons.append("low_sigma_and_price_width")
    return category, list(dict.fromkeys(reasons))


def _decode_swap(log, qi):
    if log.get("removed") is not False:
        return None
    topics = log.get("topics")
    topic = topics[0] if isinstance(topics, (list, tuple)) and topics else log.get("topic0")
    if not isinstance(topic, str) or topic.lower() not in _SWAP_ABI:
        return None
    if log.get("topic0") is not None:
        direct = log["topic0"]
        if not isinstance(direct, str) or direct.lower() != topic.lower():
            return None
    data = log.get("data")
    types = _SWAP_ABI[topic.lower()]
    if not isinstance(data, str) or not _HEX.fullmatch(data) or len(data[2:]) != len(types) * 64:
        return None
    try:
        values = decode(types, bytes.fromhex(data[2:]), strict=True)
    except (DecodingError, ValueError):
        return None
    if values[2] == 0 or not MIN_TICK <= values[4] <= MAX_TICK:
        return None
    quote, other = values[qi], values[1 - qi]
    if not quote or (quote > 0 and other > 0) or (quote < 0 and other < 0):
        return None
    return quote


def _wash_features(logs, reg, turnover, width, unassigned):
    metrics = {"sample_count": len(logs), "valid_sample_count": 0, "buy_count": 0, "sell_count": 0,
               "buy_quote_raw": "0", "sell_quote_raw": "0", "count_symmetry": None, "amount_symmetry": None,
               "top5_from_share": None, "from_coverage": 0.0, "wash_factors": None}
    reasons, buyers, sellers, buy_amount, sell_amount = [], 0, 0, 0, 0
    counts, from_count, invalid, removed_invalid = Counter(), 0, False, False
    qi = reg[3] if isinstance(reg, (list, tuple)) and len(reg) >= 4 else None
    if not isinstance(qi, int) or isinstance(qi, bool) or qi not in (0, 1):
        qi = None
        reasons.append("registry_quote_index_unavailable")
    for log in logs:
        removed_invalid = removed_invalid or log.get("removed") is not False
        origin = log.get("transaction_from")
        valid_from = isinstance(origin, str) and _ADDRESS.fullmatch(origin) and int(origin[2:], 16) != 0
        if valid_from:
            from_count += 1
        amount = _decode_swap(log, qi) if qi is not None else None
        if amount is None:
            invalid = invalid or qi is not None
            continue
        if amount > 0:
            buyers, buy_amount = buyers + 1, buy_amount + amount
        else:
            sellers, sell_amount = sellers + 1, sell_amount - amount
        if valid_from:
            counts[origin.lower()] += 1
    n = buyers + sellers
    metrics.update(valid_sample_count=n, buy_count=buyers, sell_count=sellers,
                   buy_quote_raw=str(buy_amount), sell_quote_raw=str(sell_amount),
                   count_symmetry=2 * min(buyers, sellers) / n if n else None,
                   amount_symmetry=2 * min(buy_amount, sell_amount) / (buy_amount + sell_amount)
                   if buy_amount + sell_amount else None,
                   top5_from_share=sum(value for _, value in counts.most_common(TOP_FROM_COUNT)) / n if n else None,
                   from_coverage=from_count / len(logs) if logs else 0.0)
    if n < MIN_WASH_SAMPLES:
        reasons.append("insufficient_swap_samples")
    if invalid:
        reasons.append("invalid_swap_log")
    if removed_invalid:
        reasons.append("removed_status_not_false")
    if from_count != len(logs):
        reasons.append("transaction_from_incomplete")
    if unassigned:
        reasons.append("unassigned_sample_log")
    if turnover is None:
        reasons.append("turnover_unavailable")
    if width is None:
        reasons.append("wash_price_width_unavailable")
    if reasons:
        return None, metrics, reasons
    factors = {"count_symmetry": metrics["count_symmetry"], "amount_symmetry": metrics["amount_symmetry"],
               "turnover": min(turnover / TURNOVER_SATURATION, 1.0),
               "price_stability": max(1 - width / WIDTH_ZERO_SCORE, 0.0),
               "top5_from_share": metrics["top5_from_share"]}
    if any(_number(value) is None or not 0 <= value <= 1 for value in factors.values()):
        return None, metrics, ["wash_factor_invalid"]
    metrics["wash_factors"] = factors
    score = 0.0 if any(value == 0 for value in factors.values()) else math.exp(
        sum(math.log(value) for value in factors.values()) / len(factors))
    return score, metrics, []


def build_discovery(chain, rows, histories, samples, registry, now, top_n=20, *, primary_histories=None) -> dict:
    """Return independent per-chain features from legacy rows, raw histories and joined sample logs.

    `registry[pool][3]` is the quote token index. For a v3 Swap, a positive quote
    amount enters the pool (buying the other token); a negative amount sells it.
    Concentration counts swaps by the joined transaction_from, never event sender.
    Every snapshot pool is retained, including those without a measurable row.
    `primary_histories`, when supplied, is the main scanner's snapshot collection;
    independently sampled extra pools cannot certify absence evidence for it.
    """
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 0:
        raise ValueError("top_n must be a nonnegative integer")
    by_pool = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("pool"), str):
            by_pool.setdefault(row["pool"].lower(), row)
    hist = {pool.lower(): history for pool, history in histories.items() if isinstance(pool, str)}
    reg = {pool.lower(): entry for pool, entry in registry.items() if isinstance(pool, str)}
    grouped, unassigned = defaultdict(list), False
    for log in samples:
        address = log.get("address") if isinstance(log, dict) else None
        if not isinstance(address, str) or not _ADDRESS.fullmatch(address):
            unassigned = True
            continue
        grouped[address.lower()].append(log)
    result = []
    for pool in sorted(by_pool.keys() | hist.keys()):
        row = by_pool.get(pool, {})
        sigma, width, coverage, history_reasons = _history_features(hist.get(pool, []), now)
        tvl, vol = _nonnegative(row.get("tvl")), _nonnegative(row.get("vol24"))
        turnover = _nonnegative(vol / tvl) if vol is not None and tvl is not None and tvl > 0 else None
        metrics = {"eff_apr": _nonnegative(row.get("eff_apr")), "tvl": tvl, "vol24": vol, "vol_tvl": turnover,
                   "legacy_eff_apr": _nonnegative(row.get("legacy_eff_apr")),
                   "sampled_eff_apr": _nonnegative(row.get("sampled_eff_apr")),
                   "apr_capped": row.get("apr_capped") if isinstance(row.get("apr_capped"), bool) else None,
                   "price_width_24h": width, "sigma": sigma, **coverage}
        categories, reasons = _categories(chain, row, sigma, width)
        score, wash_metrics, wash_reasons = _wash_features(grouped[pool], reg.get(pool), turnover, width, unassigned)
        metrics.update(wash_metrics)
        apr_samples = row.get("valid_sample_count", metrics["valid_sample_count"])
        metrics["apr_valid_sample_count"] = apr_samples if type(apr_samples) is int and apr_samples >= 0 else None
        if isinstance(row.get("apr_reason"), str):
            reasons.append(row["apr_reason"])
        steady_eligible = bool(categories and sigma is not None and width is not None
                               and sigma <= LOW_SIGMA and width <= LOW_PRICE_WIDTH
                               and metrics["valid_sample_count"] >= MIN_STEADY_SAMPLES
                               and metrics["apr_valid_sample_count"] is not None
                               and metrics["apr_valid_sample_count"] >= MIN_STEADY_SAMPLES
                               and metrics["eff_apr"] is not None
                               and not {"invalid_swap_log", "removed_status_not_false", "unassigned_sample_log"}.intersection(wash_reasons))
        if (metrics["valid_sample_count"] < MIN_STEADY_SAMPLES
                or metrics["apr_valid_sample_count"] is not None and metrics["apr_valid_sample_count"] < MIN_STEADY_SAMPLES):
            reasons.append("insufficient_steady_samples")
        if categories and (sigma is None or width is None or sigma > LOW_SIGMA or width > LOW_PRICE_WIDTH):
            reasons.append("steady_volatility_unavailable_or_above_limit")
        result.append({"chain": chain, "pool": pool, "key": f"{chain}:{pool}",
                       **{key: row.get(key) if isinstance(row.get(key), str) else None
                          for key in ("name", "base", "quote", "dex")},
                       "tradable": row.get("tradable") if isinstance(row.get("tradable"), bool) else None,
                       "identity_verified": None, "identity_source": None,
                       "eff_apr_method": row.get("eff_apr_method", APR_METHOD),
                       "steady_eligible": steady_eligible,
                       "category": categories, "reasons": list(dict.fromkeys(reasons + history_reasons + wash_reasons)),
                       "metrics": metrics, "wash_score": score})
    steady = sorted((row for row in result if row["steady_eligible"]),
                    key=lambda row: (-row["metrics"]["eff_apr"], row["key"]))[:top_n]
    wash = sorted((row for row in result if row["wash_score"] is not None and math.isfinite(row["wash_score"])),
                  key=lambda row: (-row["wash_score"], row["key"]))[:top_n]
    # A union or a changing batch representative can hide a gap that every pool
    # actually has. Require a real, complete pool history in the primary source.
    checked = hist if primary_histories is None else primary_histories
    complete_pools = 0
    _, history_coverage = _history_coverage((), now)
    for pool in sorted(checked):
        _, _, coverage, reasons = _history_features(checked[pool], now)
        # Numeric price-width overflow does not make sampling times incomplete.
        complete = not reasons or reasons == ["price_width_nonfinite"]
        if not complete_pools and (complete or
                coverage["history_points_24h"] > history_coverage["history_points_24h"]):
            history_coverage = coverage
        complete_pools += int(complete)
    return {"chain": chain, "ts": _number(now), "eff_apr_method": APR_METHOD,
            "history_complete": complete_pools > 0,
            "history_coverage": {**history_coverage, "pool_count": len(checked), "complete_pool_count": complete_pools},
            "rows": result, "top_steady": steady, "top_wash": wash,
            "insufficient_samples": [row for row in result if "insufficient_steady_samples" in row["reasons"]],
            "rules": {"symbol_identity": "unverified_hint", "wash_score": "shape_only_not_confirmation",
                      "apr_cap_multiplier": APR_CAP_MULTIPLIER, "missing_apr_component": "unscored",
                      "min_history_span_h": MIN_HISTORY_SPAN_S / 3600, "min_history_points": MIN_HISTORY_POINTS,
                      "max_history_gap_h": MAX_HISTORY_GAP_S / 3600, "max_history_age_h": MAX_HISTORY_AGE_S / 3600,
                      "low_sigma": LOW_SIGMA, "low_price_width": LOW_PRICE_WIDTH, "min_wash_samples": MIN_WASH_SAMPLES,
                      "min_steady_samples": MIN_STEADY_SAMPLES, "steady_requires_low_sigma_and_width": True,
                      "identity_allowlist_source": None,
                      "turnover_saturation": TURNOVER_SATURATION, "width_zero_score": WIDTH_ZERO_SCORE,
                      "top_from_count": TOP_FROM_COUNT}}


def select_top_meme(rows, top_n=20):
    """Select active non-stock/non-major/non-steady meme candidates ranked by fee-over-variance, then eff_apr."""
    bad_reasons = {"invalid_swap_log", "removed_status_not_false", "unassigned_sample_log"}
    eligible = []
    for row in rows or ():
        if not isinstance(row, dict) or row.get("steady_eligible"):
            continue
        cats = set(row.get("category") or ())
        if cats & {"major_stable_pair", "tokenized_stock_hint"}:
            continue
        if bad_reasons & set(row.get("reasons") or ()):
            continue
        metrics = row.get("metrics") or {}
        eff = _nonnegative(metrics.get("eff_apr"))
        sig = _nonnegative(metrics.get("sigma"))
        n_samp = metrics.get("valid_sample_count")
        n_apr = metrics.get("apr_valid_sample_count", n_samp)
        if (eff is None or eff <= 0 or sig is None
                or type(n_samp) is not int or n_samp < MIN_MEME_SAMPLES
                or type(n_apr) is not int or n_apr < MIN_MEME_SAMPLES):
            continue
        fov = _nonnegative(eff / (365.0 * sig * sig / 8.0)) if sig > 0 else 0.0
        eligible.append((fov or 0.0, eff, row["key"], row))
    eligible.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in eligible[:top_n]]
