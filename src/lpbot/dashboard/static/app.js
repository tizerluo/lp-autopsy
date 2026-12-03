// Entry: page registry, hash router, 60 s refresh, theme and language switches. Pages are modules that return DOM nodes.
"use strict";

import { todo } from "/static/js/model.js";
import { render as home } from "/static/js/pages/home.js";
import { render as inbox } from "/static/js/pages/inbox.js";
import { render as positions } from "/static/js/pages/positions.js";
import { render as research } from "/static/js/pages/research.js";
import { render as observe } from "/static/js/pages/observe.js";
import { LANG_KEY, getLang, locale, setLang, t } from "/static/js/i18n.js";
import { ago, el, icon, isPopoverOpen, onPopoverClose, rollNumbers, rollValues, store } from "/static/js/ui.js";

// To add a page: write a module under js/pages/, add it to PAGES below, and register its file in the server's
// fixed ASSETS table. Labels are dictionary keys (nav.*), read at render time so they follow the language.
const PAGES = [
  { hash: "#/", label: "nav.home", icon: "home", render: home },
  { hash: "#/positions", label: "nav.positions", icon: "layers", render: positions },
  { hash: "#/inbox", label: "nav.inbox", icon: "bell", render: inbox, badge: (data) => {
    const state = todo(data);
    return state.unknown.length ? "!" : state.items.length;
  } },
  { hash: "#/observe", label: "nav.observe", icon: "radar", render: observe },
  { hash: "#/research", label: "nav.research", icon: "flask", render: research },
];
const ROUTES = ["overview", "slots", "pools", "alerts", "decisions", "tournament", "controls", "health", "observe", "oos"];
const THEMES = [["auto", "theme.auto", "auto"], ["light", "theme.light", "sun"], ["dark", "theme.dark", "moon"]];
const data = {};
let refreshing = false;
let lastSignature = null;
let pointerDown = false;
let deferred = false;
// Headline numbers count up only on the first render and after a manual refresh, never on the 60 s refresh.
let rendered = false;
let rollNext = false;

const $ = (id) => document.getElementById(id);
const current = () => PAGES.find((page) => page.hash === (location.hash || "#/")) || PAGES[0];

function renderNav() {
  const nav = $("nav");
  nav.replaceChildren();
  const active = current();
  for (const page of PAGES) {
    const label = t(page.label);
    const link = el("a", { attrs: { href: page.hash } }, [icon(page.icon), el("span", { text: label })]);
    if (page === active) link.setAttribute("aria-current", "page");
    const count = page.badge ? page.badge(data) : 0;
    if (count) {
      link.append(el("span", { class: "count", text: count, attrs: { "aria-hidden": "true" } }));
      link.setAttribute("aria-label", count === "!" ? t("nav.badgeUnknown", { page: label }) : t("nav.badgeCount", { page: label, n: count }));
    }
    nav.append(link);
  }
}

// An open <details> is recognised by its data-key (stable across languages), else by its summary text.
const detailsKey = (summary) => summary.parentElement.dataset.key || summary.textContent;

// Redraw the current page. `keep` preserves scroll position and open <details> (used by refreshes, in-page
// controls and the language switch); a navigation passes keep = false and starts at the top.
function renderView(keep = true) {
  const view = $("view");
  const page = current();
  document.title = page.hash === "#/" ? t("app.name") : t("app.pageTitle", { page: t(page.label) });
  const scroll = window.scrollY;
  const open = new Set([...view.querySelectorAll("details[open] > summary")].map(detailsKey));
  const before = rollValues(view);
  const roll = rollNext;
  rollNext = false;
  // A redraw replaces every node; if focus was on a popover trigger (e.g. just closed with Esc), move it to the
  // same trigger in the new page so keyboard users do not land on <body>.
  // Titles repeat (each slot card has its own「相对拿着不动」), so a trigger's identity is its title plus the nearest
  // data-ctx around it (e.g. "slot:satellite"); counting positions alone breaks when a card above disappears.
  const identity = (node) => {
    let ctx = "";
    for (let up = node.parentNode; up && up !== view; up = up.parentNode) {
      if (up.dataset && up.dataset.ctx) { ctx = up.dataset.ctx; break; }
    }
    return `${ctx}|${node.dataset.pop}`;
  };
  const sameIdentity = (id) => [...view.querySelectorAll("[data-pop]")].filter((node) => identity(node) === id);
  const active = document.activeElement;
  const focusId = active && view.contains(active) && active.dataset && active.dataset.pop !== undefined ? identity(active) : undefined;
  const focusIndex = focusId !== undefined ? sameIdentity(focusId).indexOf(active) : -1;
  try {
    view.replaceChildren(...page.render(data, { rerender: () => renderView(true) }));
    if (focusId !== undefined) {
      const matches = sameIdentity(focusId);
      const again = matches[focusIndex] || matches[0];
      if (again) again.focus({ preventScroll: true });
    }
    if (roll) rollNumbers(view, rendered ? before : {});
    rendered = true;
  } catch (error) {
    view.replaceChildren(el("p", { class: "notice error", text: t("app.renderError") }));
    console.error(error);
  }
  for (const summary of view.querySelectorAll("details > summary")) if (open.has(detailsKey(summary))) summary.parentElement.open = true;
  if (keep) window.scrollTo(0, scroll);
  renderNav();
}

// A background refresh must not swallow a tap, close an open dropdown or an open details popover: wait until the
// pointer is up, no <select> in the page has focus and no popover is open, then redraw once.
function busy() {
  const active = document.activeElement;
  return pointerDown || isPopoverOpen() || (active && active.tagName === "SELECT" && $("view").contains(active));
}

function renderWhenIdle() {
  if (!busy()) { deferred = false; renderView(true); return; }
  deferred = true;
}

function flushDeferred() {
  if (deferred) setTimeout(renderWhenIdle, 0);
}

// Ages tick every refresh; ignore them so unchanged data does not redraw the page. System-health ages count in
// 5-minute steps instead: with the paper program stopped nothing else changes, yet "stopped X ago" must keep growing.
const HEALTH_AGES = new Set(["lag_seconds", "ok_age_seconds", "report_age_seconds"]);
function signature() {
  return JSON.stringify(data, (key, value) => (key === "age_seconds" || key === "snapshot_age_seconds" ? undefined
    : HEALTH_AGES.has(key) && typeof value === "number" ? Math.floor(value / 300) : value));
}

function renderFreshness() {
  const box = $("freshness");
  const overview = data.overview && data.overview.available ? data.overview.data : null;
  const paper = overview && overview.paper.available ? overview.paper.data : null;
  const live = overview && overview.live.available ? overview.live.data : null;
  const failed = ROUTES.some((route) => !data[route] || !data[route].available);
  const stale = (paper && paper.stale) || (live && live.stale);
  box.className = `freshness${failed ? " is-error" : stale ? " is-stale" : ""}`;
  // No age (engine or snapshot time ahead of the clock) is not "just now": the times don't add up.
  const clock = paper && (paper.age_seconds === null || paper.snapshot_age_seconds === null);
  const text = !paper ? t("app.paperUnavailable") : clock ? t("app.paperClock") : t("app.paperAge", { ago: ago(paper.age_seconds) });
  box.replaceChildren(el("span", { class: "dot", attrs: { "aria-hidden": "true" } }), el("span", { text }),
    el("span", { class: "label-long", text: failed ? t("app.partly") : stale ? t("app.stale") : "" }));
}

async function load(route) {
  try {
    const response = await fetch(`/api/${route}`, { cache: "no-store", signal: AbortSignal.timeout(12000) });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    data[route] = await response.json();
  } catch (error) {
    const reason = { key: error.name === "TimeoutError" ? "app.timeout" : "app.offline", params: {} };
    const error_t = { key: "msg.unavailable", params: { reason } };
    data[route] = { available: false, data: null, warnings: [], error: t("msg.unavailable", { reason: t(reason.key) }), error_t, warnings_t: [] };
  }
}

async function refresh(manual = false) {
  if (refreshing) return;
  refreshing = true;
  $("refresh").setAttribute("aria-busy", "true");
  try {
    await Promise.all(ROUTES.map(load));
    renderFreshness();
    const next = signature();
    if (next !== lastSignature) {
      lastSignature = next;
      rollNext = manual || !rendered;
      renderWhenIdle();
    }
  } finally {
    refreshing = false;
    $("refresh").removeAttribute("aria-busy");
  }
}

function applyTheme(mode) {
  if (mode === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = mode;
  const [, label, iconName] = THEMES.find(([key]) => key === mode);
  const button = $("theme");
  button.replaceChildren(icon(iconName));
  button.setAttribute("aria-label", t("theme.aria", { mode: t(label) }));
  button.title = t("theme.title", { mode: t(label) });
}

let themeMode = "auto";

function initTheme() {
  const stored = store.get("lpbot-theme");
  themeMode = stored === "light" || stored === "dark" ? stored : "auto";
  applyTheme(themeMode);
  $("theme").addEventListener("click", () => {
    themeMode = THEMES[(THEMES.findIndex(([key]) => key === themeMode) + 1) % THEMES.length][0];
    store.set("lpbot-theme", themeMode);
    applyTheme(themeMode);
  });
}

// ---------- language ----------
// theme.js picked the language before first paint (stored choice, else the browser language) and set <html lang>;
// without it the page stays Chinese. Switching redraws in place: no reload, no refetch; scroll, open <details>,
// tabs and filters are kept.
function applyStatic() {
  for (const node of document.querySelectorAll("[data-i18n]")) node.textContent = t(node.dataset.i18n);
  for (const node of document.querySelectorAll("[data-i18n-label]")) node.setAttribute("aria-label", t(node.dataset.i18nLabel));
  const button = $("lang");
  if (button) {
    button.replaceChildren(...["zh", "en"].flatMap((code, i) => [i ? el("span", { class: "sep", text: "/", attrs: { "aria-hidden": "true" } }) : null,
      el("span", { class: code === getLang() ? "on" : "", text: code === "zh" ? "中" : "EN", attrs: { "aria-hidden": "true", lang: code === "zh" ? "zh-CN" : "en" } })]).filter(Boolean));
    button.setAttribute("aria-label", t("lang.aria"));
    button.title = t("lang.aria");
  }
}

function applyLang(next) {
  setLang(next);
  document.documentElement.setAttribute("lang", locale() === "zh-CN" ? "zh-CN" : "en");
  applyStatic();
  applyTheme(themeMode);
  if (rendered) {
    renderFreshness();
    renderView(true);
  } else renderNav();
}

function initLang() {
  const declared = document.documentElement.getAttribute ? document.documentElement.getAttribute("lang") || "" : "";
  applyLang(/^en/i.test(declared) ? "en" : "zh");
  const button = $("lang");
  if (button) button.addEventListener("click", () => {
    const next = getLang() === "zh" ? "en" : "zh";
    store.set(LANG_KEY, next);
    applyLang(next);
  });
}

$("refresh").replaceChildren(icon("refresh"));
$("refresh").addEventListener("click", () => refresh(true));
document.addEventListener("pointerdown", () => { pointerDown = true; }, true);
document.addEventListener("pointerup", () => { pointerDown = false; flushDeferred(); }, true);
document.addEventListener("pointercancel", () => { pointerDown = false; flushDeferred(); }, true);
document.addEventListener("focusout", flushDeferred, true);
onPopoverClose(flushDeferred);
window.addEventListener("hashchange", () => {
  renderView(false);
  window.scrollTo(0, 0);
  $("view").focus({ preventScroll: true });
});
initTheme();
initLang();
refresh();
setInterval(() => refresh(false), 60_000);
