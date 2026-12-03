"""Weekly report (architecture spec §6): per slot (ACTIVE pool) and portfolio, at both scales, per arm; kill events, slot
switches, PA1 / PA2 status. Weeks are Monday 00:00 UTC to Monday 00:00 UTC; an incomplete week (the engine started
inside it or is still inside it) is labelled PARTIAL with its duration and its numbers are for the window, NOT rescaled.
Units: percent of the window-start equity (net / fee / cost / hodl / total), USD alongside. Annualized numbers appear only
in the footnote."""
from __future__ import annotations

from datetime import datetime, timezone

from lpbot.paper.ledger import BookKey
from lpbot.paper.reference import reconcile_pa2

WEEK = 7 * 86400
_ST = ("net", "fee", "cost", "hodl", "total")


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def week_start_of(ts: int) -> int:
    """Monday 00:00 UTC of the week containing ts."""
    d = ts // 86400
    return (d - (d + 3) % 7) * 86400          # 1970-01-01 was a Thursday


def _clean(st: dict | None) -> dict | None:
    if st is None:
        return None
    return {k: st.get(k) for k in ("equity_a", "net", "fees", "costs", "hodl", "total", "net_pct", "fee_pct", "cost_pct",
                                   "hodl_pct", "total_pct", "pools") if k in st}


def pa1(engine, b: int | None = None) -> dict:
    """PA1 (§6.2): cumulative portfolio net > 0 AND cumulative main-slot net > 0 (primary arm). Gating scale = the
    dust scale when present, else the first scale; every scale is reported."""
    b = engine.now if b is None else b
    a = engine.start_ts
    res: dict = {"window": (a, b), "scales": {}}
    for scale in engine.scales:
        port = engine.portfolio_window("primary", scale, a, b)
        main = engine.slot_window("main", "primary", scale, a, b) if "main" in engine.slot_by_name else None
        ok = None if port is None else bool(port["net"] > 0 and (main is None or main["net"] > 0))
        res["scales"][scale] = {"portfolio_net_usd": None if port is None else port["net"],
                                "portfolio_net_pct": None if port is None else port["net_pct"],
                                "main_net_usd": None if main is None else main["net"],
                                "main_net_pct": None if main is None else main["net_pct"], "pass": ok}
    gate = "dust" if "dust" in res["scales"] and res["scales"]["dust"]["pass"] is not None else next(iter(engine.scales))
    res["gate_scale"] = gate
    res["pass"] = res["scales"][gate]["pass"]
    return res


def pa2(engine, a: int, b: int) -> dict:
    """PA2 over the active primary-arm books of every slot, per scale; overall pass = all applicable scales pass."""
    out: dict = {"scales": {}}
    verdicts = []
    for scale in engine.scales:
        keys = []
        for s in engine.slots:
            for _, _, pool in engine.slot_segments(s.name, a, b):
                k = BookKey(s.name, pool, "primary", scale)
                if k in engine.ledger.books and k not in keys:
                    keys.append(k)
        r = reconcile_pa2(engine, keys, (a, b))
        out["scales"][scale] = r
        if r["applicable"]:
            verdicts.append(bool(r["pass"]))
    out["pass"] = None if not verdicts else all(verdicts)
    return out


def weekly_report(engine, week_start_ts: int) -> dict:
    ws = week_start_of(week_start_ts)
    we = ws + WEEK
    a = max(ws, engine.start_ts)
    b = max(a, min(we, engine.now))
    partial = ws < engine.start_ts or we > engine.now
    dur_h = max(0.0, (b - a) / 3600.0)
    rep: dict = {"week_start": ws, "week_end": we, "window": (a, b), "partial": partial, "duration_h": dur_h,
                 "label": (f"PARTIAL ({dur_h:.1f} h of 168 h)" if partial else "complete week"),
                 "unit": "% of window-start equity" + ("" if partial else " per week")}
    rep["slots"] = {}
    for s in engine.slots:
        segs = engine.slot_segments(s.name, a, b)
        rep["slots"][s.name] = {
            "active_pool_end": engine.active_pool(s.name), "class": s.klass,
            "pools_active_in_window": [p for _, _, p in segs],
            "scales": {sc: _clean(engine.slot_window(s.name, "primary", sc, a, b)) for sc in engine.scales}}
    rep["portfolio"] = {sc: _clean(engine.portfolio_window("primary", sc, a, b)) for sc in engine.scales}
    rep["arms"] = {}
    for arm in engine.arms:
        rep["arms"][arm] = {sc: {"portfolio": _clean(engine.portfolio_window(arm, sc, a, b)),
                                 "slots": {s.name: _clean(engine.slot_window(s.name, arm, sc, a, b))
                                           for s in engine.slots}} for sc in engine.scales}
    sk = engine.risk_scale
    rep["backups"] = {}
    for s in engine.slots:
        rep["backups"][s.name] = {}
        for p in getattr(engine, "members", {}).get(s.name) or [str(x) for x in (s.active, *s.backups)]:
            k = BookKey(s.name, str(p), "primary", sk)
            if k in engine.ledger.books:
                st = engine.window(k, a, b)
                rep["backups"][s.name][str(p)] = {"net_pct": st["net_pct"], "fee_pct": st["fee_pct"]}
    rep["kill_events"] = [{"ts": e.ts, "slot": e.slot, "trigger": e.trigger, "level": e.level.value, "value": e.value,
                           "threshold": e.threshold, "detail": e.detail}
                          for e in engine.kill_log if a <= e.ts <= b]
    rep["kill_exits"] = [x for x in engine.kill_exits if a <= x["ts"] <= b]
    rep["slot_switches"] = [h for h in engine.slot_active_history if h["reason"] != "T0" and a <= h["ts"] <= b]
    rep["pa1"] = pa1(engine, b)
    rep["pa2"] = pa2(engine, a, b)
    rep["replay_health"] = engine.replay_health()
    rep["n_rejected"] = sum(bk.n_rejected for bk in engine.ledger.books.values() if bk.key.arm not in engine._wide_arms)
    wide = engine.wide_shadow_metadata()
    if wide:
        rep["wide_shadow"] = wide
    return rep


# ----------------------------------------------------------------------------- markdown
def _p(v, nd=2) -> str:
    return "n/a" if v is None else f"{v:+.{nd}f}"


def _usd(v) -> str:
    return "n/a" if v is None else f"{v:+.2f}"


def _row(name: str, st: dict | None) -> str:
    if st is None:
        return f"| {name} | n/a | n/a | n/a | n/a | n/a | n/a |"
    return (f"| {name} | {_p(st['net_pct'])} | {_p(st['fee_pct'])} | {_p(st['cost_pct'])} | {_p(st['hodl_pct'])} | "
            f"{_p(st['total_pct'])} | {_usd(st['net'])} |")


_HDR = "| | net % | fee % | cost % | hodl % | total % | net USD |\n|---|---|---|---|---|---|---|"


def render_markdown(report: dict) -> str:
    r = report
    a, b = r["window"]
    L = [f"# LP paper report: week of {_iso(r['week_start'])}", ""]
    L.append(f"**{r['label'] if r['partial'] else 'Complete week'}**: window {_iso(a)} to {_iso(b)} "
             f"({r['duration_h']:.1f} h). Figures are {r['unit']}; for a partial window they are NOT rescaled to a week.")
    L.append("")
    L.append("## Portfolio (active pools, primary arm)")
    L.append(_HDR)
    for sc, st in r["portfolio"].items():
        L.append(_row(sc, st))
    L.append("")
    L.append("## Slots (active pool, primary arm)")
    for name, s in r["slots"].items():
        pools = ", ".join(dict.fromkeys(s["pools_active_in_window"])) or "(not open in window)"
        L.append(f"### {name} ({s['class']}): {pools}")
        L.append(_HDR)
        for sc, st in s["scales"].items():
            L.append(_row(sc, st))
        L.append("")
    L.append("## Arms (portfolio)")
    for sc in next(iter(r["arms"].values())):
        L.append(f"**scale {sc}**")
        L.append(_HDR)
        for arm, d in r["arms"].items():
            L.append(_row(arm, d[sc]["portfolio"]))
        L.append("")
    for arm, meta in r.get("wide_shadow", {}).items():
        L.append(f"{arm}: enabled_at={meta['enabled_at'] or 'not recorded'}; history before deployment is replay backfill "
                 f"(calculation starts {_iso(meta['calculation_start_ts'])}).")
    L.append("## Shadow pools (primary arm, k1000 net %)")
    for slot, pools in r["backups"].items():
        L.append(f"- {slot}: " + "; ".join(f"{p.split(':')[1][:10]} {_p(v['net_pct'])}" for p, v in pools.items()))
    L.append("")
    L.append("## Kill events")
    ke = [e for e in r["kill_events"] if e["level"] != "none" or e["detail"].startswith(("ALERT", "CLEARED"))]
    L.extend([f"- {_iso(e['ts'])} {e['slot'] or 'portfolio'} {e['trigger']} -> {e['level']} ({e['detail']})" for e in ke]
             or ["- none"])
    L.append("")
    L.append("## Slot switches")
    L.extend([f"- {_iso(h['ts'])} {h['slot']}: {h['prev']} -> {h['pool']} ({h['reason']})" for h in r["slot_switches"]]
             or ["- none"])
    L.append("")
    p1 = r["pa1"]
    L.append("## Acceptance (paper stage, partial data = informational)")
    verdict = {True: "PASS", False: "FAIL", None: "n/a"}
    L.append(f"- PA1 (cumulative portfolio net > 0 and main-slot net > 0): **{verdict[p1['pass']]}** at gating scale "
             f"`{p1['gate_scale']}`; " + "; ".join(
                 f"{sc}: portfolio {_usd(v['portfolio_net_usd'])} USD, main {_usd(v['main_net_usd'])} USD"
                 for sc, v in p1["scales"].items()))
    p2 = r["pa2"]
    L.append(f"- PA2 (engine vs pro-rata reference, ratio within [1/1.5, 1.5] or |diff| <= 0.3 % of capital when "
             f"|ref| < 0.6 %): **{verdict[p2['pass']]}**; " + "; ".join(
                 f"{sc}: engine {_usd(v['engine_net'])} vs ref {_usd(v['reference_net'])} USD"
                 + (f" ({v['rule']}, ratio {v['ratio']:.2f})" if v.get("rule") else " (n/a)")
                 for sc, v in p2["scales"].items()))
    L.append("")
    h = r["replay_health"]
    unm = sum(v["unmatched"] for v in h.values())
    L.append(f"Replay health: {sum(v['matched'] for v in h.values())} swaps matched exactly, {unm} unmatched; "
             f"{r['n_rejected']} rejected (re)mints.")
    L.append("")
    days = max(r["duration_h"] / 24.0, 1e-9)
    port = next(iter(r["portfolio"].values()))
    ann = "n/a" if not port or port["net_pct"] is None else f"{port['net_pct'] * 365.0 / days:+.0f} %"
    L.append(f"_Footnote (annualized, informational only; extrapolates this window x 365/{days:.2f} d, first scale): "
             f"portfolio net {ann}/yr._")
    return "\n".join(L) + "\n"
