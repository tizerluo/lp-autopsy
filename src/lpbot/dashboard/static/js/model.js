// Derived views shared by several pages (what needs the owner, what is important). No DOM here.
"use strict";

import { dateText, has, numText, t, tm } from "./i18n.js";

const ok = (response) => Boolean(response && response.available && response.data);
const slotName = (slot) => (has(`slot.${slot}`) ? t(`slot.${slot}`) : String(slot));
// Risk level name from the dictionary (same words as the glossary); an unknown level is shown as is.
export const levelName = (level) => (!level ? t("common.unknown") : has(`level.${level}`) ? t(`level.${level}`) : level);

// The reason inside an unavailable envelope, without the generic "数据不可用：" prefix.
export function errorReason(response) {
  const tree = response && response.error_t;
  if (tree && tree.key === "msg.unavailable" && tree.params) return tm(tree.params.reason);
  const error = response && response.error ? response.error : "";
  return error.replace(/^数据不可用：/, "");
}

// A paper exit is only real money's target (the follower polls, and skips while in flight or paused): say real money
// has no position only when its own report is fresh and shows none.
export function liveFlat(data) {
  const live = data.overview && data.overview.data ? data.overview.data.live : null;
  return ok(live) && live.data.position_open === false && !live.data.stale;
}

// Seconds as a plain span: minutes under an hour, hours (one decimal) under two days, then days. No age (a time ahead
// of the clock comes back as null) is "—", never a made-up "1 minute".
export function spanText(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds)) return "—";
  if (seconds < 3600) return t("unit.minutes", { n: Math.max(1, Math.round(seconds / 60)) });
  if (seconds < 172800) return t("unit.hours", { n: numText(seconds / 3600, 1) });
  return t("unit.days", { n: numText(seconds / 86400, 1) });
}

export const chainName = (chain) => (has(`chain.${chain}`) ? t(`chain.${chain}`) : String(chain));

// Is the system watching (/api/health; UI-T10 after E30)? Problems become to-do items, first in the list: with the
// paper program stopped, nothing applies the risk rules to real money. Undefined health (never fetched) adds nothing.
function healthItems(data) {
  const h = data.health.data, items = [];
  const flat = liveFlat(data);
  const down = h.chains.filter((row) => row.state === "down");
  const live = flat ? "health.liveFlat" : ok(data.overview) && ok(data.overview.data.live) && data.overview.data.live.data.position_open ? "health.liveOpen" : "health.liveMaybe";
  if (h.engine.state === "stopped" || h.engine.state === "slow") {
    const span = spanText(h.engine.lag_seconds);
    const cause = h.engine.cause === "snapshot" ? t("health.causeSnapshot", { span: spanText(h.engine.snapshot_age_seconds) })
      : h.engine.cause === "feed" ? t("health.causeFeed", { chains: down.map((row) => chainName(row.chain)).join(t("health.join")) }) : "";
    const terms = h.engine.cause === "feed" ? ["engine_lag", "feed_down"] : "engine_lag";
    items.push(h.engine.state === "stopped"
      ? { tone: "bad", icon: "alert", term: terms, title: t("health.stoppedTitle", { span }), body: `${t(live)}${cause}` }
      : { tone: "warn", icon: "clock", term: terms, title: t("health.slowTitle", { span }), body: `${t("health.slowBody")}${cause}` });
  }
  // A report stamped in the future proves nothing about being alive: say the times don't add up (never "slow").
  if (h.engine.cause === "clock" || h.live.cause === "clock") {
    items.push({ tone: "warn", icon: "clock", title: t("health.clockTitle"), body: t("health.clockBody") });
  }
  // A chain down while the paper program still keeps up gets its own item; otherwise it is the cause above.
  if (h.engine.state === "ok") {
    for (const row of down) {
      const since = row.ok_age_seconds === null ? t("health.neverOk") : t("health.noDataFor", { span: spanText(row.ok_age_seconds) });
      const run = row.consecutive_errors ? t("health.errorRun", { n: row.consecutive_errors }) : "";
      items.push({ tone: "bad", icon: "alert", term: "feed_down", title: t("health.feedTitle", { chain: chainName(row.chain) }), body: t("health.feedBody", { since, run }) });
    }
  }
  if (h.live.state === "stale") {
    items.push({ tone: "warn", icon: "wallet", title: t("health.followerTitle", { span: spanText(h.live.report_age_seconds) }), body: t("health.followerBody") });
  }
  return items;
}

// Everything that waits on the owner: holds that need a release command, then owner decisions marked "now".
// `unknown` lists sources that could not be read: an empty list is only "nothing to do" when it is empty too.
export function todo(data) {
  const items = [], later = [], unknown = [];
  if (ok(data.health)) items.push(...healthItems(data));
  else if (data.health) unknown.push({ source: t("todo.srcHealth"), error: errorReason(data.health) });
  if (ok(data.controls)) {
    const c = data.controls.data;
    if (c.halted) items.push({ tone: "bad", icon: "alert", title: t("todo.haltTitle"), body: t("todo.haltBody"), cmd: c.release_halt });
    // Portfolio drawdown alert (level NONE in lpbot, but it waits for the owner): only an alert, acknowledged by command.
    const alert = c.drawdown_alert;
    if (alert) {
      items.push({ tone: "warn", icon: "alert", title: t("todo.alertTitle"), term: "drawdown_alert", cmd: alert.acknowledge, cmdLabel: t("todo.ackLabel"),
        body: t("todo.alertBody", { dd: alert.drawdown, line: alert.threshold, time: alert.iso ? dateText(alert.iso) : "—" }) });
    }
    for (const slot of c.held_slots) {
      const body = slot.live ? t("todo.heldLiveBody", { slot: slotName(slot.slot), flat: liveFlat(data) ? t("todo.liveFlat") : "" }) : t("todo.heldSlotBody", { line: slot.ledger_line_armed === false ? t("todo.lineTriggered") : "" });
      items.push({ tone: "bad", icon: "pause", title: t("todo.heldSlot", { slot: slotName(slot.slot) }), cmd: slot.release, body,
        term: slot.live ? "live_drawdown" : undefined });
    }
    for (const pool of c.held_pools) {
      const until = pool.cooldown_until_iso ? t("todo.cooldownUntil", { time: dateText(pool.cooldown_until_iso) }) : "";
      items.push({ tone: "warn", icon: "pause", title: t("todo.heldPool", { pair: pool.pair }),
        body: t("todo.heldPoolBody", { level: levelName(pool.kill_level), until }), cmd: pool.release });
    }
  } else {
    unknown.push({ source: t("todo.srcControls"), error: data.controls && errorReason(data.controls) });
  }
  if (ok(data.decisions)) {
    for (const row of data.decisions.data.items) {
      if (!row.owner_action) continue;
      // title / note / kind may be bilingual data text; pages render them with localText().
      const item = { tone: "info", icon: "bell", title: row.title, body: row.note, tag: row.kind, ref: row.id };
      (row.priority === "later" ? later : items).push(item);
    }
  } else {
    unknown.push({ source: t("todo.srcDecisions"), error: data.decisions && errorReason(data.decisions) });
  }
  return { items, later, unknown };
}

// A risk event that moved money (danger / warn), an owner action or a slot switch; backup-pool noise is not.
export function isImportant(row) {
  return row.severity === "danger" || row.severity === "warn" || row.category === "owner" || row.kind === "slot_switch";
}

export function importantAlerts(data, limit = 4) {
  if (!ok(data.alerts)) return [];
  return data.alerts.data.items.filter(isImportant).slice(0, limit);
}

// Slot equity carries the switch offset across pool changes; the active pool's own book does not. When the slot
// figure is missing, show the pool figure under its own name rather than passing it off as the slot's.
// `kind`: "slot" (the slot's own figure), "pool" (the active pool's own book) or "unknown".
export function slotEquity(scale) {
  if (scale && Number.isFinite(scale.slot_equity)) return { kind: "slot", label: t("equity.slot"), value: scale.slot_equity, note: t("equity.slotNote") };
  if (scale && Number.isFinite(scale.equity)) return { kind: "pool", label: t("equity.pool"), value: scale.equity, note: t("equity.poolNote") };
  return { kind: "unknown", label: t("equity.unknown"), value: null, note: t("common.noFigure") };
}

// Slot equity split for the overview donut and the slot list. Shares exist only when every slot has its own equity
// figure: mixing a slot figure with a pool fallback would misstate the split, so then total and shares are null.
// `own` marks rows whose value really is the slot's own equity (anything else must not be shown as slot equity).
export function slotShares(items) {
  const rows = items.map((item) => {
    const scale = item.available && item.data && item.data.scales ? item.data.scales.k1000 || Object.values(item.data.scales)[0] : null;
    const equity = slotEquity(scale);
    return { slot: item.slot, ...equity, own: equity.kind === "slot" };
  });
  const total = rows.length && rows.every((row) => row.own) ? rows.reduce((sum, row) => sum + row.value, 0) : null;
  for (const row of rows) row.share = total ? row.value / total : null;
  return { rows, total };
}

// ---------- money since inception (docs/design.md §金额口径) ----------
// One definition for real money, paper portfolio and each slot. Principal is never inferred: when the file does not
// say how much went in, every derived figure is null and the page shows「—」.
export const MIN_DAYS = 3;
export const PROJECTION_DAYS = 30;
const DAY = 86_400_000;
const num = (v) => typeof v === "number" && Number.isFinite(v);

export const STALE_HOURS = 36;

// daily: [{ t: epoch ms, pnl: usd }] daily snapshots; asOf: time of the current snapshot (ms); current: optional
// { t, pnl } for "now" (real money), appended after the freshness check.
// Projection basis: "recent" = last 7 days of snapshots (all of them when fewer); "all" = the whole run's average when
// there are no usable snapshots; null with `stale` set when the newest snapshot is more than 36 h older than asOf —
// an old window must not be presented as recent.
export function performance({ principal, equity, days, start = null, fees = null, costs = null, net = null, hodl = null,
                              daily = [], current = null, asOf = null }) {
  const base = num(principal) && principal > 0 && num(equity);
  const pnl = base ? equity - principal : null;
  const pct = base ? (pnl / principal) * 100 : null;
  const enough = num(days) && days >= MIN_DAYS;
  const snapshots = daily.filter((p) => num(p.t) && num(p.pnl)).sort((a, b) => a.t - b.t);
  const lastSnapshot = snapshots.at(-1) || null;
  const stale = lastSnapshot !== null && num(asOf) && asOf - lastSnapshot.t > STALE_HOURS * 3_600_000 ? lastSnapshot.t : null;
  const points = current && num(current.t) && num(current.pnl) && stale === null ? [...snapshots, current] : snapshots;
  const result = {
    principal: base ? principal : null, equity: num(equity) ? equity : null, pnl, pct, start,
    days: num(days) ? days : null, enough, annual: null, feeApr: null, projection: null, basis: null, basisDays: null,
    stale: stale !== null ? new Date(stale).toISOString() : null,
    fees: num(fees) ? fees : null, costs: num(costs) ? costs : null, net: num(net) ? net : null, hodl: num(hodl) ? hodl : null,
    series: points,
  };
  if (!enough || pnl === null) return result;
  // Simple annualisation: return over the run, scaled to 365 days (no compounding).
  result.annual = (pct * 365) / days;
  if (result.fees !== null) result.feeApr = (result.fees / principal) * 100 * 365 / days;
  if (stale !== null) return result;
  // Projection: average daily dollar change over the last 7 days of snapshots (all of them when fewer), times 30.
  if (points.length >= 2) {
    const last = points.at(-1);
    let first = points.find((p) => last.t - p.t <= 7 * DAY);
    if (first === last) first = points.at(-2);
    const span = (last.t - first.t) / DAY;
    if (span > 0) Object.assign(result, { basis: "recent", basisDays: span, projection: ((last.pnl - first.pnl) / span) * PROJECTION_DAYS });
  } else {
    Object.assign(result, { basis: "all", basisDays: days, projection: (pnl / days) * PROJECTION_DAYS });
  }
  return result;
}

// Real money: principal and start come from the server's public projection of the follower's book.
export function livePerformance(live, recon) {
  const d = live.data, principal = d.principal_usd;
  const at = Date.parse(d.data_iso), start = num(d.start_ts) ? d.start_ts * 1000 : null;
  const daily = num(principal) && recon && recon.available ? recon.data.items.map((row) => ({ t: Date.parse(row.data_iso), pnl: row.eval.equity - principal })) : [];
  return performance({ principal, equity: d.eval.equity, days: start !== null && num(at) ? (at - start) / DAY : null,
    start: start !== null ? new Date(start).toISOString() : null, costs: d.eval.gas_usd, net: d.eval.net,
    daily, current: num(principal) ? { t: at, pnl: d.eval.equity - principal } : null, asOf: at });
}

// Paper: a lifetime block (portfolio or one slot) plus the matching column of portfolio_daily; asOf = paper snapshot time.
export function paperPerformance(block, daily, scale, slot = null, asOf = null) {
  if (!block) return performance({});
  const points = [];
  if (daily && daily.available) {
    for (const item of daily.data.items) {
      const row = item[scale] && (slot ? item[scale].slots && item[scale].slots[slot] : item[scale]);
      if (!row) continue;
      const pnl = num(row.equity_usd) && num(row.principal_usd) ? row.equity_usd - row.principal_usd : row.pnl_usd;
      points.push({ t: Date.parse(item.data_iso), pnl });
    }
  }
  return performance({ principal: block.principal_usd, equity: block.equity_usd, days: block.days, start: block.start_iso,
    fees: block.fees_usd, costs: block.costs_usd, net: block.net_usd, hodl: block.hodl_usd, daily: points,
    asOf: typeof asOf === "string" ? Date.parse(asOf) : asOf });
}

// Current paper snapshot time (engine time), used to judge whether the daily snapshots are still recent.
export function paperAsOf(data) {
  const paper = data.overview && data.overview.data ? data.overview.data.paper : null;
  if (paper && paper.available) return paper.data.data_iso;
  return data.slots && data.slots.available ? data.slots.data.data_iso : null;
}

// "等待数据" states come back from the server as unavailable sections; show them without the generic prefix.
export function isWaiting(response) {
  const tree = response && response.error_t;
  if (tree && tree.params && tree.params.reason) return String(tree.params.reason.key || "").startsWith("msg.waiting");
  return Boolean(response && response.error && response.error.includes("等待数据"));
}

export function waitingText(response) {
  if (isWaiting(response)) return errorReason(response);
  if (response && response.error_t) return tm(response.error_t);
  return response && response.error ? response.error : t("common.unavailable");
}

// Week P&L as signed contributions: fees − costs + range P&L (signed, usually negative) = net; net + price move = total.
export function breakdown(v) {
  const range = v.net - v.fees + v.costs;
  return {
    range,
    steps: [
      { label: t("breakdown.fees"), value: v.fees },
      { label: t("breakdown.costs"), value: -v.costs, hint: t("breakdown.costsHint") },
      { label: t("breakdown.range"), value: range, hint: t("breakdown.rangeHint") },
      { label: t("breakdown.hodl"), value: v.hodl, hint: t("breakdown.hodlHint") },
      { label: t("breakdown.total"), value: v.total, total: true },
    ],
  };
}

export { ok };
