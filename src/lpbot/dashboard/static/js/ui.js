// Shared DOM helpers and formatters. Dynamic text is only ever written with textContent.
"use strict";

// Icons: Lucide 1.61.0 (ISC), one vendored module per icon; each exports its SVG child nodes as data.
import HomeIcon from "../vendor/lucide-1.61.0/icons/house.mjs";
import LayersIcon from "../vendor/lucide-1.61.0/icons/layers.mjs";
import BellIcon from "../vendor/lucide-1.61.0/icons/bell.mjs";
import FlaskIcon from "../vendor/lucide-1.61.0/icons/flask-conical.mjs";
import RadarIcon from "../vendor/lucide-1.61.0/icons/radar.mjs";
import WalletIcon from "../vendor/lucide-1.61.0/icons/wallet.mjs";
import SlidersIcon from "../vendor/lucide-1.61.0/icons/sliders-horizontal.mjs";
import RefreshIcon from "../vendor/lucide-1.61.0/icons/refresh-cw.mjs";
import SunIcon from "../vendor/lucide-1.61.0/icons/sun.mjs";
import MoonIcon from "../vendor/lucide-1.61.0/icons/moon.mjs";
import AutoIcon from "../vendor/lucide-1.61.0/icons/sun-moon.mjs";
import AlertIcon from "../vendor/lucide-1.61.0/icons/triangle-alert.mjs";
import PauseIcon from "../vendor/lucide-1.61.0/icons/circle-pause.mjs";
import CheckIcon from "../vendor/lucide-1.61.0/icons/check.mjs";
import LockIcon from "../vendor/lucide-1.61.0/icons/lock.mjs";
import ArrowIcon from "../vendor/lucide-1.61.0/icons/arrow-right.mjs";
import ListIcon from "../vendor/lucide-1.61.0/icons/list-checks.mjs";
import ActivityIcon from "../vendor/lucide-1.61.0/icons/activity.mjs";
import CoinsIcon from "../vendor/lucide-1.61.0/icons/coins.mjs";
import TrophyIcon from "../vendor/lucide-1.61.0/icons/trophy.mjs";
import ShieldIcon from "../vendor/lucide-1.61.0/icons/shield-alert.mjs";
import ClockIcon from "../vendor/lucide-1.61.0/icons/clock.mjs";
import FileIcon from "../vendor/lucide-1.61.0/icons/file-text.mjs";
import CandleIcon from "../vendor/lucide-1.61.0/icons/chart-candlestick.mjs";
import InfoIcon from "../vendor/lucide-1.61.0/icons/info.mjs";
import { dateText, has, locale, numText, pick, t, tm } from "./i18n.js";

export { dateText, numText };
// Slot names and one-line hints come from the dictionary; an unknown slot id is shown as is.
export const slotName = (slot) => (has(`slot.${slot}`) ? t(`slot.${slot}`) : String(slot));
export const slotHint = (slot) => (has(`slotHint.${slot}`) ? t(`slotHint.${slot}`) : "");
const SVG_NS = "http://www.w3.org/2000/svg";
const moneyFormats = {};
const money = () => (moneyFormats[locale()] ||= new Intl.NumberFormat(locale(), { minimumFractionDigits: 2, maximumFractionDigits: 2 }));

export function el(tag, options = {}, children = []) {
  const node = document.createElement(tag);
  if (typeof options === "string") options = { text: options };
  if (options.text !== undefined && options.text !== null) node.textContent = String(options.text);
  if (options.class) node.className = options.class;
  for (const [key, value] of Object.entries(options.attrs || {})) node.setAttribute(key, value);
  for (const child of [].concat(children)) if (child) node.append(child);
  return node;
}

export function svg(tag, attrs = {}, children = []) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  for (const child of [].concat(children)) if (child) node.append(child);
  return node;
}

export const ICONS = {
  home: HomeIcon,
  layers: LayersIcon,
  bell: BellIcon,
  flask: FlaskIcon,
  radar: RadarIcon,
  wallet: WalletIcon,
  sliders: SlidersIcon,
  refresh: RefreshIcon,
  sun: SunIcon,
  moon: MoonIcon,
  auto: AutoIcon,
  alert: AlertIcon,
  pause: PauseIcon,
  check: CheckIcon,
  lock: LockIcon,
  arrow: ArrowIcon,
  list: ListIcon,
  activity: ActivityIcon,
  coins: CoinsIcon,
  trophy: TrophyIcon,
  shield: ShieldIcon,
  clock: ClockIcon,
  file: FileIcon,
  candle: CandleIcon,
  info: InfoIcon,
};

// Built with createElementNS from the icon's node list (never innerHTML); colour follows currentColor.
export function icon(name, label) {
  const node = svg("svg", { viewBox: "0 0 24 24", class: "icon", "aria-hidden": label ? "false" : "true" },
    (ICONS[name] || ICONS.alert).map(([tag, attrs]) => svg(tag, attrs)));
  if (label) { node.setAttribute("role", "img"); node.setAttribute("aria-label", label); }
  return node;
}

export const isNum = (value) => typeof value === "number" && Number.isFinite(value);

function direction(value) {
  return !isNum(value) || Math.abs(value) < 0.005 ? "flat" : value > 0 ? "up" : "down";
}

export function usdText(value, signed = true) {
  if (!isNum(value)) return "—";
  const sign = value < -0.004 ? "−" : signed && value > 0.004 ? "+" : "";
  return `${sign}$${money().format(Math.abs(value))}`;
}

export function pctText(value, signed = true, digits = 2) {
  if (!isNum(value)) return "—";
  const sign = value < 0 && Math.abs(value) >= 0.5 * 10 ** -digits ? "−" : signed && value > 0 ? "+" : "";
  return `${sign}${numText(Math.abs(value), digits)}%`;
}

// Gains and losses carry an arrow and a sign as well as a colour, so meaning never depends on colour alone.
// `roll` names a headline number that may count up on first load / manual refresh (see rollNumbers).
export function delta(value, kind = "usd", { size = "", arrow = false, signed = true, roll = "" } = {}) {
  const dir = direction(value);
  const node = el("span", { class: `num ${signed ? dir : "flat"} ${size}`.trim() });
  if (arrow && dir !== "flat" && isNum(value)) node.append(el("span", { class: "arrow", text: dir === "up" ? "▲" : "▼", attrs: { "aria-hidden": "true" } }));
  node.append(kind === "pct" ? pctText(value, signed) : usdText(value, signed));
  if (arrow && isNum(value) && dir !== "flat") node.setAttribute("aria-label", t(dir === "up" ? "common.gainAria" : "common.lossAria", { value: node.textContent.replace(/[▲▼]/g, "") }));
  if (roll && isNum(value)) Object.assign(node.dataset, { roll, value: String(value), kind, signed: signed ? "1" : "0" });
  return node;
}

// Current values of the rollable numbers under root, keyed by their roll name.
export function rollValues(root) {
  const values = {};
  for (const node of root.querySelectorAll("[data-roll]")) values[node.dataset.roll] = Number(node.dataset.value);
  return values;
}

// Count headline numbers from their previous value (0 on first load) to the new one in at most `ms`.
// Only the visible number moves: arrow, colour and screen-reader label are the final value's from the first frame, and
// a roll never passes through the opposite sign.
export function rollNumbers(root, from = {}, ms = 400) {
  if (typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  for (const node of root.querySelectorAll("[data-roll]")) {
    // Crossing zero starts from 0, so the sign shown never contradicts the final arrow / colour.
    const target = Number(node.dataset.value), previous = from[node.dataset.roll];
    const start = isNum(previous) && previous * target > 0 ? previous : 0;
    const text = [...node.childNodes].reverse().find((child) => child.nodeType === Node.TEXT_NODE);
    if (!text || !isNum(target) || start === target) continue;
    const format = (v) => (node.dataset.kind === "pct" ? pctText(v, node.dataset.signed === "1") : usdText(v, node.dataset.signed === "1"));
    const final = text.data;
    if (!node.hasAttribute("aria-label")) node.setAttribute("aria-label", final);
    const t0 = performance.now();
    const step = (now) => {
      const p = Math.min(1, (now - t0) / ms), eased = 1 - (1 - p) ** 3;
      text.data = p < 1 ? format(start + (target - start) * eased) : final;
      if (p < 1) requestAnimationFrame(step);
    };
    text.data = format(start);
    requestAnimationFrame(step);
  }
}

export function plain(value, digits = 2, suffix = "") {
  return el("span", { class: "num", text: isNum(value) ? `${numText(value, digits)}${suffix}` : "—" });
}

export function price(value) {
  if (!isNum(value)) return "—";
  const abs = Math.abs(value);
  const digits = abs >= 1000 ? 0 : abs >= 1 ? 2 : abs >= 0.01 ? 4 : 6;
  return value.toLocaleString(locale(), { maximumFractionDigits: digits, minimumFractionDigits: Math.min(digits, 2) });
}

export function chip(text, tone = "", iconName) {
  const node = el("span", { class: `chip ${tone}`.trim() });
  if (iconName) node.append(icon(iconName));
  node.append(text);
  return node;
}

export function metric(label, valueNode, note) {
  // label: text, or a node (e.g. a term with its「i」).
  const box = el("div", { class: "metric" }, [label instanceof Node ? el("span", { class: "label" }, [label]) : el("span", { class: "label", text: label })]);
  const value = el("span", { class: "value" });
  value.append(valueNode instanceof Node ? valueNode : el("span", { class: "num", text: valueNode }));
  box.append(value);
  if (note) box.append(note instanceof Node ? el("span", { class: "note" }, [note]) : el("span", { class: "note", text: note }));
  return box;
}

export function card(title, sub, children = [], extraClass = "", iconName = "") {
  // title: text, or a node (e.g. bilingual data text from localText()).
  const h2 = title instanceof Node ? el("h2", {}, [title]) : el("h2", { text: title });
  if (iconName) h2.prepend(el("span", { class: "medal", attrs: { "aria-hidden": "true" } }, [icon(iconName)]));
  const head = el("div", { class: "card-head" }, [h2]);
  if (sub) head.append(sub instanceof Node ? sub : el("span", { class: "sub", text: sub }));
  return el("section", { class: `card ${extraClass}`.trim() }, [head, ...children]);
}

// An envelope's error / warnings in the current language: the message tree when the server sent one, else the text.
export function errorText(response) {
  if (response && response.error_t) return tm(response.error_t);
  return (response && response.error) || t("msg.unavailable", { reason: t("app.readFailed") });
}

export function warningTexts(response) {
  const trees = response && Array.isArray(response.warnings_t) ? response.warnings_t : null;
  return (response && response.warnings ? response.warnings : []).map((text, i) => (trees && trees[i] ? tm(trees[i]) : text));
}

export function notices(response) {
  const nodes = [];
  if (!response || !response.available) {
    nodes.push(el("p", { class: "notice error", text: errorText(response) }));
    return nodes;
  }
  for (const warning of warningTexts(response)) nodes.push(el("p", { class: "notice", text: warning }));
  return nodes;
}

// A data-file item (several fields) is "Chinese only" in the English interface when any of its fields falls back to
// Chinese; the item then carries one mark (zhOnlyMark) and its fields are rendered with mark: false.
export const anyZhOnly = (...values) => values.some((value) => value !== null && value !== undefined && value !== "" && pick(value).zhOnly);
export const zhOnlyMark = () => el("small", { class: "zh-only", text: t("common.chineseOnly") });

// Text from a data file ("…" or {"zh": …, "en": …}). In English, Chinese-only text keeps lang="zh-CN" and gets a
// small "Chinese only" mark after it (mark: false when the item already carries one, e.g. on its title). With no tag /
// class asked for and nothing to mark, it is just the string.
export function localText(value, { tag = "", class: className = "", mark = true } = {}) {
  const { text, zhOnly } = pick(value);
  if (!zhOnly && !tag && !className) return text;
  const node = el(tag || "span", { class: className || undefined });
  if (!zhOnly) { node.textContent = text; return node; }
  node.append(el("span", { text, attrs: { lang: "zh-CN" } }));
  if (mark) node.append(" ", zhOnlyMark());
  return node;
}

// Fill {name} placeholders in server text with times.name (ISO), formatted in the device time zone.
export function fillTimes(text, times = {}) {
  return String(text).replace(/\{(\w+)\}/g, (match, key) => (times && times[key] ? dateText(times[key]) : "—"));
}

export function time(value, text) {
  const node = el("time", { text: text || dateText(value) });
  node.dateTime = value;
  return node;
}

export function ago(seconds) {
  if (!isNum(seconds)) return t("time.unknown");
  if (seconds < 90) return t("time.justNow");
  if (seconds < 3600) return t("time.minutesAgo", { n: Math.round(seconds / 60) });
  if (seconds < 86400) return t("time.hoursAgo", { h: Math.floor(seconds / 3600), m: Math.round((seconds % 3600) / 60) });
  return t("time.daysAgo", { n: Math.floor(seconds / 86400) });
}

export function untilText(value) {
  const ms = new Date(value).getTime() - Date.now();
  if (!Number.isFinite(ms)) return "";
  if (ms <= 0) return t("time.expired");
  const hours = ms / 3600000;
  return hours >= 24 ? t("time.leftDays", { d: Math.floor(hours / 24), h: Math.round(hours % 24) }) : t("time.leftHours", { h: Math.max(1, Math.round(hours)) });
}

// Underlined tabs (aria-pressed buttons); `onPick` gets the option key. Used for scale / arm / alert filters.
export function tabs(label, options, value, onPick) {
  const group = el("div", { class: "segmented", attrs: { role: "group", "aria-label": label } });
  for (const [key, text] of options) {
    const button = el("button", { text, attrs: { type: "button", "aria-pressed": String(value === key) } });
    button.addEventListener("click", () => onPick(key));
    group.append(button);
  }
  return group;
}

// ---------- popover (details on demand) ----------
// One component for desktop and phone: hover opens it where the device can hover, a click / tap / Enter toggles it,
// Esc closes it and returns focus to the trigger, a tap outside or focus leaving closes it. Built with
// createElement / textContent only. At most one popover is open at a time.
let popSeq = 0;
let openPop = null;
const closeListeners = [];

// The app defers background redraws while a popover is open; it registers here to redraw as soon as one closes,
// whatever closed it (Esc, outside tap, focus leaving, hover leaving, a second click).
export function onPopoverClose(fn) {
  closeListeners.push(fn);
}

function closeOpenPop(target) {
  if (openPop && !openPop.wrap.contains(target)) openPop.close(false);
}

// `label` is the visible trigger text; with no text the trigger is the icon alone and `ariaLabel` names it.
export function popover(label, title, children, { icon: iconName = "info", label: ariaLabel = "" } = {}) {
  const id = `pop-${++popSeq}`;
  const attrs = { type: "button", "aria-expanded": "false", "aria-controls": id, "aria-haspopup": "dialog" };
  if (!label) attrs["aria-label"] = ariaLabel || title;
  const button = el("button", { class: label ? "pop-trigger" : "pop-trigger icon-only", attrs },
    label ? [icon(iconName), el("span", { text: label })] : [icon(iconName)]);
  // tabindex -1: clicking inside the panel keeps focus within the popover instead of closing it.
  const panel = el("div", { class: "popover", attrs: { id, role: "dialog", "aria-label": title, tabindex: "-1" } }, [el("p", { class: "pop-title", text: title }), ...children]);
  panel.hidden = true;
  // Stable key across redraws (titles are unique on a page): lets the app put focus back on the redrawn trigger.
  button.dataset.pop = title;
  const wrap = el("span", { class: "pop" }, [button, panel]);
  let timer = null;
  let pinned = false;  // opened by click / tap / keyboard: stays until closed explicitly; hover-only opens do not
  const state = { wrap, close: null, place: () => {} };
  // Desktop: fixed position next to the trigger, so no scrolling / clipping ancestor (e.g. a metrics grid with
  // overflow: hidden) can cut it off; flips above when there is more room there. Phones: CSS bottom sheet.
  state.place = () => {
    for (const prop of ["left", "top", "width", "maxHeight"]) panel.style[prop] = "";
    if (typeof button.getBoundingClientRect !== "function" || !(window.innerWidth > 600)) return;
    const r = button.getBoundingClientRect(), vw = window.innerWidth, vh = window.innerHeight, gap = 8, edge = 12;
    const width = Math.min(360, vw - 2 * edge);
    const below = vh - r.bottom - gap - edge, above = r.top - gap - edge;
    const room = below >= Math.min(panel.scrollHeight, 280) || below >= above ? below : above;
    const height = Math.min(panel.scrollHeight, room);
    panel.style.width = `${width}px`;
    panel.style.maxHeight = `${Math.max(120, room)}px`;
    panel.style.left = `${Math.min(Math.max(edge, r.right - width), vw - width - edge)}px`;
    panel.style.top = `${room === below ? r.bottom + gap : Math.max(edge, r.top - gap - height)}px`;
  };
  const open = () => {
    clearTimeout(timer);
    if (openPop && openPop !== state) openPop.close(false);
    panel.hidden = false;
    state.place();
    button.setAttribute("aria-expanded", "true");
    wrap.dataset.open = "true";
    openPop = state;
  };
  state.close = (returnFocus) => {
    clearTimeout(timer);
    panel.hidden = true;
    button.setAttribute("aria-expanded", "false");
    delete wrap.dataset.open;
    const wasOpen = openPop === state;
    pinned = false;
    if (wasOpen) openPop = null;
    if (returnFocus) button.focus();
    if (wasOpen) for (const fn of closeListeners) fn();
  };
  button.addEventListener("click", () => {
    if (panel.hidden) { open(); pinned = true; } else if (!pinned) pinned = true; else state.close(false);
  });
  wrap.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !panel.hidden) { event.preventDefault(); state.close(true); }
  });
  wrap.addEventListener("focusout", (event) => { if (!event.relatedTarget || !wrap.contains(event.relatedTarget)) state.close(false); });
  const canHover = typeof window.matchMedia === "function" && window.matchMedia("(hover: hover) and (pointer: fine)").matches;
  if (canHover) {
    wrap.addEventListener("mouseenter", () => { clearTimeout(timer); timer = setTimeout(open, 120); });
    wrap.addEventListener("mouseleave", () => { clearTimeout(timer); if (!pinned) timer = setTimeout(() => state.close(false), 220); });
  }
  if (popSeq === 1 && typeof document !== "undefined") {
    document.addEventListener("pointerdown", (event) => closeOpenPop(event.target));
    // Keep an open popover next to its trigger while the page scrolls or the window resizes.
    const follow = () => { if (openPop) openPop.place(); };
    if (typeof window.addEventListener === "function") {
      window.addEventListener("scroll", follow, { passive: true, capture: true });
      window.addEventListener("resize", follow);
    }
  }
  return wrap;
}

export function isPopoverOpen() {
  return openPop !== null;
}

// Label / value rows for a popover body.
export function detailList(rows) {
  return el("dl", { class: "details" }, rows.flatMap(([label, value, note]) => [
    el("dt", { text: label }),
    el("dd", {}, [value instanceof Node ? value : el("span", { class: "num", text: value }), note ? el("span", { class: "note", text: note }) : null]),
  ]));
}

// Summary strip at the top of a page: label over a number, hairline-separated like an exchange header.
export function stats(items) {
  return el("dl", { class: "stats" }, items.map(([label, value, note]) => el("div", { class: "stat" }, [
    el("dt", { text: label }), el("dd", {}, [value instanceof Node ? value : el("span", { class: "num", text: value })]),
    note ? el("dd", { class: "stat-note", text: note }) : null])));
}

export function linkRow(href, text) {
  const link = el("a", { text, attrs: { href } });
  link.append(icon("arrow"));
  return el("div", { class: "link-row" }, [link]);
}

export function dayKey(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? t("time.unknownDay") : date.toLocaleDateString(locale(), { month: "long", day: "numeric", weekday: "short" });
}

export const store = {
  get(key) { try { return window.localStorage.getItem(key); } catch (error) { return null; } },
  set(key, value) { try { window.localStorage.setItem(key, value); } catch (error) { /* storage blocked: keep in-memory only */ } },
};
