"""M4a C42: a shadow book that sat idle in its proceeds (kill exit -> 72 h cooldown -> re-entry) is not scored for rotation
until a full window of LP time has passed. On the inception basis the idle hours score the ORIGINAL deposit basket's
price move against a flat book: a meme that keeps dumping after the kill reads as a large positive trailing net (AGT/WBNB
showed +13.2 % on +0.04 % fees on 10-19 while idle), so the first re-entry after the cooldown could rotate the slot into it."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from lpbot.paper import BookKey, PaperEngine
from lpbot.paper.engine import ROTATION_DEFAULTS
from lpbot.paper.ledger import Book, window_stats
from test_wp6_paper import PA, PB, _synth_engine

H = 3600
W = 12 * H


def test_idle_within():
    b = Book(BookKey("s", "p", "primary", "k1000"), 1000.0)
    assert not b.idle_within(0, 100)                     # never exited
    b.exit_times, b.reenter_times = [50], []
    assert b.idle_within(0, 100) and b.idle_within(50, 100) and b.idle_within(60, 100) and not b.idle_within(0, 49)
    b.reenter_times = [80]
    assert b.idle_within(60, 100) and b.idle_within(0, 100) and b.idle_within(79, 80)
    assert not b.idle_within(80, 200) and not b.idle_within(81, 200)   # open from the re-entry on
    b.exit_times, b.reenter_times = [50, 300], [80, 400]
    assert b.idle_within(250, 310) and not b.idle_within(81, 299) and not b.idle_within(400, 900)


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    return _synth_engine(tmp_path_factory.mktemp("synth_c42"))


def test_reentered_book_is_unscored_for_one_window_then_scored(synth):
    eng = synth
    bk = eng.ledger.books[BookKey("main", PA, "primary", eng.risk_scale)]
    assert len(bk.exit_times) == 1 and len(bk.reenter_times) == 1
    ex, re = bk.exit_times[0], bk.reenter_times[0]
    assert re + W + 2 * H <= eng.now
    # while idle, and for a full window after the re-entry: no score (the rotation rule skips unscored pools)
    for t in (ex + H, ex + 30 * H, re, re + H, re + 6 * H, re + W - 1):
        assert eng._trailing("main", PA, t, W) is None, t
    # the idle hours are not LP performance: no fees, yet the inception-basis net moves with the deposit basket
    idle = window_stats(bk.mark_at(re - W), bk.mark_at(re))
    assert idle["fees"] == pytest.approx(0.0) and abs(idle["net_pct"]) > 0.05
    # one window after the re-entry the book is scored again, on LP time only
    sc = eng._trailing("main", PA, re + W + H, W)
    assert sc is not None and sc["net"] == pytest.approx(
        window_stats(bk.mark_at(re + H), bk.mark_at(re + W + H))["net_pct"])
    # a book that never left is scored throughout the same span
    assert all(eng._trailing("main", PB, t, W) is not None for t in (ex + 30 * H, re + H))


def test_rotation_scores_drop_the_reentered_pool():
    """_rotation_scores -> None for the re-entered member, so rotation_decision never targets it on idle-hour net."""
    from test_rotation import _mark
    a = _mark(0, 1000.0, 1000.0, 1.0, 500.0, 500.0)
    b = _mark(W, 1000.0, 700.0, 0.4, 0.0, 1000.0)          # flat in quote while the meme fell 60 %: net +30 %
    booked = {"p": SimpleNamespace(marks=[a, b], mark_at=lambda t: a if t < W else b,
                                   idle_within=lambda lo, hi: True),
              "q": SimpleNamespace(marks=[a, b], mark_at=lambda t: a if t < W else b,
                                   idle_within=lambda lo, hi: False)}
    eng = SimpleNamespace(_book=lambda slot, pool, *_: booked[pool], risk_scale="dust",
                          members={"satellite": ["p", "q"]}, rotation={"satellite": dict(ROTATION_DEFAULTS)})
    eng._trailing = lambda *a_: PaperEngine._trailing(eng, *a_)
    sc = PaperEngine._rotation_scores(eng, "satellite", W)
    assert sc["p"] is None and sc["q"]["net"] == pytest.approx(30.0)


def _fee_engine(tmp_path, monkeypatch, fee_at):
    """Engine rotated into PB by T0 + 36 h, then every trailing score reads fee_at(t) (None = not scorable)."""
    from test_rotation import _eng, _src
    from test_wp6_paper import T0
    eng = _eng(tmp_path, _src())
    eng.run_until(T0 + 36 * H)
    real = eng._trailing

    def fake(slot, pool, t, window_s):
        sc = real(slot, pool, t, window_s)
        f = fee_at(t)
        return None if sc is None or f is None else {**sc, "fee": f}
    monkeypatch.setattr(eng, "_trailing", fake)
    return eng


def test_switch_freezes_the_new_pools_fee_at_switch_time_so_a_later_drop_is_a_decay(tmp_path, monkeypatch):
    """C42 review F: entering at a trailing fee of 8 %, then 2 % at the next tick, is a decay (2 < 8 / 3). Sampling the
    baseline at the next tick froze 2 % as the entry baseline and masked it."""
    from test_rotation import PA as RA, PB as RB
    t_sw = []
    eng = _fee_engine(tmp_path, monkeypatch, lambda t: 8.0 if t <= t_sw[0] else 2.0)
    t_sw.append(eng.now)
    assert eng._active["satellite"] == RB
    eng.switch_slot("satellite", RA, eng.now, "kill_exit")
    assert eng._entry_fee["satellite"] == 8.0                          # frozen at the switch
    t = eng._timers["rotate"]
    eng.run_until(t)
    assert eng._entry_fee["satellite"] == 8.0                          # not re-sampled at the next tick
    rec = [r for r in eng.rotation_log if r["ts"] == t and r["slot"] == "satellite"]
    assert rec and rec[0]["decaying"] is True and rec[0]["entry_fee"] == 8.0


def test_unscorable_at_switch_is_an_explicit_none_never_backfilled(tmp_path, monkeypatch):
    from test_rotation import PA as RA
    t_sw = []
    eng = _fee_engine(tmp_path, monkeypatch, lambda t: None if t <= t_sw[0] else 2.0)
    t_sw.append(eng.now)
    eng.switch_slot("satellite", RA, eng.now, "kill_exit")
    assert "satellite" in eng._entry_fee and eng._entry_fee["satellite"] is None
    for _ in range(3):
        eng.run_until(eng._timers["rotate"])
        assert eng._entry_fee["satellite"] is None                     # a later 2 % reading never becomes the baseline
    assert not any(r.get("decaying") for r in eng.rotation_log if r["ts"] > t_sw[0])


def test_rotation_freezes_the_same_fee_the_rotation_scored(tmp_path, monkeypatch):
    """Rotations go through the same switch-time freeze: the baseline is exactly the target's fee the rotation scored at
    that tick (read before switch_slot re-marks the books), as the pre-review code copied it - replay-identical."""
    from test_rotation import _eng, _src
    from test_wp6_paper import T0
    eng = _eng(tmp_path, _src())
    calls = []
    real = eng._trailing

    def spy(slot, pool, t, window_s):
        sc = real(slot, pool, t, window_s)
        calls.append((pool, t, None if sc is None else sc["fee"]))
        return sc
    monkeypatch.setattr(eng, "_trailing", spy)
    eng.run_until(T0 + 36 * H)
    rec = next(r for r in eng.rotation_log if r.get("target"))
    at = [c for c in calls if c[0] == rec["target"] and c[1] == rec["ts"]]
    assert len(at) == 2 and at[0][2] is not None and at[0][2] == at[1][2]      # scored, then frozen: same reading
    assert eng._entry_fee["satellite"] == at[0][2]


def test_a_switch_between_hourly_marks_freezes_a_reading_taken_at_the_switch(tmp_path):
    """C42 review F round 3: a kill / owner switch lands between the hourly marks (kill ticks every 900 s). The baseline
    must come from the new pool's book marked AT the switch, not from its last hourly mark - a stale reading could be
    the higher pre-decay fee (8 % then 2 %), masking the decay for the whole tenure."""
    from test_rotation import PA as RA, PB as RB, _eng, _src
    from test_wp6_paper import T0
    eng = _eng(tmp_path, _src())
    eng.run_until(T0 + 36 * H + 1800)
    t = eng.now
    assert eng._active["satellite"] == RB and t % H != 0
    book = eng._book("satellite", RA, "primary", eng.risk_scale)
    assert book.marks[-1].ts < t                                             # the last mark is the hourly one
    seen = []
    real = eng._trailing

    def spy(slot, pool, ts, window_s):
        if pool == RA:
            seen.append(book.marks[-1].ts)
        return real(slot, pool, ts, window_s)
    eng._trailing = spy
    fresh = window_stats(book.mark_at(t - W), eng.ledger.valuation(book, eng.ctx[RA], t, *eng.u_pair(RA, t)))
    eng.switch_slot("satellite", RA, t, "kill_exit")
    assert seen and seen[0] == t                                             # read from a mark at the switch
    assert eng._entry_fee["satellite"] == pytest.approx(fresh["fee_pct"])
