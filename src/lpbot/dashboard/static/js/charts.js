// Hand-drawn SVG charts (no library, nothing loaded from outside). Colours come from CSS classes / tokens; a chart's
// `tone` class (up / down / brand / slot) sets --tone, which its lines and fills use.
"use strict";

import { t } from "./i18n.js";
import { el, isNum, price, svg, usdText } from "./ui.js";

let uid = 0;

function label(x, y, text, attrs = {}) {
  const node = svg("text", { x, y, ...attrs });
  node.textContent = text;
  return node;
}

// A point's x label: a date ("2026-10-22" → "10-22"), or "now" for the live point appended after the daily ones.
function pointLabel(point) {
  return point.now ? t("chart.now") : shortDate(point.label);
}

function shortDate(value) {
  const parts = String(value).split("-");
  return parts.length === 3 ? `${parts[1]}-${parts[2]}` : String(value);
}

// Monotone cubic (Fritsch–Carlson): smooth, but never invents a peak or dip between two points.
export function smoothPath(coords) {
  const n = coords.length;
  if (n < 3) return coords.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const dx = [], m = [], t = [];
  for (let i = 0; i < n - 1; i += 1) { dx.push(coords[i + 1][0] - coords[i][0]); m.push((coords[i + 1][1] - coords[i][1]) / dx[i]); }
  t.push(m[0]);
  for (let i = 1; i < n - 1; i += 1) t.push(m[i - 1] * m[i] <= 0 ? 0 : (3 * (dx[i - 1] + dx[i])) / ((2 * dx[i] + dx[i - 1]) / m[i - 1] + (dx[i] + 2 * dx[i - 1]) / m[i]));
  t.push(m[n - 2]);
  let d = `M${coords[0][0].toFixed(1)},${coords[0][1].toFixed(1)}`;
  for (let i = 0; i < n - 1; i += 1) {
    const [x0, y0] = coords[i], [x1, y1] = coords[i + 1], h = dx[i] / 3;
    d += ` C${(x0 + h).toFixed(1)},${(y0 + t[i] * h).toFixed(1)} ${(x1 - h).toFixed(1)},${(y1 - t[i + 1] * h).toFixed(1)} ${x1.toFixed(1)},${y1.toFixed(1)}`;
  }
  return d;
}

// One document listener for all charts (pages redraw often): a tap outside a chart hides its readout.
let outsideBound = false;
function bindOutsideTap() {
  if (outsideBound || typeof document === "undefined") return;
  outsideBound = true;
  document.addEventListener("pointerdown", (e) => {
    for (const probe of document.querySelectorAll(".line-chart .probe")) {
      if (!probe.ownerSVGElement.contains(e.target)) probe.setAttribute("visibility", "hidden");
    }
  });
}

// Hover / touch / arrow keys show one point's value; the readout is text, never innerHTML.
function attachProbe(root, coords, points, format, H, top, bottom) {
  const guide = svg("line", { y1: top - 6, y2: H - bottom, class: "probe-line" });
  const dot = svg("circle", { r: 5, class: "probe-dot" });
  const box = svg("rect", { height: 22, rx: 11, class: "probe-box" });
  const text = svg("text", { class: "probe-text", "text-anchor": "middle" });
  const probe = svg("g", { class: "probe", visibility: "hidden" }, [guide, box, text, dot]);
  root.append(probe);
  let current = -1;
  const show = (i) => {
    current = Math.max(0, Math.min(points.length - 1, i));
    const [cx, cy] = coords[current];
    text.textContent = `${pointLabel(points[current])}  ${format(points[current].value)}`;
    const w = Math.max(70, text.textContent.length * 6.6 + 16), W = Number(root.getAttribute("viewBox").split(" ")[2]);
    const bx = Math.min(W - w - 2, Math.max(2, cx - w / 2));
    guide.setAttribute("x1", cx); guide.setAttribute("x2", cx);
    dot.setAttribute("cx", cx); dot.setAttribute("cy", cy);
    box.setAttribute("x", bx); box.setAttribute("y", 1); box.setAttribute("width", w);
    text.setAttribute("x", bx + w / 2); text.setAttribute("y", 16);
    probe.setAttribute("visibility", "visible");
  };
  const nearest = (event) => {
    const r = root.getBoundingClientRect(), W = Number(root.getAttribute("viewBox").split(" ")[2]);
    const x = ((event.clientX - r.left) / r.width) * W;
    let best = 0;
    coords.forEach(([cx], i) => { if (Math.abs(cx - x) < Math.abs(coords[best][0] - x)) best = i; });
    return best;
  };
  root.setAttribute("tabindex", "0");
  root.addEventListener("pointermove", (e) => show(nearest(e)));
  root.addEventListener("pointerdown", (e) => show(nearest(e)));
  // Touch lifts fire pointerleave right after the tap; keep the readout until the next tap elsewhere.
  root.addEventListener("pointerleave", (e) => { if (e.pointerType !== "touch") probe.setAttribute("visibility", "hidden"); });
  bindOutsideTap();
  root.addEventListener("blur", () => probe.setAttribute("visibility", "hidden"));
  root.addEventListener("keydown", (e) => {
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); show(current < 0 ? points.length - 1 : current + (e.key === "ArrowRight" ? 1 : -1)); }
  });
}

// Daily series: smooth line with gradient area, highlighted last point, value probe on hover / touch.
export function lineChart(points, { title, format = usdText, height = 150, tone = "brand" } = {}) {
  const W = 340, H = height, left = 10, right = 10, top = 30, bottom = 24;
  const values = points.map((p) => p.value).filter(isNum);
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: `chart line-chart tone-${tone}`, role: "img", "aria-label": title || t("chart.line") });
  if (!values.length) return root;
  let min = Math.min(...values), max = Math.max(...values);
  const pad = (max - min) * 0.18 || Math.abs(max) * 0.01 || 1;
  min -= pad; max += pad;
  const x = (i) => points.length === 1 ? W / 2 : left + 18 + (i * (W - left - right - 36)) / (points.length - 1);
  const y = (v) => top + ((max - v) * (H - top - bottom)) / (max - min);
  const id = `g-${++uid}`;
  root.append(svg("defs", {}, [
    svg("linearGradient", { id: `${id}-a`, x1: 0, x2: 0, y1: 0, y2: 1 }, [svg("stop", { offset: "0%", class: "area-top" }), svg("stop", { offset: "100%", class: "area-bottom" })]),
    svg("linearGradient", { id: `${id}-s`, x1: 0, x2: 1, y1: 0, y2: 0 }, [svg("stop", { offset: "0%", class: "stroke-a" }), svg("stop", { offset: "100%", class: "stroke-b" })]),
  ]));
  for (let i = 0; i < 3; i += 1) {
    const gy = top + (i * (H - top - bottom)) / 2;
    root.append(svg("line", { x1: left, x2: W - right, y1: gy, y2: gy, class: "grid-line" }));
  }
  const coords = points.map((p, i) => [x(i), y(p.value)]);
  if (coords.length > 1) {
    const line = smoothPath(coords);
    root.append(svg("path", { d: `${line} L${coords.at(-1)[0].toFixed(1)},${H - bottom} L${coords[0][0].toFixed(1)},${H - bottom} Z`, fill: `url(#${id}-a)` }));
    root.append(svg("path", { d: line, class: "series", stroke: `url(#${id}-s)` }));
  }
  const dense = points.length > 7;
  points.forEach((p, i) => {
    const [cx, cy] = coords[i], last = i === points.length - 1;
    if (last) root.append(svg("circle", { cx, cy, r: 9, class: "halo" }));
    root.append(svg("circle", { cx, cy, r: last ? 4.6 : 3, class: last ? "point last" : "point" }));
    if (!dense || i === 0 || last) {
      root.append(label(cx, cy - 10, format(p.value), { "text-anchor": "middle", class: last ? "value-label strong" : "value-label" }));
      root.append(label(cx, H - 6, pointLabel(p), { "text-anchor": "middle" }));
    }
  });
  attachProbe(root, coords, points, format, H, top, bottom);
  return root;
}

// Compact trend for KPI tiles: no labels, end point marked.
export function sparkline(values, { title, tone = "brand", width = 160, height = 44 } = {}) {
  const nums = values.filter(isNum);
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, class: `spark tone-${tone}`, role: "img", "aria-label": title || t("chart.trend") });
  if (nums.length < 2) return root;
  const min = Math.min(...nums), max = Math.max(...nums), span = max - min || 1;
  const coords = nums.map((v, i) => [4 + (i * (width - 12)) / (nums.length - 1), 6 + ((max - v) * (height - 12)) / span]);
  const id = `s-${++uid}`;
  const line = smoothPath(coords);
  root.append(svg("defs", {}, [svg("linearGradient", { id, x1: 0, x2: 0, y1: 0, y2: 1 }, [svg("stop", { offset: "0%", class: "area-top" }), svg("stop", { offset: "100%", class: "area-bottom" })])]));
  root.append(svg("path", { d: `${line} L${coords.at(-1)[0].toFixed(1)},${height} L${coords[0][0].toFixed(1)},${height} Z`, fill: `url(#${id})` }));
  root.append(svg("path", { d: line, class: "spark-line" }));
  const [ex, ey] = coords.at(-1);
  root.append(svg("circle", { cx: ex, cy: ey, r: 6, class: "halo" }), svg("circle", { cx: ex, cy: ey, r: 3, class: "spark-end" }));
  return root;
}

// Donut of several parts (slot equity); each part keeps its slot colour.
export function donut(parts, { title, size = 150, center = "", sub = "" } = {}) {
  const r = 52, c = 2 * Math.PI * r, total = parts.reduce((s, p) => s + (isNum(p.value) && p.value > 0 ? p.value : 0), 0);
  const root = svg("svg", { viewBox: "0 0 150 150", width: size, height: size, class: "donut", role: "img", "aria-label": title || t("chart.share") });
  root.append(svg("circle", { cx: 75, cy: 75, r, class: "ring-track" }));
  let run = 0;
  for (const part of parts) {
    if (!(isNum(part.value) && part.value > 0) || !total) continue;
    const len = (part.value / total) * c, gap = 3;
    root.append(svg("circle", { cx: 75, cy: 75, r, class: `donut-arc tone-${part.tone}`, "stroke-dasharray": `${Math.max(0.1, len - gap).toFixed(2)} ${c.toFixed(2)}`, "stroke-dashoffset": (-run).toFixed(2), transform: "rotate(-90 75 75)" }));
    run += len;
  }
  root.append(label(75, 74, center, { "text-anchor": "middle", class: "donut-center" }));
  root.append(label(75, 94, sub, { "text-anchor": "middle", class: "donut-sub" }));
  return root;
}

// One row of signed contributions as a proportional strip (fees vs costs / range / price move).
export function compositionBar(steps, { title } = {}) {
  const total = steps.reduce((s, x) => s + (isNum(x.value) ? Math.abs(x.value) : 0), 0) || 1;
  const wrap = el("div", { class: "comp" });
  const strip = el("div", { class: "comp-strip", attrs: { role: "img", "aria-label": title || t("chart.composition") } });
  const keys = el("div", { class: "comp-keys" });
  for (const step of steps) {
    if (!isNum(step.value)) continue;
    const part = el("span", { class: `comp-part ${step.value >= 0 ? "up" : "down"}` });
    part.style.flexGrow = String(Math.max(0.02, Math.abs(step.value) / total));
    strip.append(part);
    keys.append(el("span", {}, [el("i", { class: step.value >= 0 ? "up" : "down" }), `${step.label} `, el("b", { class: "num", text: usdText(step.value) })]));
  }
  wrap.append(strip, keys);
  return wrap;
}

const WATERFALL_W = 340, WATERFALL_SIDE = 6;

// Rough width of an 11px axis label in viewBox units (CJK ≈ 1em, Latin ≈ 0.56em): does it fit under one bar?
export function axisFits(text, columns) {
  const width = [...String(text)].reduce((sum, ch) => sum + (/[\u3400-\u9fff\uff00-\uffef]/.test(ch) ? 11 : 6.2), 0);
  return width <= (WATERFALL_W - 2 * WATERFALL_SIDE) / columns - 4;
}

// Where the week's dollars came from: fees up, costs / divergence / price move down, net bar last.
// `hints: false` leaves the hints off the axis (the caller shows them elsewhere) and lets a label too wide for its
// bar take the hint row as a second line.
export function waterfall(steps, { title, hints = true } = {}) {
  const W = WATERFALL_W, H = 196, top = 24, bottom = 40, left = WATERFALL_SIDE, right = WATERFALL_SIDE;
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart", role: "img", "aria-label": title || t("chart.breakdown") });
  let run = 0;
  const bars = steps.map((step) => {
    if (step.total) return { ...step, from: 0, to: step.value };
    const bar = { ...step, from: run, to: run + step.value };
    run += step.value;
    return bar;
  });
  const extent = bars.flatMap((b) => [b.from, b.to]).concat(0);
  let min = Math.min(...extent), max = Math.max(...extent);
  const pad = (max - min) * 0.08 || 1;
  min -= pad; max += pad;
  const y = (v) => top + ((max - v) * (H - top - bottom)) / (max - min);
  const slot = (W - left - right) / bars.length, bw = Math.min(46, slot * 0.58);
  root.append(svg("line", { x1: left, x2: W - right, y1: y(0), y2: y(0), class: "zero-line" }));
  bars.forEach((bar, i) => {
    const cx = left + slot * i + slot / 2;
    const y1 = y(Math.max(bar.from, bar.to)), y2 = y(Math.min(bar.from, bar.to));
    const cls = bar.total ? "bar-total" : bar.value >= 0 ? "bar-up" : "bar-down";
    root.append(svg("rect", { x: cx - bw / 2, y: y1, width: bw, height: Math.max(1.5, y2 - y1), rx: 5, class: cls }));
    if (i < bars.length - 1 && !bars[i + 1].total) {
      root.append(svg("line", { x1: cx + bw / 2, x2: cx + slot - bw / 2, y1: y(bar.to), y2: y(bar.to), class: "connector" }));
    }
    const above = bar.value >= 0;
    root.append(label(cx, above ? y1 - 7 : y2 + 15, usdText(bar.value), { "text-anchor": "middle", class: "value-label" }));
    const split = bar.label.lastIndexOf(" ");
    if (!hints && split > 0 && !axisFits(bar.label, bars.length)) {
      root.append(label(cx, H - 20, bar.label.slice(0, split), { "text-anchor": "middle" }));
      root.append(label(cx, H - 6, bar.label.slice(split + 1), { "text-anchor": "middle" }));
      return;
    }
    root.append(label(cx, H - 20, bar.label, { "text-anchor": "middle" }));
    if (hints && bar.hint) root.append(label(cx, H - 6, bar.hint, { "text-anchor": "middle" }));
  });
  return root;
}

// In range: true / false from the file, else computed from valid ticks, else null (unknown — never shown as "in").
export function rangeState(range) {
  if (!range) return null;
  if (range.in_range === true || range.in_range === false) return range.in_range;
  const { tick_lower: lo, tick_upper: hi, tick } = range;
  return isNum(lo) && isNum(hi) && isNum(tick) && hi > lo ? lo <= tick && tick < hi : null;
}

// Indexed by rangeState(): true / false / null; read at render time so it follows the language.
export const RANGE_TEXT = { get true() { return t("range.in"); }, get false() { return t("range.out"); }, get null() { return t("range.unknown"); } };

// The position's price range as a ruler: graduated track, gradient band, pin at the current price.
export function rangeBar(range, { tone = "main" } = {}) {
  const wrap = el("div", { class: `range ruler tone-${tone}` });
  if (!range) return wrap;
  const { tick_lower: lo, tick_upper: hi, tick } = range;
  const state = rangeState(range);
  const span = hi - lo, dlo = lo - span * 0.6, dhi = hi + span * 0.6;
  const W = 300, x = (t) => ((Math.min(dhi, Math.max(dlo, t)) - dlo) / (dhi - dlo)) * W;
  const root = svg("svg", { viewBox: `0 0 ${W} 46`, preserveAspectRatio: "none", role: "img", "aria-label": RANGE_TEXT[state] });
  const id = `r-${++uid}`;
  root.append(svg("defs", {}, [svg("linearGradient", { id, x1: 0, x2: 1, y1: 0, y2: 0 }, [svg("stop", { offset: "0%", class: "band-a" }), svg("stop", { offset: "100%", class: "band-b" })])]));
  root.append(svg("rect", { x: 0, y: 20, width: W, height: 8, rx: 4, class: "track" }));
  for (let i = 0; i <= 20; i += 1) {
    const tx = (i * W) / 20, major = i % 5 === 0;
    root.append(svg("line", { x1: tx, x2: tx, y1: major ? 32 : 34, y2: 38, class: major ? "tick major" : "tick" }));
  }
  const band = svg("rect", { x: x(lo), y: 17, width: x(hi) - x(lo), height: 14, rx: 7, class: state === false ? "band out" : "band" });
  if (state !== false) band.style.fill = `url(#${id})`;
  root.append(band);
  if (isNum(tick)) {
    const px = x(tick);
    root.append(svg("line", { x1: px, x2: px, y1: 9, y2: 36, class: "pin-line" }));
    root.append(svg("path", { d: `M${px - 5},4 L${px + 5},4 L${px},10 Z`, class: "pin" }));
  }
  wrap.append(root);
  const now = isNum(range.price_lower) && isNum(tick) ? range.price_lower * 1.0001 ** (tick - lo) : null;
  wrap.append(el("div", { class: "ends" }, [
    el("span", { class: "num", text: price(range.price_lower) }),
    el("span", { class: `now ${state === false ? "out" : ""}` }, [RANGE_TEXT[state], now ? t("range.nowPrice", { price: price(now) }) : ""]),
    el("span", { class: "num", text: price(range.price_upper) }),
  ]));
  return wrap;
}

// Centre-anchored bar for one pool's dollar result relative to the largest absolute result in the list.
export function divergingBar(value, maxAbs) {
  const W = 200, mid = W / 2;
  const root = svg("svg", { viewBox: `0 0 ${W} 8`, preserveAspectRatio: "none", "aria-hidden": "true" });
  root.append(svg("rect", { x: 0, y: 3, width: W, height: 2, rx: 1, class: "axis" }));
  if (isNum(value) && maxAbs > 0) {
    const w = Math.max(1.5, (Math.abs(value) / maxAbs) * mid);
    root.append(svg("rect", { x: value >= 0 ? mid : mid - w, y: 0, width: w, height: 8, rx: 3, class: value >= 0 ? "pos" : "neg" }));
  }
  root.append(svg("rect", { x: mid - 0.75, y: 0, width: 1.5, height: 8, class: "mid" }));
  return root;
}
