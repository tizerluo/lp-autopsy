// Money since inception, shown the same way everywhere: headline profit, four key figures, details in a popover.
// Figures come from model.performance(); a missing input shows「—」with the reason, never an inferred number.
"use strict";

import { MIN_DAYS, PROJECTION_DAYS } from "./model.js";
import { t } from "./i18n.js";
import { dateText, delta, el, detailList, numText, pctText, popover, usdText } from "./ui.js";

const daysText = (days) => t("unit.days", { n: numText(days, 1) });
const muted = (key) => el("span", { class: "num muted", text: t(key) });

function annualCell(perf) {
  if (perf.annual !== null) return [delta(perf.annual, "pct"), t("money.annualBasis", { days: daysText(perf.days) })];
  if (perf.days !== null && !perf.enough) return [muted("money.tooFewDays"), t("money.ranShowAfter", { days: daysText(perf.days), min: MIN_DAYS })];
  return [el("span", { class: "num muted", text: "—" }), t(perf.principal === null ? "money.noPrincipal" : "money.noDays")];
}

function projectionCell(perf) {
  if (perf.projection !== null) {
    const basis = t(perf.basis === "all" ? "money.basisAll" : "money.basisRecent", { days: daysText(perf.basisDays) });
    return [delta(perf.projection, "usd"), t("money.notPromise", { basis })];
  }
  if (perf.stale) return [muted("money.dailyStale"), t("money.dailyStaleNote", { date: dateText(perf.stale) })];
  if (perf.days !== null && !perf.enough) return [muted("money.tooFewDays"), t("money.estimateAfter", { min: MIN_DAYS })];
  return [el("span", { class: "num muted", text: "—" }), t("money.notEnough")];
}

// Headline: how much was made, in dollars, with the profit rate beside it.
export function moneyHeadline(perf, { size = "big", roll = "" } = {}) {
  const pill = el("span", { class: `pill ${perf.pnl === null || Math.abs(perf.pnl) < 0.005 ? "flat" : perf.pnl < 0 ? "down" : "up"}` },
    [delta(perf.pct, "pct", { arrow: true, roll: roll ? `${roll}-pct` : "" })]);
  return el("p", { class: "ov-figure" }, [delta(perf.pnl, "usd", { size, roll: roll ? `${roll}-pnl` : "" }), pill]);
}

// The four figures the owner wants at first glance: principal, current value, annualised, 30-day projection.
export function moneyFacts(perf) {
  const [annual, annualNote] = annualCell(perf);
  const [projection, projectionNote] = projectionCell(perf);
  const cell = (label, value, note) => el("div", { class: "fact" }, [el("span", { class: "fact-label", text: label }),
    value instanceof Node ? value : el("span", { class: "num", text: value }), note ? el("span", { class: "fact-note", text: note }) : null]);
  return el("div", { class: "facts" }, [
    cell(t("money.principal"), usdText(perf.principal, false)),
    cell(t("money.equity"), usdText(perf.equity, false)),
    cell(t("money.annual"), annual, annualNote),
    cell(t("money.projection", { n: PROJECTION_DAYS }), projection, projectionNote),
  ]);
}

// Everything else, on demand. `notes` explains fields this source does not have (e.g. real-money fee income).
export function moneyDetails(perf, { notes = {}, extra = [] } = {}) {
  const [annual, annualNote] = annualCell(perf);
  const [projection, projectionNote] = projectionCell(perf);
  const money = (value, signed = true) => (value === null ? el("span", { class: "num muted", text: "—" }) : delta(value, "usd", { signed }));
  const rows = [
    [t("money.principal"), usdText(perf.principal, false), notes.principal],
    [t("money.equity"), usdText(perf.equity, false)],
    [t("money.made"), money(perf.pnl), t("money.madeFormula")],
    [t("money.pct"), perf.pct === null ? "—" : delta(perf.pct, "pct"), t("money.pctFormula")],
    [t("money.annual"), annual, t("money.annualFormula", { note: annualNote })],
    [t("money.projection", { n: PROJECTION_DAYS }), projection, projectionNote],
    [t("money.feeIncome"), money(perf.fees, false), perf.fees === null ? notes.fees || t("common.noFigure") : null],
    ...extra,
    [t("money.costs"), money(perf.costs === null ? null : -perf.costs), perf.costs === null ? notes.costs || t("common.noFigure") : notes.costs],
    [t("money.net"), money(perf.net), t("money.netNote")],
    [t("money.hodl"), money(perf.hodl), perf.hodl === null ? notes.hodl || t("common.noFigure") : t("money.hodlNote")],
    [t("money.feeApr"), perf.feeApr === null ? "—" : pctText(perf.feeApr, false), t("money.feeAprFormula")],
    [t("money.start"), perf.start ? dateText(perf.start, true) : "—", perf.days !== null ? t("money.ran", { days: daysText(perf.days) }) : null],
  ];
  return detailList(rows);
}

export function moneyPopover(perf, title, options = {}) {
  return popover(t("money.details"), title, [moneyDetails(perf, options)]);
}
