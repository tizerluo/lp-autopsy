"""Read-only lifetime reporting for the PRIMARY logical slots, never their backup/shadow portfolios.

Equity follows active-pool segments, carrying the previous segment's equity through each switch less its
recorded switch cost. This reconstructs the engine's risk-scale _slot_off for EVERY scale, without changing it.
Valuations already include paper cash: adding CashBalance again would count it twice.

Price effect (hodl_usd) is the sum of the original-deposit basket's price changes during each active tenure;
net_usd = pnl_usd - hodl_usd. Thus divergence = net_usd - fees_usd + costs_usd, including integer deposit/mint
rounding residuals. Neither backup fees before activation nor their initial capital are portfolio cash flows.
"""
from datetime import datetime, timezone

from lpbot.paper import BookKey

DAY = 86400
MONEY = ("principal_usd", "equity_usd", "pnl_usd", "fees_usd", "costs_usd", "net_usd", "hodl_usd")
FIELDS = ("start_ts", "start_iso", "days", *MONEY, "pnl_pct")


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _empty():
    return dict.fromkeys(FIELDS)


def _funding(engine, slot, scale, history):
    # Fixed principal is the FIRST successful active primary open's capital_usd, not Book.capital (a cap),
    # not the first post-cost equity, and not a backup's independent shadow funding. Late slots start at
    # that actual open timestamp. Remint/reenter reuse the original money and NEVER rebase principal.
    # There is currently no external top-up/refunding event in the ledger; absent funding evidence is null.
    # Future external funding MUST have an explicit cash-flow record, never inferred from capital/reenter.
    active = history[0]["pool"]
    for entry in engine.ledger.entries:
        if entry.key.slot != slot:
            continue
        if entry.kind == "switch":
            active = entry.key.pool
        elif (entry.kind == "open" and entry.key == BookKey(slot, active, "primary", scale)
              and entry.data.get("capital_usd", 0) > 0):
            return entry
    return None


def _slot(engine, slot, scale):
    history = [h for h in engine.slot_active_history if h["slot"] == slot]
    funding = _funding(engine, slot, scale, history)
    if funding is None:
        return _empty()
    principal, start = funding.data["capital_usd"], funding.ts
    book = engine.ledger.books[funding.key]
    begin = book.mark_at(start)
    if begin is None or begin.ts != start:
        return _empty()
    equity, fees, costs, hodl = begin.equity, begin.fees, begin.costs, begin.hodl - principal
    pool = funding.key.pool
    # Include a same-timestamp switch AFTER the funding row, but not one before it.
    switches = []
    funded = False
    for entry in engine.ledger.entries:
        if entry is funding:
            funded = True
        elif funded and entry.key.slot == slot and entry.kind == "switch":
            switches.append(entry)
    for switch in [*switches, None]:
        key = BookKey(slot, pool, "primary", scale)
        book = engine.ledger.books.get(key)
        if book is None:
            return _empty()
        if switch is None:
            end = engine.book_mark(key)
        else:
            end = book.mark_at(switch.ts)
            if end is None or end.ts != switch.ts:
                return _empty()  # never silently value a switch at a stale mark
        if end is None:
            return _empty()
        equity += end.equity - begin.equity
        fees += end.fees - begin.fees
        costs += end.costs - begin.costs
        hodl += end.hodl - begin.hodl
        if switch is None:
            break
        switch_cost = switch.data["costs"].get(scale, 0.0)
        equity -= switch_cost
        costs += switch_cost
        pool = switch.key.pool
        target = engine.ledger.books.get(BookKey(slot, pool, "primary", scale))
        begin = target.mark_at(switch.ts) if target is not None else None
        if begin is None or begin.ts != switch.ts:
            return _empty()
    pnl = equity - principal
    return {"start_ts": start, "start_iso": _iso(start), "days": (engine.now - start) / DAY,
            "principal_usd": principal, "equity_usd": equity, "pnl_usd": pnl, "pnl_pct": 100 * pnl / principal,
            "fees_usd": fees, "costs_usd": costs, "net_usd": pnl - hodl, "hodl_usd": hodl}


def lifetime(engine):
    result = {}
    for scale in engine.scales:
        slots = {s.name: _slot(engine, s.name, scale) for s in engine.slots}
        funded = [v for v in slots.values() if v["principal_usd"] is not None]
        portfolio = _empty()
        if funded:
            start = min(v["start_ts"] for v in funded)
            portfolio = {key: sum(v[key] for v in funded) for key in MONEY}
            portfolio.update(start_ts=start, start_iso=_iso(start), days=(engine.now - start) / DAY,
                             pnl_pct=100 * portfolio["pnl_usd"] / portfolio["principal_usd"])
        result[scale] = {"portfolio": portfolio, "slots": slots}
    return result


def advance_with_daily(engine, target):
    """Observe completed UTC days while preserving run_until's deterministic event/timer order.

    A close at ts=00:00 includes the engine's existing same-time timers, before any runner journal injection
    at that ts. date labels the day that just ended. No added timer/mark/decision is installed in the engine;
    splitting run_until only permits an exact read-only valuation (also with non-hourly mark cadences).
    The report cache is rebuilt from replay, never included in fingerprints or persisted runner control state.
    """
    if not hasattr(engine, "_portfolio_daily"):
        engine._portfolio_daily = []
    close = (engine.now // DAY + 1) * DAY
    while close <= target:
        engine.run_until(close)
        scales = lifetime(engine)
        engine._portfolio_daily.append({"date": _iso(close - 1)[:10], "ts": close, "scale": {
            scale: {**{k: data["portfolio"][k] for k in MONEY}, "slots": {
                slot: {k: values[k] for k in ("equity_usd", "pnl_usd")}
                for slot, values in data["slots"].items()}} for scale, data in scales.items()}})
        close += DAY
    engine.run_until(target)
