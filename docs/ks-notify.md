# KS notifier candidate

`patches/ks-notifier.patch` is the minimal change for the separately managed
`../notify/notifier.py`; KS does not write that directory or deploy its Worker.
It accepts only the exact structured R1 markers below, so a legacy hard-kill
clear cannot be mistaken for a soft reminder:

| event | accepted `detail` |
|---|---|
| start | `ALERT: pool_drop_soft liquidity_drop; …` or `ALERT: pool_drop_soft tvl_drop_24h; …` |
| clear | `CLEARED: ALERT: pool_drop_soft liquidity_drop` or `CLEARED: ALERT: pool_drop_soft tvl_drop_24h` |

Both are immediate, non-urgent notices: they use their own queue and subject,
so neither changes existing urgent delivery nor the six-hour ordinary digest.
The queue deliberately sends one message per accepted event, so a start and
clear arriving in the same notifier invocation remain two mails. The persisted
opaque episode key emits a start and clear once each; a later start after a
clear opens a new episode. The mail and `events.jsonl` use fixed
Chinese text only; they never include the source `detail`, pool address, URL,
token, or transaction hash (the opaque episode key is derived locally). The real candidate path is tested from `tests/test_ks_notify.py`
using a temporary copy, patched source, fake transport, and temporary state/log
paths.

The wording describes only this individual reminder. A start does not promise
that other risk rules allow reminting; a clear does not promise entry permission.
Other soft reminders, price/calendar exits, no-remint rules, and old cooldowns
can remain active. The notifier does not query live gate state for these mails.

Read-only source tested: `../notify/notifier.py`, SHA-256 `91de947e6127acb1faf91f4a110d12e5d82a6ace2a1c307aa3c1b107993d00be`.
The manager applies this candidate after review; it has not been applied to the live notifier.

The patch has zero context so its blank context markers do not appear as trailing
whitespace inside the tracked artifact. Check the source SHA above, then use
`patch --dry-run -p1 -d <notify-dir> -i <absolute-ks-path>/patches/ks-notifier.patch`
for the read-only applicability check. A `git apply` workflow requires `--unidiff-zero`.
