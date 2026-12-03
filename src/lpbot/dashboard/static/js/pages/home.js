// 总览：资产总览（纸面本周美元损益 → 真钱累计 + 走势 → 三槽权益分布）→ 需要我做的事 → 真钱仓位 | 本周钱从哪来 → 三个槽 → 最近重要提醒。
"use strict";

import { axisFits, compositionBar, donut, lineChart, rangeBar, sparkline, waterfall } from "../charts.js";
import { breakdown as split, chainName, errorReason, importantAlerts, levelName, liveFlat, livePerformance, ok, paperAsOf, paperPerformance, slotShares, spanText, todo, waitingText } from "../model.js";
import { moneyFacts, moneyHeadline, moneyPopover } from "../money.js";
import { ago, card, chip, dateText, delta, el, errorText, isNum, linkRow, metric, notices, pctText, slotName, tabs, time, usdText } from "../ui.js";
import { term, termLabel, termName, termsPopover } from "../glossary.js";
import { locale, t, tn } from "../i18n.js";
import { RISK_TERMS, eventNode, stopText, todoBadge, todoBody } from "./inbox.js";

// sync_state from /api/overview: the live range only counts as in sync when pool and both ticks match paper main.
// [tone, icon]; the words are sync.<state> in the dictionary.
const SYNC = {
  same: ["good", "check"],
  range_mismatch: ["warn", "alert"],
  pool_mismatch: ["bad", "alert"],
  broken: ["bad", "alert"],
  unknown: ["warn", null],
  flat: null,  // no position: nothing to compare, no chip (the title says it)
};

const local = { scale: "k1000", span: "life" };

// Pill background follows the sign of a real number only; a missing value gets the neutral pill.
const pill = (value) => `pill ${typeof value === "number" && Number.isFinite(value) && Math.abs(value) >= 0.005 ? (value < 0 ? "down" : "up") : "flat"}`;

// Exchange convention: a trend is drawn red when it ends below where it started, green otherwise.
function trendTone(values) {
  return values.length > 1 && values.at(-1) < values[0] ? "down" : "up";
}

// System health (UI-T10, after E30): one quiet line while the paper program, the data feeds and the real-money
// follower all keep up. When one does not, the line turns amber / red and names it; what it means for the money is a
// to-do item in the card below (model.todo). Health never fetched (inputs older than /api/health) shows nothing.
const TONES = { ok: "good", slow: "warn", stopped: "bad", down: "bad", stale: "warn", unknown: "" };
const FEED_TERMS = { slow: "feed_slow", down: "feed_down", unknown: "feed_unknown" };

function healthStrip(data) {
  const h = data.health;
  if (!h) return null;
  const strip = (tone, head, parts) => el("section", { class: `card health ${tone}`.trim(), attrs: { "aria-label": t("health.title") } }, [
    el("p", { class: "health-line" }, [el("span", { class: "dot", attrs: { "aria-hidden": "true" } }), el("b", { text: head }), ...parts])]);
  if (!ok(h)) return strip("warn", t("health.unavailable", { error: errorReason(h) }), []);
  const d = h.data;
  if (d.overall === "ok") {
    // One line (the top bar already shows the paper time); on a narrow screen the details end in an ellipsis.
    const chains = d.chains.map((row) => chainName(row.chain)).join(t("health.join"));
    const detail = [t("health.okFeeds", { chains }), t("health.okLive", { ago: ago(d.live.report_age_seconds) })].join(" · ");
    return strip("good", t("health.ok"), [el("span", { class: "muted", text: detail, attrs: { title: detail } })]);
  }
  const part = (state, text, key) => el("span", { class: `h-part ${TONES[state] ?? ""}`.trim() },
    [el("i", { attrs: { "aria-hidden": "true" } }), text, state === "ok" || !key ? null : term(key)].filter(Boolean));
  const ENGINE = { ok: "health.engineOk", slow: "health.engineSlow", stopped: "health.engineStopped" };
  const engine = t(ENGINE[d.engine.state] || "health.engineUnknown", { span: d.engine.lag_seconds === null ? null : spanText(d.engine.lag_seconds) });
  const parts = [part(d.engine.state, engine, "engine_lag"),
    // Each chain state has its own「i」: slow, down, or unknown (no reliable status; never a to-do item).
    ...(d.chains.length ? d.chains.map((row) => {
      const state = row.state in TONES ? row.state : "unknown";
      return part(state, t(`health.chain.${state}`, { chain: chainName(row.chain), n: row.consecutive_errors }), FEED_TERMS[state]);
    }) : [part("unknown", t("health.noFeeds"), "feed_unknown")]),
    part(d.live.state, d.live.state === "stale" ? t("health.liveStale", { span: spanText(d.live.report_age_seconds) }) : t(d.live.state === "ok" ? "health.liveOk" : "health.liveUnknown"))];
  return strip(d.overall === "bad" ? "bad" : "warn", t(d.overall === "bad" ? "health.bad" : "health.warn"), [el("span", { class: "h-parts" }, parts)]);
}

function attention(data) {
  const state = todo(data);
  const items = state.items;
  const extra = [];
  if (ok(data.controls)) {
    for (const stop of data.controls.data.timed_stops) {
      extra.push(el("p", { class: "small muted" }, tn("home.timedStop", { ...stopText(stop), time: time(stop.until_iso) })));
    }
  }
  const children = [...todoBody(state, 3), ...extra];
  if (items.length > 3 || extra.length) children.push(linkRow("#/inbox", items.length > 3 ? t("home.seeAll", { n: items.length }) : t("home.toInbox")));
  return card(t("todo.title"), el("span", { class: "row" }, [todoBadge(state), termsPopover(termName("release"), ["release"])].filter(Boolean)), children, "", "list");
}

// Real-money slot drawdown stop (lpbot P1-R1): how far the slot real money follows is below its peak, against the
// 12% line, from status.json owner_controls.live_slot_risk. Before the rule's first check there is no figure.
function drawdownBlock(data) {
  const c = ok(data.controls) ? data.controls.data : null;
  const risk = c ? c.live_slot_risk : null;
  const slot = risk ? risk.slot : "main";
  const label = el("p", { class: "kpi-label" }, [termLabel("live_drawdown", t("risk.title", { slot: slotName(slot) }))]);
  const block = el("div", { class: "well risk-gauge", attrs: { "data-ctx": "live-risk" } }, [label]);
  if (!c) {
    block.append(el("p", { class: "small muted", text: t("risk.unknown") }));
    return block;
  }
  if (!risk || !isNum(risk.drawdown) || !isNum(risk.threshold) || risk.threshold <= 0) {
    block.append(el("p", { class: "small", text: t("risk.noData") }), el("p", { class: "tiny muted", text: t("risk.noDataNote") }));
    return block;
  }
  const held = c.held_slots.some((row) => row.live && row.slot === slot);
  const hit = risk.drawdown >= risk.threshold || held;
  const share = Math.min(1, Math.max(0, risk.drawdown / risk.threshold));
  const tone = hit ? "bad" : share >= 0.75 ? "warn" : "";
  const fill = el("i");
  fill.style.width = `${(share * 100).toFixed(1)}%`;
  block.append(
    el("div", { class: "spread" }, [el("b", { class: "num strong", text: pctText(risk.drawdown * 100, false) }),
      el("span", { class: "small muted", text: t("risk.line", { line: risk.threshold }) })]),
    el("div", { class: `gauge ${tone}`.trim(), attrs: { role: "img", "aria-label": t("risk.aria", { dd: risk.drawdown, line: risk.threshold }) } }, [fill]),
    hit ? el("p", { class: "small" }, [chip(t("risk.hit"), "bad"), " ", held ? t(liveFlat(data) ? "risk.heldFlat" : "risk.held") : ""])
      : el("p", { class: "small muted", text: t("risk.left", { left: risk.threshold - risk.drawdown }) }),
    // The basis names the size lpbot reported; an unknown size or a non-primary arm is not described.
    el("p", { class: "tiny muted", text: [t("risk.figures", { peak: risk.peak_usd, equity: risk.equity_usd }),
      risk.scale && risk.arm === "primary" ? t("risk.basis", { scale: termName(risk.scale) }) : null].filter(Boolean).join(" · ") }));
  return block;
}

function liveCard(data) {
  const overview = data.overview && data.overview.data;
  const live = overview ? overview.live : data.overview;
  if (!ok(live)) return card(t("home.liveCard"), null, [...notices(live), drawdownBlock(data)], "", "wallet");
  const nodes = notices(live);
  const d = live.data, e = d.eval;
  const state = d.sync_state in SYNC ? d.sync_state : "unknown";
  // No position is normal (e.g. everything exited after a full halt): say so and why, keep the money figures below.
  const title = d.position_open ? d.pair : d.exit ? t("home.exited") : t("home.flat");
  const why = !d.position_open && d.exit ? el("p", { class: "small", text: t(`exit.${d.exit.why}`, { time: d.exit.iso ? dateText(d.exit.iso) : "—" }) }) : null;
  const head = el("div", { class: "spread" }, [
    el("div", {}, [el("p", { class: "pair-title", text: title }), why, el("p", { class: "tiny muted", text: t(d.stale ? "home.dataTimeStale" : "home.dataTime", { time: dateText(d.data_iso) }) })]),
    SYNC[state] ? chip(t(`sync.${state}`), SYNC[state][0], SYNC[state][1] || undefined) : null]);
  const children = [head, ...nodes];
  if (d.range) children.push(rangeBar(d.range, { tone: "main" }));
  children.push(el("div", { class: "metrics" }, [
    metric(t("home.liveEquity"), usdText(e.equity, false)),
    metric(termLabel("uncollected"), usdText(e.fees_uncollected_usd, false)),
    metric(termLabel("gas", t("home.gasTotal")), usdText(e.gas_usd, false)),
    metric(termLabel("deviation"), delta(e.deviation_usd, "usd", { signed: false }), t("home.deviationNote")),
  ]));
  if (e.broken !== null && e.broken !== false) children.push(el("p", { class: "notice error", text: t("home.broken", { detail: String(e.broken) }) }));
  children.push(drawdownBlock(data));
  const recon = overview.reconciliation;
  if (ok(recon) && recon.data.items.length) {
    const points = recon.data.items.slice().reverse().map((row) => ({ label: row.date, value: row.eval.equity }));
    points.push({ label: "now", now: true, value: e.equity });
    children.push(el("div", { class: "well chart-wrap" }, [
      el("p", { class: "kpi-label" }, [termLabel("recon", t("home.dailyValue"))]),
      lineChart(points, { title: t("home.liveDaily"), format: (v) => usdText(v, false), tone: trendTone(points.map((x) => x.value)) }),
    ]));
  } else {
    children.push(...notices(recon));
  }
  return card(t("home.liveCard"), d.position_open ? chip(t("home.open"), "live") : chip(t("home.flatChip")), children, "", "wallet");
}

function breakdown(data, ctx) {
  const paper = data.overview && data.overview.data ? data.overview.data.paper : null;
  const toggle = el("div", { class: "row" }, [tabs(t("common.scale"), [["k1000", termName("k1000")], ["dust", termName("dust")]], local.scale, (scale) => { local.scale = scale; ctx.rerender(); }),
    termsPopover(t("home.twoScales"), ["k1000", "dust"])]);
  const title = t("home.breakdown");
  if (!ok(paper)) return card(title, toggle, notices(paper), "", "coins");
  const scale = paper.data.portfolio[local.scale];
  if (!ok(scale)) return card(title, toggle, notices(scale), "", "coins");
  const v = scale.data;
  const parts = split(v);
  // Hints (gas+滑点 / 倒算 / 拿着不动) sit under their bars when they fit; longer ones (English) go in a note below.
  const inline = parts.steps.every((step) => !step.hint || axisFits(step.hint, parts.steps.length));
  const chart = waterfall(parts.steps, { title: t("home.breakdownChart", { scale: termName(local.scale) }), hints: inline });
  const hintNote = inline ? null : el("p", { class: "tiny muted chart-note", text: parts.steps.filter((step) => step.hint).map((step) => `${step.label}: ${step.hint}`).join(" · ") });
  // The equation's words (相对拿着不动 = 手续费 − 成本 + 区间损益) come from the dictionary; numbers are nodes.
  return card(title, toggle, [
    el("div", { class: "well chart-wrap" }, [chart, hintNote, el("div", { class: "legend" }, [
      el("span", {}, [el("i", { class: "l-up" }), t("home.up")]), el("span", {}, [el("i", { class: "l-down" }), t("home.down")]), el("span", {}, [el("i", { class: "l-total" }), t("home.total")]),
      termsPopover(t("home.whatAreThese"), ["fees", "costs", "range_pnl", "hodl", "net"], { label: t("home.whatAreThese") })])]),
    el("p", { class: "small muted" }, tn("home.equation", {
      fees: delta(v.fees, "usd", { signed: false }), costs: delta(v.costs, "usd", { signed: false }),
      range: delta(parts.range, "usd"), net: delta(v.net, "usd"), pct: delta(v.net_pct, "pct") })),
  ], "", "coins");
}

// Exchange-style market list: one dense row per slot. Since inception: what it made (rate + dollars) and what it is
// worth against what went in. Before lpbot exports `lifetime` the row says so and keeps the week figure, marked 本周.
function slotsCard(data) {
  if (!ok(data.slots)) return card(t("home.slots"), null, notices(data.slots), "", "layers");
  const items = data.slots.data.items;
  const shares = slotShares(items).rows;
  const daily = data.overview && data.overview.data ? data.overview.data.paper_daily : null;
  const table = el("div", { class: "table" }, [el("div", { class: "t-head" }, [el("span", { text: t("home.colSlot") }), el("span", { text: t("home.colMade") }), el("span", { text: t("home.colWorth") })])]);
  for (const [n, item] of items.entries()) {
    const link = el("a", { class: `t-row tone-${item.slot}`, attrs: { href: "#/positions" } });
    if (!item.available) { link.append(el("span", { text: slotName(item.slot) }), el("span", { class: "small muted", text: errorText(item) })); table.append(link); continue; }
    const d = item.data, k = d.scales.k1000 || Object.values(d.scales)[0], equity = shares[n];
    const name = el("span", { class: "t-name" }, [el("i", { class: "swatch" }), el("b", { text: slotName(item.slot) })]);
    if (d.real_money) name.append(chip(termName("live"), "live"));
    else if (d.kill_level && d.kill_level !== "none") name.append(chip(levelName(d.kill_level), d.kill_level === "exit_slot" ? "bad" : "warn"));
    const perf = k.lifetime ? paperPerformance(k.lifetime, daily, "k1000", item.slot, paperAsOf(data)) : null;
    const made = perf && perf.pnl !== null
      ? [el("span", { class: pill(perf.pct) }, [delta(perf.pct, "pct")]), delta(perf.pnl, "usd", { size: "tiny" })]
      : [el("span", { class: "tiny muted", text: t("home.lifeWaiting") }), el("span", { class: "tiny muted" }, tn("home.weekNet", { pct: delta(k.wtd_net_pct, "pct") }))];
    const worth = perf && perf.equity !== null
      ? [el("span", { class: "num strong", text: usdText(perf.equity, false) }), el("span", { class: "tiny muted", text: t("home.principalOf", { usd: usdText(perf.principal, false) }) })]
      : [el("span", { class: "num strong", text: usdText(equity.value, false) }), el("span", { class: "tiny muted", text: equity.share !== null ? t("home.equityShare", { label: equity.label, pct: Math.round(equity.share * 100) }) : equity.label })];
    link.append(el("span", { class: "t-cell" }, [name, el("span", { class: "tiny muted", text: d.name || d.pair })]),
      el("span", { class: "t-cell right" }, made), el("span", { class: "t-cell right" }, worth));
    table.append(link);
  }
  return card(t("home.slots"), el("span", { class: "row" }, [el("span", { class: "sub", text: termName("k1000") }), termsPopover(t("home.slots"), ["slot", "main", "satellite", "stock", "k1000"])]),
    [table, linkRow("#/positions", t("home.toPositions"))], "", "layers");
}

function recentCard(data) {
  if (!ok(data.alerts)) return card(t("home.recent"), null, notices(data.alerts), "", "bell");
  const rows = importantAlerts(data);
  const list = el("ul", { class: "events" }, rows.map(eventNode));
  return card(t("home.recent"), el("span", { class: "row" }, [el("span", { class: "sub", text: t("inbox.withinHours", { h: data.alerts.data.window_hours }) }), termsPopover(t("common.riskTerms"), RISK_TERMS)]), [
    rows.length ? list : el("p", { class: "empty", text: t("home.noRecent") }), linkRow("#/inbox", t("home.allAlerts"))], "", "bell");
}

// Trend of profit since inception from daily snapshots (plus "now" for real money); drawn only with 2+ points.
function trend(perf, title) {
  if (perf.series.length < 2) return null;
  const values = perf.series.map((p) => p.pnl);
  return el("div", { class: "ov-spark" }, [sparkline(values, { title, tone: trendTone(values), width: 320, height: 56 }),
    el("span", { class: "tiny muted", text: t("home.points", { n: values.length }) })]);
}

// Paper since inception (lpbot `lifetime`); until it is exported the block says so and the week figure stays visible.
function paperLife(data, paper) {
  const life = paper.data.lifetime.k1000;
  const week = paper.data.portfolio.k1000;
  if (!ok(life) || life.data.portfolio.principal_usd === null) {
    const nodes = [el("p", { class: "notice", text: ok(life) ? t("home.noPaperPrincipal") : waitingText(life) })];
    if (ok(week)) nodes.push(el("p", { class: "kpi-sub" }, [el("span", { text: t("home.weekUsd") }), delta(week.data.total, "usd"), delta(week.data.total_pct, "pct")]));
    return nodes;
  }
  const perf = paperPerformance(life.data.portfolio, data.overview.data.paper_daily, "k1000", null, paperAsOf(data));
  return [moneyHeadline(perf, { roll: "paper" }), moneyFacts(perf), trend(perf, t("home.paperTrend"))];
}

function paperWeek(paper) {
  const k = paper.data.portfolio.k1000, d = paper.data.portfolio.dust;
  if (!ok(k)) return notices(k);
  return [el("p", { class: "ov-figure" }, [delta(k.data.total, "usd", { size: "big" }), el("span", { class: pill(k.data.total) }, [delta(k.data.total_pct, "pct", { arrow: true })])]),
    el("p", { class: "kpi-sub" }, [termLabel("net"), delta(k.data.net, "usd"), el("span", {}, ["(", delta(k.data.net_pct, "pct"), ")"]),
      ...(ok(d) ? [el("span", { text: `· ${termName("dust")}` }), delta(d.data.total, "usd")] : [])]),
    el("div", { class: "kpi-visual" }, [compositionBar(split(k.data).steps.slice(0, 4), { title: t("home.weekComposition") })])];
}

// Asset overview (exchange style): paper and real money each show what went in, what it is worth, what it made and
// at what rate; details sit behind「明细」. The three slots' equity split sits beside them.
function overview(data, ctx) {
  const paper = data.overview && data.overview.data ? data.overview.data.paper : null;
  const live = data.overview && data.overview.data ? data.overview.data.live : null;
  const section = el("section", { class: "card overview", attrs: { "aria-labelledby": "ov-title" } });
  const span = tabs(t("home.span"), [["life", t("common.sinceStart")], ["week", t("common.thisWeek")]], local.span, (key) => { local.span = key; ctx.rerender(); });
  const head = el("div", { class: "ov-head" }, [el("h1", { attrs: { id: "ov-title" }, text: t("home.overview") }), span]);
  const grid = el("div", { class: "ov-grid" });

  const p = el("div", { class: "ov-block ov-paper", attrs: { "data-ctx": "paper" } });
  if (ok(paper)) {
    const life = paper.data.lifetime.k1000;
    const label = el("p", { class: "ov-label" }, [termLabel("paper", t(local.span === "life" ? "home.paperLife" : "home.paperWeek")), chip(termName("k1000"), ""), term("k1000")]);
    if (local.span === "life" && ok(life) && life.data.portfolio.principal_usd !== null) {
      label.append(moneyPopover(paperPerformance(life.data.portfolio, data.overview.data.paper_daily, "k1000", null, paperAsOf(data)), t("home.paperDetails")));
    }
    if (local.span === "week" && paper.data.week_start) label.append(el("span", { class: "tiny muted", text: t("home.weekFrom", { time: dateText(paper.data.week_start) }) }));
    p.append(label, ...(local.span === "life" ? paperLife(data, paper) : paperWeek(paper)).filter(Boolean));
  } else p.append(...notices(paper));

  const l = el("div", { class: "ov-block ov-live", attrs: { "data-ctx": "live" } });
  if (ok(live)) {
    const perf = livePerformance(live, data.overview.data.reconciliation);
    const notes = { fees: t("home.liveFeesNote"), costs: t("home.liveCostsNote"), hodl: t("home.liveHodlNote") };
    const extra = [[termName("uncollected"), usdText(live.data.eval.fees_uncollected_usd, false), t("home.uncollectedNote")]];
    l.append(el("p", { class: "ov-label" }, [termLabel("live", t("home.liveLife")), chip(t(live.data.position_open ? "home.followsMain" : "home.flat"), "live", "wallet"),
      moneyPopover(perf, t("home.liveDetails"), { notes, extra })]));
    if (perf.principal === null) l.append(el("p", { class: "notice", text: t("home.noLivePrincipal") }));
    l.append(moneyHeadline(perf, { size: "mid", roll: "live" }), moneyFacts(perf));
    const line = trend(perf, t("home.liveTrend"));
    if (line) l.append(line);
  } else l.append(...notices(live));

  const s = el("div", { class: "ov-block ov-slots" });
  if (ok(data.slots)) {
    const { rows, total } = slotShares(data.slots.data.items);
    const legend = el("ul", { class: "ov-legend" });
    // The legend shows slot equity only. A slot without its own figure shows "—" plus why (never the pool fallback,
    // which is a different measure: the active pool's own book, not carried across pool switches).
    for (const r of rows) {
      const li = el("li", { class: `tone-${r.slot}` }, [el("i"), el("span", { text: slotName(r.slot) }),
        el("b", { class: "num", text: r.own ? usdText(r.value, false) : "—" }), el("span", { class: "num muted", text: r.share !== null ? `${Math.round(r.share * 100)}%` : "—" })]);
      if (!r.own) li.append(el("span", { class: "legend-note", text: t("equity.unknown") }));
      legend.append(li);
    }
    s.append(el("p", { class: "ov-label" }, [termLabel("slot_equity", t("home.slotMoney")), chip(termName("k1000"), "")]), el("div", { class: "ov-donut" }, [
      donut(total ? rows.map((r) => ({ value: r.value, tone: r.slot })) : [], { title: t("home.donutTitle"), size: 112, center: total ? `$${Math.round(total).toLocaleString(locale())}` : "—", sub: t(total ? "home.donutTotal" : "home.donutPartial") }), legend]));
  } else s.append(...notices(data.slots));

  grid.append(p, l, s);
  section.append(head, grid);
  return section;
}

export function render(data, ctx) {
  const nodes = [healthStrip(data), overview(data, ctx), attention(data)].filter(Boolean);
  const pair = el("div", { class: "grid grid-2" }, [liveCard(data), breakdown(data, ctx)]);
  nodes.push(pair, slotsCard(data), recentCard(data));
  return nodes;
}

