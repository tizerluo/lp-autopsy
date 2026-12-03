// Language (docs/design.md §7): the current language, dictionary lookup, server message trees, data-file text, and
// the number / date formats that depend on the language. Pages call t() at render time, so switching the language
// is a redraw. Templates use {name}, {name:format} (server number formats) and {name|one|other} (English plurals).
"use strict";

import ZH from "./i18n/zh.js";
import EN from "./i18n/en.js";

export const LANGS = { zh: { locale: "zh-CN", dict: ZH }, en: { locale: "en-US", dict: EN } };
export const LANG_KEY = "lpbot-lang";
const CJK = /[㐀-鿿豈-﫿]/;
const PLACEHOLDER = /\{(\w+)(?::(\w+))?(?:\|([^|{}]*)\|([^{}]*))?\}/g;
let lang = "zh";

export const getLang = () => lang;
export const locale = () => LANGS[lang].locale;
export function setLang(next) {
  lang = next === "en" ? "en" : "zh";
}

// A missing key falls back to Chinese (and says so in the console); tests keep the two dictionaries' keys equal.
function lookup(key) {
  const own = LANGS[lang].dict[key];
  if (own !== undefined) return own;
  if (typeof console !== "undefined") console.warn(`i18n: missing ${lang} key ${key}`);
  return ZH[key];
}

export const has = (key) => ZH[key] !== undefined;

// ---------- number formats shared with the server (dashboard/messages.py FORMATS) ----------
// Python's format() rounds exact ties to even; toFixed rounds them up. Ties only exist for exactly representable
// values (2.5, 0.125), whose full expansion ends in 5 followed by zeros, so they are detected exactly.
export function fixed(x, digits) {
  const abs = Math.abs(x);
  let text = abs.toFixed(digits);
  const long = abs.toFixed(Math.min(100, digits + 60));
  if (/^50*$/.test(long.slice(-60))) {
    const down = long.slice(0, -60).replace(/\.$/, "");
    if (Number(down.slice(-1)) % 2 === 0) text = down;
  }
  return (x < 0 || Object.is(x, -0) ? "-" : "") + text;
}

const group = (text) => text.replace(/^(-?)(\d+)/, (m, sign, int) => sign + int.replace(/\B(?=(\d{3})+(?!\d))/g, ","));

function general(v) {
  // Python's "{:g}": 6 significant digits, exponent outside 1e-4 … 1e6, no trailing zeros.
  const [mantissa, exp] = v.toExponential(5).split("e").map(Number);
  const trim = (s) => (s.includes(".") ? s.replace(/0+$/, "").replace(/\.$/, "") : s);
  if (exp < -4 || exp >= 6) return `${trim(mantissa.toFixed(5))}e${exp < 0 ? "-" : "+"}${String(Math.abs(exp)).padStart(2, "0")}`;
  return trim(v.toFixed(Math.max(0, 5 - exp)));
}

const FORMATS = {
  pct0: (v) => `${fixed(v * 100, 0)}%`, pct1: (v) => `${fixed(v * 100, 1)}%`, pct2: (v) => `${fixed(v * 100, 2)}%`,
  bps: (v) => fixed(v / 100, 2),
  usd: (v) => `$${group(fixed(v, 2))}`,
  susd: (v) => `${v < -0.004 ? "−" : v > 0.004 ? "+" : ""}$${group(fixed(Math.abs(v), 2))}`,
  min: (v) => t("unit.minutes", { n: fixed(v / 60, 0) }),
  count: (v) => (Number.isInteger(v) ? fixed(v, 0) : general(v)),
  x0: (v) => fixed(v, 0), x1: (v) => fixed(v, 1),
};

// ---------- dates (device time zone, language's conventions) ----------
export function dateText(value, withYear = false) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return t("time.unavailable");
  return date.toLocaleString(locale(), { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", ...(withYear ? { year: "numeric" } : {}) });
}

// Hour and minute only (alert timeline rows).
export function clockText(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? t("time.unavailable") : date.toLocaleTimeString(locale(), { hour12: false, hour: "2-digit", minute: "2-digit" });
}

// Plain number in the current language (no grouping, fixed digits), e.g. percentages and day counts. Rounding is
// toFixed's (the exact binary value: 2.675 → "2.67", as before UI-T8); Intl would round the shortest decimal
// ("2.675" → "2.68"), so it only supplies the language's decimal separator.
const decimals = {};
export function numText(value, digits = 2) {
  const sep = (decimals[locale()] ||= new Intl.NumberFormat(locale()).formatToParts(1.5).find((part) => part.type === "decimal").value);
  return value.toFixed(digits).replace(".", sep);
}

// ---------- templates ----------
function value(param, format, times) {
  if (param === null || param === undefined) return "—";
  if (typeof Node !== "undefined" && param instanceof Node) return param;
  if (typeof param === "number") return Number.isFinite(param) ? (FORMATS[format] || FORMATS.count)(param) : "—";
  if (format) return "—";
  if (typeof param === "object") return isText(param) ? pick(param).text : tm(param, times);
  return String(param);
}

// Template → list of strings and nodes (a param may be a DOM node, e.g. a <time>).
function parts(template, params, times) {
  const out = [];
  let last = 0;
  for (const match of template.matchAll(PLACEHOLDER)) {
    const [whole, name, format, one, other] = match;
    out.push(template.slice(last, match.index));
    last = match.index + whole.length;
    if (one !== undefined) out.push(Number(params[name]) === 1 ? one : other);
    else if (Object.hasOwn(params, name)) out.push(value(params[name], format, times));
    else out.push(times && times[name] ? dateText(times[name]) : "—");
  }
  out.push(template.slice(last));
  return out.filter((part) => part !== "");
}

export function t(key, params = {}) {
  const template = lookup(key);
  return template === undefined ? key : parts(template, params, {}).join("");
}

// Same as t(), but params may be DOM nodes: returns children for el().
export function tn(key, params = {}) {
  const template = lookup(key);
  return template === undefined ? [key] : parts(template, params, {});
}

// A message tree from the server ({key, params}), a literal string, or bilingual data text; `times` fills {until}-style
// placeholders that are not params (ISO, shown in the device time zone).
export function tm(tree, times = {}) {
  if (tree === null || tree === undefined) return "";
  if (typeof tree === "string") return tree;
  if (isText(tree)) return pick(tree).text;
  if (typeof tree !== "object" || typeof tree.key !== "string") return "";
  const template = lookup(tree.key);
  if (template === undefined) return "";
  return parts(template, tree.params && typeof tree.params === "object" ? tree.params : {}, times || {}).join("");
}

// ---------- data-file text: "…" or {"zh": "…", "en": "…"} ----------
const isText = (value) => Boolean(value) && typeof value === "object" && typeof value.zh === "string";

// English shows the English text when there is one; otherwise the Chinese text, flagged so the page can mark it.
export function pick(value) {
  if (isText(value)) {
    if (lang === "en" && typeof value.en === "string" && value.en.trim()) return { text: value.en, zhOnly: false };
    return { text: value.zh, zhOnly: lang === "en" && CJK.test(value.zh) };
  }
  const text = value === null || value === undefined ? "" : String(value);
  return { text, zhOnly: lang === "en" && CJK.test(text) };
}
