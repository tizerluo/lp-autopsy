// 提醒：概况条 → 需要你做的事 → 暂停与受限 | 进行中的事项 → 告警时间线（人话，按类别 Tab 筛选）。
"use strict";

import { isImportant, levelName, ok, todo } from "../model.js";
import { term, termName, termsPopover } from "../glossary.js";
import { clockText, has, t, tm, tn } from "../i18n.js";
import { anyZhOnly, card, chip, dateText, dayKey, el, fillTimes, icon, localText, notices, slotName, stats, tabs, time, untilText, zhOnlyMark } from "../ui.js";

const FILTERS = ["important", "risk", "pool", "system", "all"];
const SEVERITY = ["danger", "warn", "notice"];
const local = { filter: "important", all: false };
// Risk words that appear in alert titles and hold lists; explained together wherever alerts are listed.
export const RISK_TERMS = ["no_remint", "exit_slot", "freeze", "halt_all", "cooldown", "week_loss", "usd_stop", "slot_line", "live_drawdown",
  "drawdown_alert", "backup"];
const STOP_TERMS = { portfolio_week_loss_satellite_stop: "week_loss", usd_stop: "usd_stop", slot_line: "slot_line" };

// A timed stop's slot ("组合" when it names none) and reason, from the dictionary.
export function stopText(stop) {
  return { slot: stop.slot ? slotName(stop.slot) : t("word.portfolio"), reason: has(`trigger.${stop.trigger}`) ? t(`trigger.${stop.trigger}`) : stop.trigger };
}

// A decision item's title; when any of its fields (title / note / kind) has no English, one "Chinese only" mark
// follows the title .
function itemTitle(title, zhOnly) {
  const node = localText(title, { tag: "h4", mark: false });
  if (zhOnly) node.append(" ", zhOnlyMark());
  return node;
}

export function todoList(items) {
  const list = el("ul", { class: "todo" });
  for (const item of items) {
    const li = el("li");
    li.append(el("span", { class: `mark ${item.tone}` }, [icon(item.icon)]));
    const title = itemTitle(item.title, anyZhOnly(item.title, item.body, item.tag));
    // One term, or several in one「i」(a stopped paper program also names the feed that stopped it).
    if (Array.isArray(item.term)) title.append(termsPopover(termName(item.term[0]), item.term));
    else if (item.term) title.append(term(item.term));
    li.append(title);
    const body = el("p", {}, [localText(item.body || "", { mark: false })]);
    if (item.tag) {
      const tag = chip(localText(item.tag, { mark: false }));
      if (item.ref) tag.title = item.ref;
      body.prepend(tag, " ");
    }
    li.append(body);
    if (item.cmd) li.append(el("code", { class: "cmd", text: item.cmd, attrs: { "aria-label": item.cmdLabel || t("todo.cmdLabel") } }));
    list.append(li);
  }
  return list;
}

// The to-do card body shared by 总览 and 提醒: unreadable sources make the list "unknown", never "nothing to do".
export function todoBody(state, limit = Infinity) {
  const nodes = state.unknown.map((u) => el("p", { class: "notice error", text: t(u.error ? "todo.unknownWith" : "todo.unknown", { source: u.source, error: u.error }) }));
  if (state.items.length) nodes.push(todoList(state.items.slice(0, limit)));
  else if (!state.unknown.length) nodes.push(el("p", { class: "ok-line" }, [icon("check"), t("todo.none")]));
  if (state.later.length) {
    const more = el("details", { class: "more" }, [el("summary", { text: t("todo.later", { n: state.later.length }) }), todoList(state.later)]);
    more.dataset.key = "later";
    nodes.push(more);
  }
  return nodes;
}

export function eventNode(row) {
  const li = el("li", { class: `event sev-${row.severity}` });
  li.append(el("span", { class: "stripe", attrs: { "aria-hidden": "true" } }));
  const title = el("h5");
  if (SEVERITY.includes(row.severity)) title.append(el("span", { class: "sev", text: t(`severity.${row.severity}`) }));
  // The server sends each alert as message trees (t.title / t.body) as well as Chinese text; prefer the trees.
  const words = row.t || null;
  title.append(words ? tm(words.title, row.times) : row.title);
  li.append(title, time(row.iso, clockText(row.iso)));
  const body = words ? tm(words.body, row.times) : row.body ? fillTimes(row.body, row.times) : "";
  if (body) li.append(el("p", { text: body }));
  if (row.count > 1) li.append(el("p", { class: "repeat", text: t("inbox.repeat", { n: row.count, first: dateText(row.first_iso) }) }));
  return li;
}

function holdsCard(data) {
  const titleText = t("inbox.holds");
  if (!ok(data.controls)) return card(titleText, null, notices(data.controls), "", "shield");
  const c = data.controls.data;
  const children = notices(data.controls);
  // The portfolio drawdown alert limits what the owner approves (not what the bot does) until it is acknowledged.
  if (c.drawdown_alert) {
    children.push(el("ul", { class: "todo" }, [el("li", {}, [el("span", { class: "mark warn" }, [icon("alert")]),
      el("h4", {}, [t("inbox.alertTitle"), term("drawdown_alert")]), el("p", { text: t("inbox.alertLimits") })])]));
  }
  if (c.timed_stops.length) {
    const list = el("ul", { class: "todo" });
    for (const stop of c.timed_stops) {
      const li = el("li");
      const title = el("h4", { text: t("inbox.stopTitle", stopText(stop)) });
      if (STOP_TERMS[stop.trigger]) title.append(term(STOP_TERMS[stop.trigger]));
      li.append(el("span", { class: "mark" }, [icon("pause")]), title);
      li.append(el("p", {}, tn("inbox.stopUntil", { time: time(stop.until_iso, dateText(stop.until_iso)), left: untilText(stop.until_iso) })));
      list.append(li);
    }
    children.push(list);
  }
  const restricted = c.restricted_pools;
  if (restricted.length) {
    children.push(el("p", { class: "kpi-label", text: t("inbox.restricted", { n: restricted.length }) }));
    const groups = new Map();
    for (const pool of restricted) {
      if (!groups.has(pool.kill_level)) groups.set(pool.kill_level, []);
      groups.get(pool.kill_level).push(pool);
    }
    const list = el("div");
    for (const [level, pools] of groups) {
      const tone = level === "exit_slot" || level === "halt_all" ? "bad" : "warn";
      const chips = el("div", { class: "chips" }, pools.map((pool) =>
        chip(`${pool.pair} · ${slotName(pool.slot)}${pool.active ? t("inbox.inUse") : ""}`, pool.active ? tone : "")));
      const head = el("div", { class: "row" }, [chip(t("inbox.levelCount", { level: levelName(level), n: pools.length }), tone)]);
      if (termName(level) !== level) head.append(term(level));
      list.append(el("div", { class: "level-group" }, [head, chips]));
    }
    children.push(list, el("p", { class: "tiny muted" }, [t("inbox.cooldownNote"), term("cooldown")]));
  }
  if (!c.timed_stops.length && !restricted.length && !c.drawdown_alert) children.push(el("p", { class: "ok-line" }, [icon("check"), t("inbox.noHolds")]));
  return card(titleText, null, children, "", "shield");
}

function matches(filter, row) {
  return filter === "all" ? true
    : filter === "important" ? isImportant(row)
      : filter === "pool" ? row.category === "pool" || row.category === "owner"
        : row.category === filter;
}

function alertsCard(data, ctx) {
  const all = ok(data.alerts) ? data.alerts.data.items : [];
  const options = FILTERS.map((key) => [key, ok(data.alerts) ? t("inbox.filterCount", { label: t(`filter.${key}`), n: all.filter((row) => matches(key, row)).length }) : t(`filter.${key}`)]);
  const toggle = tabs(t("inbox.filterLabel"), options, local.filter, (key) => { local.filter = key; ctx.rerender(); });
  if (!ok(data.alerts)) return card(t("inbox.timeline"), null, [toggle, ...notices(data.alerts)], "", "activity");
  const rows = all.filter((row) => matches(local.filter, row));
  const children = [toggle, ...notices(data.alerts)];
  const groups = new Map();
  for (const row of rows) {
    const key = dayKey(row.iso);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(row);
  }
  const timeline = el("div");
  let shown = 0;
  for (const [day, all] of groups) {
    if (!local.all && shown >= 15) break;
    const items = local.all ? all : all.slice(0, 15 - shown);
    shown += items.length;
    timeline.append(el("div", { class: "day" }, [el("h4", { text: day }), el("ul", { class: "events" }, items.map(eventNode))]));
  }
  children.push(rows.length ? timeline : el("p", { class: "empty", text: t("inbox.emptyFilter") }));
  if (rows.length > 15) {
    const more = el("button", { class: "text-button", text: local.all ? t("common.collapse") : t("inbox.showAll", { n: rows.length }), attrs: { type: "button" } });
    more.addEventListener("click", () => { local.all = !local.all; ctx.rerender(); });
    children.push(el("div", { class: "link-row" }, [more]));
  }
  return card(t("inbox.timeline"), el("span", { class: "row" }, [el("span", { class: "sub", text: t("inbox.timelineSub", { h: data.alerts.data.window_hours, shown: rows.length, total: all.length }) }), termsPopover(t("common.riskTerms"), RISK_TERMS)]),
    children, "", "activity");
}

function progressCard(data) {
  if (!ok(data.decisions)) return card(t("inbox.progress"), null, notices(data.decisions), "", "clock");
  const rows = data.decisions.data.items.filter((row) => !row.owner_action);
  const list = el("ul", { class: "todo" }, rows.map((row) => {
    const li = el("li");
    li.append(el("span", { class: "mark info" }, [icon("arrow")]), itemTitle(row.title, anyZhOnly(row.title, row.note, row.kind)));
    const p = el("p", {}, [localText(row.note, { mark: false })]);
    // The id (e.g. C100) is an internal reference: kept as a tooltip, not shown as text.
    const status = chip(localText(row.kind, { mark: false }));
    status.title = row.id;
    p.prepend(status, " ");
    li.append(p);
    return li;
  }));
  return card(t("inbox.progress"), el("span", { class: "sub" }, tn("inbox.updated", { time: time(data.decisions.data.updated) })),
    [rows.length ? list : el("p", { class: "empty", text: t("common.none") })], "", "clock");
}

// Counts first, exchange-header style. An unreadable source shows "—" and says so, never 0.
function summary(data, state) {
  const c = ok(data.controls) ? data.controls.data : null;
  const important = ok(data.alerts) ? data.alerts.data.items.filter(isImportant).length : null;
  return stats([
    [t("inbox.statTodo"), state.unknown.length ? (state.items.length ? `${state.items.length}+` : "—") : String(state.items.length), state.unknown.length ? t("inbox.statTodoUnknown") : t("inbox.statTodoLater", { n: state.later.length })],
    [t("inbox.statTimed"), c ? String(c.timed_stops.length) : "—", c ? t("inbox.statTimedNote") : t("inbox.statTimedUnknown")],
    [t("inbox.statRestricted"), c ? String(c.restricted_pools.length) : "—", t("inbox.statRestrictedNote")],
    [t("inbox.statImportant"), important === null ? "—" : String(important), ok(data.alerts) ? t("inbox.withinHours", { h: data.alerts.data.window_hours }) : t("inbox.alertsUnknown")],
  ]);
}

// Count chip for the to-do card (shared with 总览).
export function todoBadge(state) {
  const count = state.items.length;
  return state.unknown.length ? chip(count ? t("todo.countMaybe", { n: count }) : t("todo.statusUnknown"), "bad") : count ? chip(t("todo.count", { n: count }), "warn") : null;
}

export function render(data, ctx) {
  const state = todo(data);
  const todoCard = card(t("todo.title"), el("span", { class: "row" }, [todoBadge(state), termsPopover(termName("release"), ["release"])].filter(Boolean)),
    [...todoBody(state), el("p", { class: "tiny muted", text: t("inbox.readOnly") })], "", "list");
  return [
    el("div", { class: "page-title" }, [el("h1", { text: t("nav.inbox") }), el("p", { text: t("inbox.intro") })]),
    summary(data, state), todoCard, el("div", { class: "grid grid-2" }, [holdsCard(data), progressCard(data)]), alertsCard(data, ctx),
  ];
}
