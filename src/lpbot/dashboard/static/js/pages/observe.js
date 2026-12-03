// 候选池观察：概况条 → 超窄区间有没有用（按池类 / 按链的平均）→ 怎么入池、怎么退榜 → 每个池的账。
// 一个池同时跑三组区间（常规 / ±0.05% / ±0.01%）、两档本金（$1000 / $90），每份账单独记；美元损益在前，相对一直拿着
// 计价币在后（观察进程把本金全部按计价币存入，lpbot ledger.py:409-415；和主引擎的「相对拿着不动」口径不同，不用那个词条）。
"use strict";

import { chainName, ok } from "../model.js";
import { term, termLabel, termsPopover } from "../glossary.js";
import { numText, t, tn } from "../i18n.js";
import { ago, card, chip, delta, el, notices, stats, tabs, time, usdText } from "../ui.js";

const ARMS = ["primary", "ultra", "ultra01"];
const SCALES = ["usd1000", "usd90"];
const GROUPS = ["category", "chain"];
// Below this many days of running, the averages only hint at a direction (the owner reads trends, not verdicts).
const FEW_DAYS = 7;
const local = { scale: "usd1000", by: "category" };

const armName = (arm) => t(`obs.arm.${arm}`);
const groupName = (by, key) => (by === "chain" ? (key === "unknown" ? t("obs.cat.unknown") : chainName(key)) : t(`obs.cat.${key}`));
const days = (n) => t("unit.days", { n: numText(n, 1) });

function summaryStrip(d) {
  return stats([
    [t("obs.running"), String(d.active), t("obs.runningNote")],
    [t("obs.retired"), String(d.retired), t("obs.retiredNote")],
    [t("obs.stopped"), el("span", { class: `num${d.stopped ? " down" : ""}`, text: String(d.stopped) }), d.stopped ? t("obs.stoppedNote") : t("obs.noneStopped")],
    [t("obs.dataTime"), d.freshness ? time(d.freshness.data_iso) : "—", d.freshness ? ago(d.freshness.age_seconds) : null],
  ]);
}

function controls(ctx, withGroups) {
  const field = (label, control) => el("div", { class: "field tab-field" }, [el("span", { text: label }), control]);
  const nodes = [field(t("obs.scale"), tabs(t("obs.scale"), SCALES.map((s) => [s, t(`obs.${s}`)]), local.scale, (v) => { local.scale = v; ctx.rerender(); }))];
  if (withGroups) nodes.push(field(t("obs.by"), tabs(t("obs.by"), GROUPS.map((g) => [g, t(g === "chain" ? "obs.byChain" : "obs.byCategory")]), local.by, (v) => { local.by = v; ctx.rerender(); })));
  return el("div", { class: "filters" }, nodes);
}

// One group (a pool type or a chain): the three range groups' average dollar P&L, return and vs. just holding.
function groupBlock(row) {
  const cells = row.cells[local.scale] || {};
  const table = el("div", { class: "table arm-table" }, [el("div", { class: "t-head" }, [
    el("span", { text: `${groupName(local.by, row.key)} · ${t("obs.pools", { n: row.pools })}` }), el("span", { text: t("obs.colFigures") })])]);
  for (const arm of ARMS) {
    const cell = cells[arm];
    const left = el("div", { class: "t-cell" }, [el("b", { text: armName(arm) }), el("span", { class: "tiny muted", text: t("obs.cellBooks", { n: cell ? cell.n : 0 }) })]);
    const right = el("div", { class: "t-cell right" });
    if (!cell || !cell.n) right.append(el("span", { class: "num muted", text: "—" }));
    else right.append(delta(cell.total, "usd"), el("span", { class: "tiny" }, [delta(cell.total_pct, "pct")]),
      el("span", { class: "tiny muted" }, tn("obs.cellNet", { pct: delta(cell.net_pct, "pct") })));
    table.append(el("div", { class: "t-row arm-row" }, [left, right]));
  }
  return table;
}

function summaryCard(d, ctx) {
  const rows = (d.summary && d.summary[local.by]) || [];
  const head = el("span", { class: "row tight" }, [term("ultra")]);
  const children = [controls(ctx, true)];
  if (d.max_days === null || d.max_days < FEW_DAYS) {
    children.push(el("p", { class: "row tight" }, [chip(t("obs.fewData"), "warn"),
      d.max_days !== null ? el("span", { class: "tiny muted", text: t("obs.fewDataNote", { days: days(d.max_days) }) }) : null]));
  }
  children.push(el("p", { class: "small muted", text: t("obs.summaryIntro", { scale: t(`obs.${local.scale}`) }) }));
  children.push(rows.length ? el("div", { class: "grid grid-2" }, rows.map(groupBlock)) : el("p", { class: "empty", text: t("obs.empty") }));
  children.push(el("p", { class: "tiny muted", text: t("obs.netMixed") }));
  if (local.by === "category") children.push(el("p", { class: "tiny muted", text: t("obs.catNote") }));
  return card(t("obs.summaryTitle"), head, children, "", "trophy");
}

function rulesCard() {
  const how = el("details", { class: "more" }, [el("summary", { text: t("obs.howTitle") }),
    el("ul", { class: "bullets" }, ["obs.how1", "obs.how2", "obs.how3", "obs.how4", "obs.how5"].map((key) => el("li", { text: t(key) })))]);
  how.dataset.key = "observe-how";
  return how;
}

function statusChip(episode) {
  if (episode.status === "active") return chip(t("obs.active"), "good");
  return chip(t(episode.retire_reason ? `obs.${episode.retire_reason}` : "obs.retiredPlain"));
}

// One range group inside a pool card. Top line: its name and the dollar P&L with the return (money first); then, full
// width, vs. just holding · fees · costs, and the position state with the counts. Each "label value" stays unbroken.
const keep = (children) => el("span", { class: "nw" }, children);

function bookRow(book, quote) {
  const figures = el("span", { class: "obs-figs" });
  if (book.total === null) figures.append(el("span", { class: "num muted", text: t("obs.noFigures") }));
  else figures.append(delta(book.total, "usd"), delta(book.total_pct, "pct", { size: "tiny" }));
  const rows = [el("div", { class: "obs-book-head" }, [el("b", { text: armName(book.arm) }), figures])];
  if (book.total !== null) {
    // Every book of this pool has net = total (checked server-side, all books present): said once on the card.
    const net = quote.same ? [] : [keep(tn("obs.rowNet", { usd: delta(book.net, "usd"), pct: delta(book.net_pct, "pct") })), " · "];
    rows.push(el("p", { class: "tiny muted" }, [...net,
      keep(tn("obs.fees", { usd: el("span", { class: "num", text: usdText(book.fees, false) }) })), " · ",
      keep(tn("obs.costs", { usd: el("span", { class: "num", text: usdText(book.costs, false) }) }))]));
  }
  const meta = [book.state ? t(`obs.state.${book.state}`) : null,
    book.n_open !== null ? t("obs.counts", { open: book.n_open, remint: book.n_remint ?? "—", exit: book.n_exit ?? "—" }) : null].filter(Boolean);
  if (meta.length) rows.push(el("p", { class: "tiny muted" }, meta.flatMap((text, i) => (i ? [" · ", keep([text])] : [keep([text])]))));
  // The flag compares only the CURRENT range (lpbot process.py `_annotate_same_ranges`); earlier resets may differ, so
  // the two books' figures are shown as they are, never merged.
  if (book.same_range_as) rows.push(el("p", { class: "tiny muted", text: t("obs.sameRange") }));
  return el("div", { class: "obs-book" }, rows);
}

// What "vs. holding" compares with on this card: all the capital kept in the pool's quote coin. status.json has no
// token metadata, so the coin is never named or classified (UI-T13 R3); only figures that agree across books are shown.
function quoteLine(quote) {
  const line = el("p", { class: "tiny muted" }, [t("obs.quoteBasis")]);
  if (quote.change_pct !== null) line.append(el("span", {}, tn("obs.quoteChange", { pct: delta(quote.change_pct, "pct") })));
  if (quote.same) line.append(t("obs.quoteSame"));
  return line;
}

function poolCard(episode) {
  const chips = el("div", { class: "row" }, [statusChip(episode), episode.category ? chip(t(`obs.cat.${episode.category}`), "info") : null, chip(chainName(episode.chain))]);
  if (episode.stopped) chips.prepend(chip(t("obs.stoppedChip"), "bad", "alert"));
  const children = [el("p", { class: "key", text: episode.pool }), chips];
  // Accounts that stopped must be impossible to miss: a red notice at the top of the card.
  if (episode.stopped) {
    children.push(el("p", { class: "notice error" }, tn("obs.stoppedBody", { n: String(episode.gaps), time: episode.data_cutoff_iso ? time(episode.data_cutoff_iso) : "—" })));
  }
  if (episode.unmatched > 0) children.push(el("p", { class: "notice", text: t("obs.unmatched", { n: episode.unmatched }) }));
  if (episode.fee_mismatches > 0) children.push(el("p", { class: "notice", text: t("obs.feeMismatch", { n: episode.fee_mismatches }) }));
  const when = [];
  if (episode.entered_iso) when.push(el("span", {}, tn("obs.entered", { time: time(episode.entered_iso), days: episode.days !== null ? days(episode.days) : "—" })));
  if (episode.retired_iso) when.push(" · ", el("span", {}, tn("obs.retiredAt", { time: time(episode.retired_iso) })));
  if (when.length) children.push(el("p", { class: "tiny muted" }, when));
  children.push(quoteLine(episode.quote));
  const books = episode.books.filter((book) => book.scale === local.scale).sort((a, b) => ARMS.indexOf(a.arm) - ARMS.indexOf(b.arm));
  // The deposit can be smaller than the capital (FIL/WBNB put in $902); only the amount actually deposited is shown.
  const deposits = [...new Set(books.map((book) => book.deposited_usd).filter((v) => v !== null && books[0].allocation_usd !== null && Math.abs(v - books[0].allocation_usd) > 0.005))];
  if (deposits.length) children.push(el("p", { class: "tiny" }, [el("span", { class: "chip warn", text: t("obs.deposited", { usd: deposits.map((v) => usdText(v, false)).join(" / ") }) })]));
  children.push(el("div", { class: "obs-books" }, books.map((book) => bookRow(book, episode.quote))));
  const node = card(episode.name, null, children, `slot-card${episode.stopped ? " is-stopped" : ""}`);
  node.dataset.ctx = `observe:${episode.id}`;
  return node;
}

export function render(data, ctx) {
  const response = data.observe;
  const intro = el("p", { text: t("obs.intro") });
  const title = el("div", { class: "page-title" }, [el("h1", { class: "row tight" }, [t("nav.observe"), termsPopover(t("label.observe"), ["observe", "ultra"])]), intro]);
  if (!ok(response)) return [title, card(t("label.observe"), null, notices(response), "", "file")];
  const d = response.data;
  if (d.since) intro.append(" · ", el("span", {}, tn("obs.since", { time: time(d.since) })));
  const nodes = [title, summaryStrip(d)];
  if (response.warnings.length) nodes.push(el("div", {}, notices(response)));
  nodes.push(summaryCard(d, ctx));
  // Retired pools (final books) fold away so the phone page stays short; a pool whose books stopped is never folded.
  const shown = d.episodes.filter((e) => e.status === "active" || e.stopped);
  const folded = d.episodes.filter((e) => !(e.status === "active" || e.stopped));
  const pools = [shown.length ? el("div", { class: "grid grid-3" }, shown.map(poolCard)) : el("p", { class: "empty", text: t("obs.empty") })];
  if (folded.length) {
    const more = el("details", { class: "more" }, [el("summary", { text: t("obs.retiredFold", { n: folded.length }) }), el("div", { class: "grid grid-3" }, folded.map(poolCard))]);
    more.dataset.key = "observe-retired";
    pools.push(more);
  }
  nodes.push(el("div", { class: "page-title" }, [el("h2", { class: "row tight" }, [termLabel("observe", t("obs.poolsTitle"))]), rulesCard()]),
    controls(ctx, false), ...pools,
    el("p", { class: "tiny muted", text: t("obs.readErrors", { n: d.read_errors, m: d.failed_scans }) }));
  return nodes;
}
