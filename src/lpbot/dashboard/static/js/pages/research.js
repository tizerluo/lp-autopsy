// 研究：主槽新旧规则对比（样本外）→ 参数擂台（每槽一张对照表，名词有「i」解释）→ 怎么看这份结果 → 开源许可。
"use strict";

import { ok } from "../model.js";
import { term, termLabel, termName, termsPopover } from "../glossary.js";
import { numText, t, tm as tmText, tn } from "../i18n.js";
import { card, chip, dateText, delta, el, localText, notices, slotHint, slotName, time, usdText } from "../ui.js";

const VERDICT_TONE = { stable: "good", mixed: "warn", unsupported: "" };
const ADOPTION_TONE = { adopted: "live", observing: "info", unchanged: "" };

// Third-party assets bundled with the dashboard (files under static/vendor/, checked by sha256 in tests).
const LICENSES = [
  { name: "Lucide", version: "1.61.0", license: "ISC", use: "license.lucide", home: "lucide.dev", file: "/static/vendor/lucide-1.61.0/LICENSE" },
  { name: "Inter", version: "5.3.0", license: "SIL OFL 1.1", use: "license.inter", home: "rsms.me/inter", file: "/static/vendor/inter-5.3.0/LICENSE" },
];

// One row of the comparison table: which group, its rule, then dollars / return / drawdown on the right.
function armRow(title, arm, strong = false) {
  const left = el("div", { class: "t-cell" }, [el("b", { text: title }), localText(arm.label, { class: "tiny muted" })]);
  if (arm.note) left.append(localText(arm.note, { class: "tiny muted" }));
  const usd = arm.total_usd === null || arm.total_usd === undefined ? el("span", { class: "num muted", text: "—" }) : delta(arm.total_usd, "usd");
  const right = el("div", { class: "t-cell right" }, [usd, el("span", { class: "tiny" }, [arm.total_pct === null || arm.total_pct === undefined ? "" : delta(arm.total_pct, "pct")])]);
  if (arm.max_drawdown_pct !== null && arm.max_drawdown_pct !== undefined) right.append(el("span", { class: "tiny muted", text: t("research.drawdown", { pct: numText(arm.max_drawdown_pct, 2) }) }));
  return el("div", { class: `t-row arm-row${strong ? " is-pick" : ""}` }, [left, right]);
}

function slotResult(row) {
  const head = el("div", { class: "row" }, [chip(t(`adoption.${row.adoption.status}`), ADOPTION_TONE[row.adoption.status])]);
  if (row.adoption.since) head.append(el("span", { class: "tiny muted" }, tn("research.since", { time: time(row.adoption.since) })));
  const table = el("div", { class: "table arm-table" }, [
    el("div", { class: "t-head" }, [el("span", { class: "row tight" }, [t("research.colGroup"), termsPopover(t("research.threeGroups"), ["control", "recommended", "best"])]),
      el("span", { class: "row tight right" }, [t("research.colFigures"), termLabel("max_drawdown")])]),
    armRow(t("research.control"), row.control), armRow(termName("recommended"), row.recommended, true), armRow(termName("best"), row.best)]);
  const children = [head, localText(row.adoption.text, { tag: "p", class: "small muted" }), table,
    el("div", { class: "decision" }, [el("b", { class: "row tight" }, [termLabel("stability", t("research.stability")), chip(t(`verdict.${row.stability.verdict}`), VERDICT_TONE[row.stability.verdict])]),
      localText(row.stability.text, { class: "muted" })])];
  if (row.notes.length) children.push(el("ul", { class: "bullets" }, row.notes.map((text) => localText(text, { tag: "li" }))));
  const node = card(slotName(row.slot), el("span", { class: "row tight" }, [el("span", { class: "sub", text: slotHint(row.slot) }), term(row.slot)]),
    children, `slot-card tone-${row.slot}`);
  node.dataset.ctx = `slot:${row.slot}`;
  return node;
}

function tournamentV1(response, result) {
  const setup = el("details", { class: "more" }, [el("summary", { text: t("research.setup") }), localText(result.setup, { tag: "p", class: "small muted" })]);
  setup.dataset.key = "setup";
  const intro = card(localText(result.title), term("arena"), [
    el("p", { class: "small muted" }, tn("research.window", { start: time(result.window.start), days: String(result.window.days), capital: usdText(result.capital_usd, false) })),
    localText(result.yardstick, { tag: "p", class: "small" }),
    setup,
    el("p", { class: "row tight small muted" }, [t("research.ruleTerms"), termsPopover(t("research.ruleTerms"), ["k1000", "oor_wait", "payback", "usd_stop", "slot_line"])]),
  ]);
  const nodes = [intro, el("div", { class: "grid grid-3" }, result.slots.map(slotResult))];
  // How to read it: a few fixed plain sentences, then this round's findings and caveats (text from the data file).
  const notes = [
    el("ul", { class: "bullets" }, ["research.read1", "research.read2", "research.read3", "research.read4"].map((key) => el("li", { text: t(key) }))),
    el("p", { class: "row tight small muted" }, [t("research.whyWait"), term("overfit")]),
  ];
  if (result.findings.length) notes.push(el("p", { class: "kpi-label", text: t("research.findings") }), el("ul", { class: "bullets" }, result.findings.map((text) => localText(text, { tag: "li" }))));
  notes.push(el("p", { class: "kpi-label", text: t("research.limitations") }), el("ul", { class: "bullets" }, result.limitations.map((text) => localText(text, { tag: "li" }))));
  notes.push(el("p", { class: "tiny muted", text: t("research.source", { date: dateText(result.as_of) }) }));
  nodes.push(card(t("research.howToRead"), null, notes, "", "file"));
  return nodes;
}

// One group of the Main slot comparison: label | $1000 dollar P&L and return, vs. holding, fees · costs · drawdown, $90.
function oosRow(row) {
  const left = el("div", { class: "t-cell" }, [localText(row.label, { tag: "b" })]);
  const pct = (value) => el("span", { class: "num", text: value === null ? "—" : `${numText(value, 2)}%` });
  const right = el("div", { class: "t-cell right" }, [
    row.usd1000_usd === null ? delta(row.usd1000_pct, "pct") : delta(row.usd1000_usd, "usd"),
    row.usd1000_usd === null ? null : el("span", { class: "tiny" }, [delta(row.usd1000_pct, "pct")]),
    el("span", { class: "tiny muted" }, tn("oos.rowNet", { pct: delta(row.net_pct, "pct") })),
    el("span", { class: "tiny muted" }, tn("oos.rowMore", { fees: pct(row.fees_pct), costs: pct(row.costs_pct), dd: pct(row.max_drawdown_pct) })),
    el("span", { class: "tiny muted" }, row.usd90_usd === null ? tn("oos.row90", { pct: delta(row.usd90_pct, "pct") })
      : tn("oos.row90usd", { pct: delta(row.usd90_pct, "pct"), usd: delta(row.usd90_usd, "usd") })),
  ].filter(Boolean));
  return el("div", { class: `t-row arm-row${row.pick ? " is-pick" : ""}` }, [left, right]);
}

// Main slot, old vs new rules out of sample (data/main_oos.json, copied from the report). Older inputs without the
// /api/oos route (no `oos` key at all) show nothing; a broken or missing file says so.
function oosCard(data) {
  if (!("oos" in data)) return [];
  const response = data.oos;
  if (!ok(response)) return [card(t("oos.title"), null, notices(response), "", "file")];
  const d = response.data;
  const table = el("div", { class: "table arm-table" }, [
    el("div", { class: "t-head" }, [el("span", { text: t("oos.colGroup") }), el("span", { text: t("oos.colFigures") })]), ...d.rows.map(oosRow)]);
  const daily = el("div", { class: "table" }, [
    el("div", { class: "t-head" }, [el("span", { text: t("oos.colDay") }), localText(d.daily.labels.current), localText(d.daily.labels.recommended)]),
    ...d.daily.current.map((value, i) => el("div", { class: "t-row" }, [el("span", { text: t("oos.day", { n: i + 1 }) }),
      el("span", { class: "t-cell right" }, [delta(value, "pct")]), el("span", { class: "t-cell right" }, [delta(d.daily.recommended[i], "pct")])]))]);
  const days = el("details", { class: "more" }, [el("summary", { text: t("oos.daily") }), localText(d.daily.note, { tag: "p", class: "small muted" }), daily]);
  days.dataset.key = "oos-daily";
  const head = el("span", { class: "row tight" }, [chip(t("oos.adopted"), "live"), el("span", { class: "tiny muted" }, tn("oos.adoptedSince", { time: time(d.adopted_since) })), term("main")]);
  const children = [
    localText(d.summary, { tag: "p", class: "small" }),
    localText(d.decision, { tag: "p", class: "small muted" }),
    el("p", { class: "tiny muted" }, tn("oos.window", { start: time(d.window.start), end: time(d.window.end), days: numText(d.window.days, 1) })),
    el("p", { class: "row tight small muted" }, [t("research.ruleTerms"), termsPopover(t("research.ruleTerms"), ["oor_wait", "payback", "net", "max_drawdown", "overfit"])]),
    table, localText(d.hodl_note, { tag: "p", class: "small muted" }), days,
  ];
  if (d.gains.length) children.push(el("p", { class: "kpi-label", text: t("oos.gains") }), el("ul", { class: "bullets" }, d.gains.map((text) => localText(text, { tag: "li" }))));
  children.push(el("p", { class: "kpi-label", text: t("oos.limitations") }), el("ul", { class: "bullets" }, d.limitations.map((text) => localText(text, { tag: "li" }))));
  children.push(el("p", { class: "tiny muted", text: t("oos.source", { date: dateText(d.as_of) }) }));
  const node = card(localText(d.title), head, children, "slot-card tone-main", "trophy");
  node.dataset.ctx = "oos";
  return [node];
}

function tournamentCard(data) {
  const response = data.tournament;
  const title = t("research.arena");
  if (!ok(response)) return [card(title, null, notices(response))];
  const d = response.data;
  if (!d.ready) {
    return [card(title, null, [
      el("p", { class: "empty", text: t("msg.tournament_pending") }),
      el("p", { class: "small muted", text: t("research.pendingNote") }),
    ])];
  }
  if (d.results && d.results.schema === "lpbot-tournament/1") return tournamentV1(response, d.results);
  const details = el("details", { class: "more" }, [el("summary", { text: t("research.raw") }), el("pre", { class: "json well", text: JSON.stringify(d.results, null, 2) })]);
  details.dataset.key = "raw";
  return [card(title, null, [el("p", { class: "small muted", text: d.message_t ? tmText(d.message_t) : d.message }), details])];
}

function licensesCard() {
  const list = el("ul", { class: "licenses" }, LICENSES.map((item) => el("li", {}, [
    el("div", { class: "t-cell" }, [el("b", { text: `${item.name} ${item.version}` }), el("span", { class: "tiny muted", text: `${t(item.use)} · ${item.home}` })]),
    el("div", { class: "t-cell right" }, [chip(item.license, "info"), el("a", { class: "tiny", text: t("license.fullText"), attrs: { href: item.file } })]),
  ])));
  return card(t("license.title"), null, [list,
    el("p", { class: "tiny muted" }, tn("license.note", { link: el("a", { text: t("license.manifest"), attrs: { href: "/static/vendor/README.md" } }) }))], "", "file");
}

export function render(data) {
  return [
    el("div", { class: "page-title" }, [el("h1", { text: t("nav.research") }), el("p", { text: t("research.intro") })]),
    ...oosCard(data),
    ...tournamentCard(data),
    licensesCard(),
  ];
}
