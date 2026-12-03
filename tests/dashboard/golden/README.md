# UI-T8 golden files

`zh-dom.json` is the Chinese interface as the live dashboard (main @ 506559c, before the bilingual change) rendered
it: the four pages, serialised as tags / attributes / text, for two inputs built from `fixtures/` plus the frozen
`decisions.json` and the Chinese-only text of `tournament.json` (case `holds` also adds a synthetic global halt, a
held slot and a held pool). Clock 2026-10-23T20:00Z, time zone Asia/Shanghai.

`tests/test_ui8.py` renders the same inputs with the current frontend in Chinese (with the bilingual
`tournament.json` here) and requires the identical DOM. The only planned difference is applied to the snapshot: the
waterfall chart's screen-reader label now names the size in words (「标准规模（k1000）本周美元损益拆解」) instead of the
bare code. Do not regenerate this file from the current code: it is the regression floor.

## UI-T9 update (2026-10-24, lpbot risk layers live from 10-24 11:20 UTC)

`zh-dom.json` was updated once, with exactly these planned differences and nothing else (checked by diffing the
UI-T8 snapshot against the UI-T9 rendering, tag by tag):

1. Glossary text that the new rules made wrong or incomplete, shown inside the「i」popovers: `slot` (a 12% portfolio
   drawdown now raises an alert instead of stopping every slot), `main`, `exit_slot`, `cooldown` (the live-slot stop
   adds no cooldown), `halt_all` (no rule fires it since 10-24 11:20 UTC), `slot_line` (`applies`), `release`.
2. The alert pages' 风控名词 popover lists two new terms, `live_drawdown` (真钱跟随槽回撤止损) and `drawdown_alert`
   (组合回撤提醒).
3. Home, real-money card: a new block for the live slot's drawdown against its 12% line. These inputs have no
   `live_slot_risk` (they predate the rule), so it says 还没有数据.

Everything else in the Chinese interface is still the UI-T8 floor. As before, do not regenerate this file wholesale.

UI-T9 R3 (review): one more planned difference, the `live_drawdown` glossary sentence in the same popovers.
「真钱也跟着撤出」 became 「真钱会按这个目标跟着撤出」: a paper exit is only real money's target (the follower polls and can
skip a step), so the dashboard no longer states that real money has already exited.

## UI-T12 update (2026-11-05, lpbot management rules on the Main slot from 11-04 14:00 UTC)

`zh-dom.json` was updated once more, only inside the「i」popovers, by replacing the old glossary text of exactly these
fields with the new text (matched inside each term's own popover block, not as loose substrings): `main` (body: the pool
is no longer named, the Main slot is under the management rules), `primary` (body, applies), `k0.5` / `k2` / `strict`
/ `usd_stop` / `slot_line` (applies; `strict` body too), `oor_wait` / `payback` (short, body, applies), `control` (body).
Nothing else in the Chinese interface changed; the rendering test then matched the patched snapshot.

UI-T12 R2: two `tournament.json` texts changed in both `data/` and the frozen input here — the setup's
note on the 20% slot loss line and the finding on the slot loss line / dollar stop-loss now say Satellite from 10-23,
Main from 11-04 14:00 UTC, not Stock. `zh-dom.json` got only those two Chinese strings replaced on the research page.

UI-T12 R3 (review): in `zh-dom.json` only the `usd_stop` and `slot_line` glossary bodies (inside their own
popover blocks) and the research page's finding on the loss line / stop-loss were replaced; `tournament.json` here got
the same finding text as `data/`. The dollar stop-loss now measures from the value at this entry and only cools the pool
down; the slot loss line measures from the Satellite slot's principal put in at its 10-15 start (R4) or the Main slot's value at
the 11-04 14:00 UTC takeover, and only it needs a release. R4 replaced the `slot_line` body again, the same way.

## UI-T13 R2 (2026-11-08, Q8: candidate pool watch live, Main slot on the new rules)

Only the research page changed, in three places, all because the page would otherwise contradict itself: the Main slot
tournament card now says 已采用 since 11-04 UTC 14:00 and points to the new comparison card (`tournament.json` here got
the same edit as `data/`), and the planned cards「发现 · 候选池」and「刷量池的超窄区间实验」split into 已上线（纸面）with a
link to the candidate pool page and 还在规划 for the rest. The new rendering was diffed against the old snapshot, every
difference fell inside those three blocks (home, positions and inbox were byte-identical), and only then copied in. The
comparison card itself does not appear here: these inputs have no `/api/oos` route.
