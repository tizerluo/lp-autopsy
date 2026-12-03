// 仓位：概况条（纸面至今：本金 / 当前 / 赚了）→ 三个槽（至今账、本周账、区间刻度尺、风控、最近决定）→ 池的终身账。
"use strict";

import { divergingBar, rangeBar, rangeState } from "../charts.js";
import { isWaiting, ok, paperAsOf, paperPerformance, slotShares } from "../model.js";
import { moneyFacts, moneyHeadline, moneyPopover } from "../money.js";
import { term, termLabel, termName, termsPopover } from "../glossary.js";
import { has, numText, t, tm as tmText, tn } from "../i18n.js";
import { card, chip, delta, el, metric, notices, plain, slotHint, slotName, stats, tabs, time, usdText } from "../ui.js";

const SORTS = ["total", "total_pct", "net", "days", "pair"];
const ARMS = ["primary", "k0.5", "k2", "strict"];
const local = { arm: null, scale: null, sort: "total", all: false };

// Risk level as a chip with its「i」; the name always comes from the glossary (暂停重铺 / 退出槽位 / …).
function levelChip(level) {
  if (!level || level === "none") return null;
  const name = termName(level);
  return el("span", { class: "row tight" }, [chip(name, level === "exit_slot" || level === "halt_all" ? "bad" : "warn"), name !== level ? term(level) : null]);
}

function summary(data) {
  const items = ok(data.slots) ? data.slots.data.items : [];
  const weekly = items.map((item) => (item.available ? (item.data.scales.k1000 || {}).wtd_net_usd : null));
  const weekSum = items.length && weekly.every((v) => typeof v === "number" && Number.isFinite(v)) ? weekly.reduce((a, b) => a + b, 0) : null;
  const paper = data.overview && data.overview.data ? data.overview.data.paper : null;
  const life = ok(paper) ? paper.data.lifetime.k1000 : null;
  const perf = ok(life) ? paperPerformance(life.data.portfolio, data.overview.data.paper_daily, "k1000", null, paperAsOf(data)) : null;
  // Short state for the strip: "等待数据" while lpbot has not exported the figures, else "数据不可用".
  const waiting = perf && perf.principal !== null ? null : ok(life) || isWaiting(life || paper) ? t("common.waiting") : t("common.unavailable");
  return stats([
    [t("pos.paperPrincipal"), usdText(perf ? perf.principal : null, false), waiting || t("pos.threeSlots")],
    [t("money.equity"), usdText(perf ? perf.equity : null, false), waiting || (perf.days !== null ? t("money.ran", { days: t("unit.days", { n: numText(perf.days, 1) }) }) : "")],
    [termName("pnl"), perf ? delta(perf.pnl, "usd") : usdText(null), waiting || (perf.pct !== null ? t("pos.rate", { pct: `${perf.pct >= 0 ? "+" : "−"}${numText(Math.abs(perf.pct), 2)}%` }) : "")],
    [t("pos.weekNet"), delta(weekSum, "usd"), t("pos.threeSlots")],
  ]);
}

// Each slot card carries a stable context (data-ctx) so focus can return to the same card after a redraw.
function slotCard(item, share, daily, asOf) {
  const node = slotCardBody(item, share, daily, asOf);
  node.dataset.ctx = `slot:${item.slot}`;
  return node;
}

function slotCardBody(item, share, daily, asOf) {
  const name = slotName(item.slot);
  if (!item.available) return card(name, slotHead(item.slot), notices(item), `slot-card tone-${item.slot}`);
  const d = item.data;
  const chips = el("div", { class: "row" });
  const follows = d.live_open === false ? "pos.liveFollowsFlat" : "pos.liveFollows";
  chips.append(d.real_money ? chip(t(follows), "live", "wallet") : chip(t(d.real_money === null ? "pos.liveUnknown" : "pos.paperOnly")), term(d.real_money ? "live" : "paper"));
  const inRange = rangeState(d.range);
  if (d.range) chips.append(inRange === true ? chip(t("pos.inRange"), "good") : inRange === false ? chip(t("pos.outRange"), "warn") : chip(t("range.unknown"), "warn"));
  const level = levelChip(d.kill_level);
  if (level) chips.append(level);
  const children = [el("div", {}, [el("p", { class: "pair", text: d.name || d.pair }), el("p", { class: "key", text: d.pool || t("pos.noPool") })]), chips];
  const k = d.scales.k1000 || Object.values(d.scales)[0];
  // Since inception first (what went in, what it is worth, what it made); the week below is secondary.
  const life = el("div", { class: "slot-money" });
  if (k.lifetime) {
    const perf = paperPerformance(k.lifetime, daily, "k1000", item.slot, asOf);
    life.append(el("p", { class: "ov-label" }, [el("span", { text: t("pos.lifeStandard") }), moneyPopover(perf, t("pos.lifeDetails", { slot: slotName(item.slot) }))]),
      moneyHeadline(perf, { size: "mid" }), moneyFacts(perf));
  } else {
    life.append(el("p", { class: "ov-label" }, [el("span", { text: t("pos.lifeStandard") })]), el("p", { class: "tiny muted", text: t("pos.lifeWaiting") }));
  }
  children.push(life);
  // Seven rows in every card (head, pool, chips, since start, range, this week, last decision) so the three cards line
  // up side by side (CSS subgrid, .slot-grid); a missing range or decision keeps its row as an empty .slot-fill.
  children.push(d.range ? rangeBar(d.range, { tone: item.slot }) : el("div", { class: "slot-fill" }));
  const week = el("div", { class: "slot-week" });
  children.push(week);
  week.append(el("p", { class: "ov-label", text: t("common.thisWeek") }), el("div", { class: "metrics" }, [
    metric(share.label, usdText(share.value, false), share.share !== null ? t("pos.shareOfThree", { note: share.note, pct: Math.round(share.share * 100) }) : share.note),
    metric(termLabel("net"), delta(k.wtd_net_usd, "usd"), delta(k.wtd_net_pct, "pct")),
    metric(termLabel("fees"), usdText(k.wtd_fees_usd, false), el("span", {}, tn("pos.costsOf", { usd: el("span", { class: "num", text: usdText(k.wtd_costs_usd, false) }) }))),
    metric(termLabel("hodl"), delta(k.wtd_hodl_pct, "pct")),
  ]));
  if (d.scales.dust) {
    const dust = d.scales.dust;
    week.append(el("p", { class: "kpi-sub" }, [el("span", { text: t("pos.dustWeekNet", { scale: termName("dust") }) }), delta(dust.wtd_net_usd, "usd"), delta(dust.wtd_net_pct, "pct"), term("dust")]));
  }
  if (d.last_decision) {
    // The server sends the decision's words as message trees (t.label / t.plain) as well as Chinese text.
    const words = d.last_decision.t;
    const decision = el("div", { class: "decision" }, [el("b", { text: t("pos.lastDecision", { label: words ? words.label : d.last_decision.label }) })]);
    // UI-T13: a hold / refusal / block under the management rules is logged once when it begins and then rechecked
    // every 5 minutes, so its time is when the state started (server flag `ongoing`, humanize.decision).
    if (d.last_decision.iso) decision.append(" · ", d.last_decision.ongoing ? el("span", {}, tn("pos.decisionSince", { time: time(d.last_decision.iso) })) : time(d.last_decision.iso));
    decision.append(el("span", { class: "muted", text: words ? tmText(words.plain) : d.last_decision.plain }));
    children.push(decision);
  } else children.push(el("div", { class: "slot-fill" }));
  return card(name, slotHead(item.slot), children, `slot-card slot-grid tone-${item.slot}`);
}

function slotHead(slot) {
  return el("span", { class: "row tight" }, [el("span", { class: "sub", text: slotHint(slot) }), term(slot)]);
}

function select(label, options, value, onChange) {
  const node = el("select");
  for (const [key, text] of options) {
    const option = el("option", { text });
    option.value = key;
    node.append(option);
  }
  node.value = value;
  node.addEventListener("change", () => onChange(node.value));
  return el("label", { class: "field" }, [label, node]);
}

function poolsCard(data, ctx) {
  const response = data.pools;
  if (!ok(response)) return card(t("pos.ledger"), null, notices(response), "", "coins");
  const d = response.data;
  local.arm = d.arms.includes(local.arm) ? local.arm : d.arms.includes(d.default_arm) ? d.default_arm : d.arms[0];
  local.scale = d.scales.includes(local.scale) ? local.scale : d.scales.includes(d.default_scale) ? d.default_scale : d.scales[0];
  // Scale and arm codes (k1000 / dust / primary / k0.5 / k2 / strict) are shown as 中文名（原词） with an explanation.
  const field = (label, keys, control) => el("div", { class: "field tab-field" }, [el("span", { class: "row tight" }, [label, termsPopover(t("pos.whichKinds", { label }), keys)]), control]);
  const filters = el("div", { class: "filters" }, [
    field(t("common.scale"), d.scales, tabs(t("common.scale"), d.scales.map((s) => [s, termName(s)]), local.scale, (v) => { local.scale = v; ctx.rerender(); })),
    field(termName("arm"), ["arm", ...d.arms.filter((a) => ARMS.includes(a))], tabs(termName("arm"), d.arms.map((a) => [a, termName(a)]), local.arm, (v) => { local.arm = v; ctx.rerender(); })),
    select(t("pos.sort"), SORTS.map((key) => [key, t(`sort.${key}`)]), local.sort, (v) => { local.sort = v; ctx.rerender(); }),
  ]);
  const rows = d.items.filter((row) => row.arm === local.arm && row.scale === local.scale);
  const key = local.sort;
  rows.sort((a, b) => key === "pair" ? a.pair.localeCompare(b.pair) : (b[key] ?? -Infinity) - (a[key] ?? -Infinity));
  const maxAbs = Math.max(0, ...rows.map((row) => Math.abs(row.total ?? 0)));
  const visible = local.all ? rows : rows.slice(0, 10);
  const list = el("div", { class: "pool-list" }, [el("div", { class: "t-head pool-head", attrs: { "aria-hidden": "true" } }, [
    el("span", { text: t("pos.colPool") }), el("span", { class: "pool-head-bar", text: t("pos.colBar") }), el("span", { text: t("sort.total") })])]);
  for (const row of visible) {
    const item = el("div", { class: "pool-row" });
    const meta = [slotName(row.slot), has(`poolState.${row.state}`) ? t(`poolState.${row.state}`) : row.state, t("unit.days", { n: numText(row.days, 1) })];
    if (row.n_remint !== null && row.n_remint !== undefined) meta.push(t("pos.remints", { n: row.n_remint }));
    const title = el("div", { class: `pool-title tone-${row.slot}` }, [el("p", { class: "name" }, [el("i", { class: "swatch" }), row.pair]), el("p", { class: "meta", text: meta.join(" · ") })]);
    const level = levelChip(row.kill_level);
    if (level) title.append(level);
    item.append(title);
    item.append(el("div", { class: "figure" }, [delta(row.total, "usd"), el("span", { class: "tiny" }, [delta(row.total_pct, "pct")])]));
    item.append(el("div", { class: "bar" }, [divergingBar(row.total, maxAbs)]));
    item.append(el("div", { class: "extra" }, [
      el("span", {}, tn("pos.rowNet", { usd: delta(row.net, "usd"), pct: delta(row.net_pct, "pct") })),
      el("span", {}, tn("pos.rowFees", { pct: plain(row.fee_pct, 2, "%") })),
      el("span", {}, tn("pos.costsOf", { usd: plain(row.cost_pct, 2, "%") })),
    ]));
    list.append(item);
  }
  const children = [filters, ...notices(response), rows.length ? list : el("p", { class: "empty", text: t("pos.emptyLedger") })];
  if (rows.length > 10) {
    const more = el("button", { class: "text-button", text: local.all ? t("common.collapse") : t("pos.showAll", { n: rows.length }), attrs: { type: "button" } });
    more.addEventListener("click", () => { local.all = !local.all; ctx.rerender(); });
    children.push(el("div", { class: "link-row" }, [more]));
  }
  const date = /\d{4}-\d{2}-\d{2}/.exec(d.source || "");
  children.push(el("p", { class: "tiny muted", text: t("pos.ledgerNote") + (date ? t("pos.dataDate", { date: date[0] }) : "") }));
  return card(t("pos.ledger"), t("pos.poolCount", { n: rows.length }), children, "", "coins");
}

export function render(data, ctx) {
  const nodes = [el("div", { class: "page-title" }, [el("h1", { text: t("nav.positions") }), el("p", { text: t("pos.intro") })]), summary(data)];
  if (!ok(data.slots)) nodes.push(card(t("home.slots"), null, notices(data.slots)));
  else {
    if (data.slots.warnings.length) nodes.push(el("div", {}, notices(data.slots)));
    const shares = slotShares(data.slots.data.items).rows;
    const daily = data.overview && data.overview.data ? data.overview.data.paper_daily : null;
    nodes.push(el("div", { class: "grid grid-3" }, data.slots.data.items.map((item, n) => slotCard(item, shares[n], daily, paperAsOf(data)))));
  }
  nodes.push(poolsCard(data, ctx));
  return nodes;
}
