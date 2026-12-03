"""Live-vs-paper reconciliation of the main/dust slot (M4a C22, runbook §6: daily net / USD P&L, deviation, tx hashes).

The live book (`<live_state>/live_book.json`, kept by the follower) attributes wallet balance changes to the slot:
  loose      raw token amounts of the slot outside the position: starts as the budget in the quote token, then
             += (after - before) wallet balances of the pool's two tokens around every executed action
  gas_usd    native balance spent by those actions, valued at the time
  basket     loose + position principal right after the FIRST open (the deposit basket, as the paper book's hodl)
  value_open that basket at the open-time prices; budget - value_open = what the open's swap + mint cost
Owner metric, same as paper:  net = fees - divergence - gas - slippage.
  net_w   = equity - basket valued now                (window basis: holding the post-open basket instead)
  net     = net_w - (budget - value_open)             (adds the open's swap / mint cost)
  paper net_w over the same window = d(equity) - (a0_open * d(u0) + a1_open * d(u1)) from two paper book marks
  deviation = live net_w - paper net_w
"""
from __future__ import annotations


def book_open(budget_usd: float, quote: str, u_quote: float, chain: str, loose: dict | None = None,
              u: dict | None = None) -> dict:
    """A new live book. `budget_usd` is only the slot's cap; the capital is what the slot actually put in: `loose` =
    {token: raw} the first action took from the wallet, valued at `u` (USD per raw unit) -> `capital_usd` (C43 review 1:
    an underfunded first open booked the whole budget, so the shortfall showed up as phantom loose quote). Without
    `loose`, the budget in the quote token (the pre-C43 behaviour, kept for tests and the dry-run)."""
    if loose is None:
        loose, capital = {quote.lower(): int(budget_usd / u_quote)}, budget_usd
    else:
        loose = {t.lower(): int(v) for t, v in loose.items() if int(v) > 0}
        capital = sum(v * (u or {}).get(t, 0.0) for t, v in loose.items())
    return {"budget_usd": budget_usd, "capital_usd": capital, "chain": chain, "quote": quote.lower(), "loose": loose,
            "gas_usd": 0.0, "basket": None, "value_open": None, "paper_open": None, "opened_ts": None, "n_actions": 0}


def capital(book: dict) -> float:
    """USD the slot put in (books written before C43 review 1 have only the budget)."""
    return float(book.get("capital_usd") if book.get("capital_usd") is not None else book["budget_usd"])


def book_apply(book: dict, action: str, before: dict, after: dict, u_native: float | None, ts: int,
               pos_tokens: dict | None, u: dict, paper: dict | None) -> dict:
    """Fold one executed action's wallet deltas into the book. `before` / `after` = {token: raw, "native": wei};
    `pos_tokens` = principal of the position held after the action ({} when flat); `u` = USD per raw unit."""
    b = {**book, "loose": dict(book["loose"])}
    for t in set(before) | set(after):
        if t == "native":
            continue
        b["loose"][t] = b["loose"].get(t, 0) + int(after.get(t, 0)) - int(before.get(t, 0))
    spent = int(before.get("native", 0)) - int(after.get("native", 0))
    if u_native:
        b["gas_usd"] += max(spent, 0) * u_native
    b["n_actions"] += 1
    if action == "open":
        basket = {t: b["loose"].get(t, 0) + int((pos_tokens or {}).get(t, 0)) for t in set(b["loose"]) | set(pos_tokens or {})}
        if b["basket"] is None:
            b.update(basket=basket, value_open=sum(v * u.get(t, 0.0) for t, v in basket.items()), paper_open=paper,
                     opened_ts=int(ts))
        b["seg"] = {"ts": int(ts), "basket": basket, "gas_usd": book["gas_usd"], "paper": paper, "lazy": False}
    return b


def anchor(book: dict, pos_tokens: dict, fees_tokens: dict, paper: dict | None, ts: int) -> dict:
    """A comparison segment anchored now, for a book whose anchor's paper book is not the paper's current one (a book
    written before C59 that has re-opened in another pool): live and paper both count from here (C59)."""
    hold = {t: book["loose"].get(t, 0) + int(pos_tokens.get(t, 0)) + int(fees_tokens.get(t, 0))
            for t in set(book["loose"]) | set(pos_tokens) | set(fees_tokens)}
    return {**book, "seg": {"ts": int(ts), "basket": hold, "gas_usd": book["gas_usd"], "paper": paper, "lazy": True}}


def needs_anchor(book: dict | None, pool: str | None, paper: dict | None) -> bool:
    """True when the live position and the paper mark are in `pool` but the comparison anchor is another pool's book
    (or there is none): the deviation would stay None for the life of the position (C59)."""
    if not book or book.get("basket") is None or book.get("broken") or not pool or not paper or paper.get("pool") != pool:
        return False
    a = (book.get("seg") or {}).get("paper") if book.get("seg") else book.get("paper_open")
    return (a or {}).get("pool") != pool


def paper_window(p_open: dict | None, p_now: dict | None) -> dict | None:
    """Paper main/dust net over [p_open.ts, p_now.ts] on the window basis (None if not comparable: a different book)."""
    if not p_open or not p_now or p_open.get("pool") != p_now.get("pool"):
        return None
    d_eq = p_now["equity"] - p_open["equity"]
    net_w = d_eq - (p_open["a0"] * (p_now["u0"] - p_open["u0"]) + p_open["a1"] * (p_now["u1"] - p_open["u1"]))
    return {"d_equity": d_eq, "net_w": net_w, "fees": p_now["fees"] - p_open["fees"],
            "costs": p_now["costs"] - p_open["costs"], "net_w_pct": net_w / p_open["equity"] * 100.0
            if p_open["equity"] > 0 else None}


def evaluate(book: dict, pos_tokens: dict, fees_tokens: dict, u: dict, paper_now: dict | None,
             paper_tokens: tuple[str, str] | None = None) -> dict:
    """Equity, USD P&L and owner-metric net of the live slot now (`fees_tokens` = uncollected fees, raw).
    `paper_tokens` = (token0, token1) of the paper mark's pool: the deviation then values the live side at the paper
    mark's own prices (u0 / u1). Live prices a non-quote token from its stable pair first (FXIon via FXIon/USDT), the
    paper from the active pool x the USD reference pool (FXIon/WBNB x WBNB/USDT); the gap between those two pools
    (0.29 % at 10-20 16:54Z, $0.11 on the live main) was read as live-vs-paper deviation (C68). Equity / net stay on
    the live prices; `deviation_live_px_usd` keeps the old reading."""
    hold = {t: book["loose"].get(t, 0) + int(pos_tokens.get(t, 0)) for t in set(book["loose"]) | set(pos_tokens)}
    val = lambda d: sum(v * u.get(t, 0.0) for t, v in d.items())  # noqa: E731
    fees_usd = val(fees_tokens)
    equity = val(hold) + fees_usd - book["gas_usd"]
    cap = capital(book)
    out = {"equity": equity, "pnl_usd": equity - cap, "fees_uncollected_usd": fees_usd,
           "gas_usd": book["gas_usd"], "n_actions": book["n_actions"], "net_w": None, "net": None, "net_pct": None,
           "open_cost_usd": None, "paper": None, "deviation_usd": None, "seg_net_w": None, "seg_ts": None,
           "broken": book.get("broken")}
    if book["basket"] is not None:
        net_w = equity - val(book["basket"])
        cost = cap - book["value_open"]
        out.update(net_w=net_w, net=net_w - cost, net_pct=(net_w - cost) / cap * 100.0 if cap > 0 else None,
                   open_cost_usd=cost)
        # live vs paper over the same window: since the latest open (each pool's paper book is its own, so a switch
        # re-anchors both sides; C59). A segment counts its open's gas, as the first open always has.
        seg = book.get("seg")
        if seg is None:                                 # a book written before C59: the first open is the anchor
            seg_w, p_open = net_w, book.get("paper_open")
        else:
            seg_w, p_open = equity + seg["gas_usd"] - val(seg["basket"]), seg.get("paper")
        pw = paper_window(p_open, paper_now)
        out.update(paper=pw, seg_net_w=seg_w, seg_ts=(seg or {}).get("ts", book.get("opened_ts")))
        if pw is not None:
            out["deviation_usd"] = out["deviation_live_px_usd"] = seg_w - pw["net_w"]
            if paper_tokens is not None and paper_now.get("u0") and paper_now.get("u1"):
                up = {**u, paper_tokens[0].lower(): paper_now["u0"], paper_tokens[1].lower(): paper_now["u1"]}
                vp = lambda d: sum(v * up.get(t, 0.0) for t, v in d.items())  # noqa: E731
                eq_p = vp(hold) + vp(fees_tokens) - book["gas_usd"]
                seg_wp = eq_p - vp(book["basket"]) if seg is None else eq_p + seg["gas_usd"] - vp(seg["basket"])
                out["deviation_usd"] = seg_wp - pw["net_w"]
    return out


def md_row(date: str, ev: dict, pos: str, txs: list[str]) -> str:
    f = lambda v, n=2: "-" if v is None else f"{v:+.{n}f}"  # noqa: E731
    p = ev.get("paper") or {}
    return (f"| {date} | {ev['equity']:.2f} | {f(ev['pnl_usd'])} | {f(ev['net'])} | {f(ev['net_pct'], 3)} | "
            f"{f(ev.get('seg_net_w', ev['net_w']))} | {f(p.get('net_w'))} | {f(ev['deviation_usd'])} | {ev['gas_usd']:.3f} | "
            f"{ev['fees_uncollected_usd']:.3f} | {pos} | {' '.join(txs) or '-'} |")


MD_HEAD = ("| UTC date | equity $ | P&L $ | net $ | net % | live net_w $ | paper net_w $ | deviation $ | gas $ | "
           "uncollected fees $ | position | tx hashes (that day) |\n|---|---|---|---|---|---|---|---|---|---|---|---|")
