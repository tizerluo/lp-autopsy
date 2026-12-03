"""C93: an injected exit quote counts only while the book is open (from exit_quote_open_book_since on).

The runner quotes the exit of an OPEN book only; after the book closes the last injected reading used to stand for
ever. E17: CaptainBNB's book closed on the 16:31:58 exit with a 191bp reading, the pool then held EXIT_SLOT with no
fresh reading (past its 72 h cooldown it could never come back)."""
from __future__ import annotations

import time

from lpbot.paper import BookKey
from lpbot.types import KillLevel
from test_rotation import PA, T0, _eng, _src


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _seen(eng, monkeypatch, t):
    seen, orig = [], eng.ks.evaluate

    def spy(now, obs):
        seen.append(obs.slots[PA])
        return orig(now, obs)
    monkeypatch.setattr(eng.ks, "evaluate", spy)
    eng._on_kill(t)
    monkeypatch.undo()
    return seen[0]


def _setup(tmp_path, since):
    eng = _eng(tmp_path, _src())
    eng.risk_cfg["kill"]["exit_quote_open_book_since"] = since
    eng.run_until(T0 + 3600)
    eng.set_external_observations(PA, T0 + 3000, exit_cost_bps=191.0)
    return eng, eng.ledger.books[BookKey("satellite", PA, "primary", "k1000")]


def test_c93_open_book_keeps_the_injected_quote(tmp_path, monkeypatch):
    eng, b = _setup(tmp_path, _iso(T0))
    assert b.state == "open"
    so = _seen(eng, monkeypatch, T0 + 3600)
    assert so.exit_cost_bps == 191.0 and so.exit_cost_ts == T0 + 3000


def test_c93_closed_book_ignores_the_last_reading_after_since_only(tmp_path, monkeypatch):
    for since, kept in ((None, True), (_iso(T0 + 10 * 3600), True), (_iso(T0), False)):
        eng, b = _setup(tmp_path / str(kept) / str(since is None), since)
        b.state = "idle"                                          # book closed (exit / switch away)
        so = _seen(eng, monkeypatch, T0 + 3600)
        if kept:                                                  # legacy (replay before since): reading stands
            assert so.exit_cost_bps == 191.0
        else:
            assert so.exit_cost_bps is None and so.exit_cost_ts is None


def test_c93_closing_the_book_clears_a_stale_exit_quote_kill(tmp_path, monkeypatch):
    eng, b = _setup(tmp_path, _iso(T0))
    eng._on_kill(T0 + 3600)
    assert eng.ks.level(PA) == KillLevel.NO_REMINT
    b.state = "idle"
    eng._on_kill(T0 + 4500)
    assert eng.ks.level(PA) == KillLevel.NONE
