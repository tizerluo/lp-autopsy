"""Rotation engine: pure fast-rotation rule, hourly rotation in the paper engine,
dynamic pools (add_pool) and the owner-consent gate. Synthetic pools only (offline)."""
from __future__ import annotations

import dataclasses
import shutil
import time

import pytest
import yaml

from lpbot.paper import BookKey, PaperEngine
from lpbot.paper.engine import ROTATION_DEFAULTS, rotation_decision
from test_wp6_paper import CFG, DAY, T0, USDT, _synth_pool

PA, PB, PD = ("bsc:0x" + c * 40 for c in "a9d")
ROT = {**ROTATION_DEFAULTS, "enabled": True, "cost_scale": "k1000"}


# ----------------------------------------------------------------------------- pure rule
def test_rotation_decision_needs_gain_over_cost_multiple():
    sc = {"A": {"net": 0.2, "fee": 0.5}, "B": {"net": 1.0, "fee": 1.2}, "C": {"net": 0.6, "fee": 0.9}}
    # gain(B) = (1.0-0.2) * 24/12 = 1.6 ; gain(C) = 0.8
    assert rotation_decision("A", sc, {"B": 0.8, "C": 0.1}, ROT, True, False)[0] == "B"      # 1.6 >= 2*0.8
    assert rotation_decision("A", sc, {"B": 0.81, "C": 0.41}, ROT, True, False)[0] is None   # both just short
    assert rotation_decision("A", sc, {"B": 0.9, "C": 0.1}, ROT, True, False)[0] == "C"      # B too costly, C clears
    t, why, d = rotation_decision("A", sc, {"B": 0.1, "C": 0.1}, ROT, False, False)          # dwell not elapsed
    assert t is None and why == "dwell"


def test_rotation_decision_decay_relaxes_cost_and_dwell_and_skips_unscored():
    sc = {"A": {"net": 0.2, "fee": 0.1}, "B": {"net": 0.7, "fee": 0.8}, "N": None, "M": {"net": None}}
    assert rotation_decision("A", sc, {"B": 0.6, "N": 0.0, "M": 0.0}, ROT, True, False)[0] is None   # 1.0 < 1.2
    t, why, _ = rotation_decision("A", sc, {"B": 0.6}, ROT, False, True)                       # 1.0 >= 1x0.6
    assert (t, why) == ("B", "decay")
    assert rotation_decision("A", {"A": None, "B": {"net": 0.3, "fee": 1}}, {"B": 0.2}, ROT, True, False)[0] == "B"
    assert rotation_decision("A", sc, {}, ROT, True, True)[0] is None                           # no cost known -> no move


# ----------------------------------------------------------------------------- engine
class Src:
    def __init__(self, pools):
        self.p = pools

    def pools(self):
        return list(self.p)

    def meta(self, k):
        return self.p[k][0]

    def initial_snapshot(self, k):
        return self.p[k][1]

    def events_until(self, k, ts, after=None):
        return iter([e for e in self.p[k][2] if e.ts <= ts and (after is None or (e.block, e.log_index) > after)])

    def usd(self, chain, token, ts):
        assert token.lower() == USDT
        return 1.0


def _src(pd_start=None):
    p = {PA: _synth_pool(PA, "0x" + "a1" * 20, 1, 10 * 48, None),
         PB: _synth_pool(PB, "0x" + "b2" * 20, 2, 10 * 48, None, pingpong=True)}
    if pd_start is not None:
        p[PD] = _synth_pool(PD, "0x" + "d4" * 20, 4, 10 * 48, None, pingpong=True, t_start=pd_start)
    return Src(p)


def _cfg(tmp_path, backups=(PB,), rot=None, **targets_extra):
    d = tmp_path / "rot_cfg"
    shutil.copytree(CFG, d)
    yaml.safe_dump({"bsc": {"dex": "uni_v3", "wrapped_native": "0x" + "ee" * 20, "stables": [USDT]}},
                   open(d / "chains.yaml", "w"))
    yaml.safe_dump({"slots": {"satellite": {"cap_share": 0.333, "class": "meme", "active": PA, "backups": list(backups)}},
                    "paper_notional_usd": 1000, "dust_allocation_usd": {"satellite": 50}, **targets_extra},
                   open(d / "targets.yaml", "w"))
    st = yaml.safe_load(open(d / "strategy.yaml"))
    st["rotation"] = {"satellite": {**ROT, **(rot or {})}}
    yaml.safe_dump(st, open(d / "strategy.yaml", "w"))
    return d


def _eng(tmp_path, src, **kw):
    cfg = _cfg(tmp_path, **kw)
    return PaperEngine(cfg, src, scales={"k1000": 1000}, arms=["primary"], kill_every=3600,
                       sigma_fallback={PA: 0.007, PB: 0.007, PD: 0.007})


def test_engine_rotates_to_the_higher_net_pool_after_window_and_dwell(tmp_path):
    eng = _eng(tmp_path, _src())
    eng.run_until(T0 + 3 * DAY)
    hist = [(h["pool"], h["reason"]) for h in eng.slot_active_history if h["slot"] == "satellite"]
    assert hist[0] == (PA, "T0") and (PB, "rotate") in hist
    sw = next(h for h in eng.slot_active_history if h["reason"] == "rotate")
    assert sw["ts"] >= T0 + 12 * 3600                       # needs a full 12 h window of marks first
    assert sw["costs"]["k1000"] > 0                         # switching cost booked
    rec = next(r for r in eng.rotation_log if r["target"] == PB)
    assert rec["mult"] == 2.0 and rec["cands"][PB]["gain"] >= rec["cands"][PB]["need"] > 0
    # hysteresis: no flip-flop back to PA in the following 2 days (PB keeps the higher net)
    assert [h for h in eng.slot_active_history if h["reason"] == "rotate"] == [sw]


def test_owner_consent_required_pool_is_never_a_rotation_target(tmp_path):
    eng = _eng(tmp_path, _src(), owner_consent_required=[PB])
    eng.run_until(T0 + 3 * DAY)
    assert eng.active_pool("satellite") == PA and not [h for h in eng.slot_active_history if h["reason"] != "T0"]
    assert eng.ledger.books[BookKey("satellite", PB, "primary", "k1000")].state == "open"   # still shadow-tracked


def test_add_pool_opens_shadow_books_now_and_can_become_the_rotation_target(tmp_path):
    t_add = T0 + DAY
    eng = _eng(tmp_path, _src(pd_start=t_add - 3600), backups=())
    eng.run_until(t_add)
    with pytest.raises(ValueError):
        eng.add_pool(PD, "satellite", t_add + 5)
    assert eng.add_pool(PD, "satellite", t_add, sigma_seed=0.007)
    assert not eng.add_pool(PD, "satellite", t_add)                       # idempotent
    b = eng.ledger.books[BookKey("satellite", PD, "primary", "k1000")]
    assert b.state == "open" and b.position is not None                   # opened at add time, not at the next 00:00
    assert eng.members["satellite"] == [PA, PD]
    eng.run_until(T0 + 3 * DAY)
    sw = [h for h in eng.slot_active_history if h["reason"] == "rotate"]
    assert sw and sw[0]["pool"] == PD and sw[0]["ts"] >= t_add + 12 * 3600
    assert eng.replay_health()[PD]["unmatched"] == 0


def test_add_pool_keeps_an_explicit_zero_sigma_seed(tmp_path):
    """C28 review P3: sigma_seed=0.0 is a supplied seed (truthiness used to drop it and fall back); None keeps the
    configured fallback."""
    t_add = T0 + DAY
    eng = _eng(tmp_path, _src(pd_start=t_add - 3600), backups=())
    eng.run_until(t_add)
    eng.sigma_fallback.pop(PD, None)
    assert eng.add_pool(PD, "satellite", t_add, sigma_seed=0.0)
    assert eng.sigma_fallback[PD] == 0.0
    b = eng.ledger.books[BookKey("satellite", PD, "primary", "k1000")]
    assert b.state == "open" and b.position is not None                   # opened on the seed, no 24-sample wait
    eng2 = _eng(tmp_path / "none", _src(pd_start=t_add - 3600), backups=())
    eng2.run_until(t_add)
    before = eng2.sigma_fallback.get(PD)
    assert eng2.add_pool(PD, "satellite", t_add, sigma_seed=None) and eng2.sigma_fallback.get(PD) == before


def test_add_pool_replay_is_deterministic(tmp_path):
    t_add = T0 + DAY
    fps = []
    for i in range(2):
        eng = _eng(tmp_path / str(i), _src(pd_start=t_add - 3600), backups=())
        eng.run_until(t_add)
        eng.add_pool(PD, "satellite", t_add, sigma_seed=0.007)
        if i == 0:
            eng.run_until(T0 + 2 * DAY)                                   # split run == single run
        eng.run_until(T0 + 3 * DAY)
        fps.append(eng.fingerprint())
    assert fps[0] == fps[1]


def test_rotation_disabled_keeps_weekly_rule_behaviour(tmp_path):
    eng = _eng(tmp_path, _src(), rot={"enabled": False})
    assert eng.rotation == {} and "rotate" not in eng._timers
    eng.run_until(T0 + 3 * DAY)
    assert not [h for h in eng.slot_active_history if h["reason"] != "T0"]   # weekly rule needs 2 full weeks


def test_rotation_never_hops_chains(tmp_path):
    """A better pool on another chain is shadow-tracked but never a target: the slot's money cannot be bridged."""
    src = _src()
    m, snap, evs = src.p[PB]
    src.p[PB] = (dataclasses.replace(m, chain="robinhood"), snap, evs)
    cfg = _cfg(tmp_path)
    ch = yaml.safe_load(open(cfg / "chains.yaml"))
    ch["robinhood"] = dict(ch["bsc"])
    yaml.safe_dump(ch, open(cfg / "chains.yaml", "w"))
    eng = PaperEngine(cfg, src, scales={"k1000": 1000}, arms=["primary"], kill_every=3600,
                      sigma_fallback={PA: 0.007, PB: 0.007})
    eng.run_until(T0 + 3 * DAY)
    assert not [h for h in eng.slot_active_history if h["reason"] != "T0"]
    assert eng.ledger.books[BookKey("satellite", PB, "primary", "k1000")].state == "open"
    assert eng._trailing("satellite", PB, eng.now, 12 * 3600)["net"] > eng._trailing("satellite", PA, eng.now, 12 * 3600)["net"]


def test_convert_cost_exact_on_ref_pool_else_fallback_and_switch_cost_includes_it(tmp_path, monkeypatch):
    from lpbot.paper import engine as E
    eng = _eng(tmp_path, _src())
    eng.run_until(T0 + DAY)
    m = eng.ctx[PA].meta
    # no usd_ref_pool configured -> fallback bps
    assert eng._convert_cost("bsc", m.token1.address, m.token0.address, 1000.0, eng.now) == pytest.approx(
        1000.0 * E.QUOTE_CONVERT_FALLBACK_BPS / 1e4)
    # PA as the chain's reference pool: exact replayer quote of token1 -> token0 (0.05 % fee + the thin synthetic
    # pool's ~0.5 % impact), i.e. the same number the ledger's own quote leg gives
    from lpbot.paper.ledger import _quote_leg
    eng.chains_cfg["bsc"]["usd_ref_pool"] = m.address
    c = eng._convert_cost("bsc", m.token1.address, m.token0.address, 1000.0, eng.now)
    u0, u1 = eng.u_pair(PA, eng.now)
    cin, out = _quote_leg(eng.ctx[PA], False, int(1000.0 / u1))
    assert c == pytest.approx(cin * u1 - out * u0) and 0.5 < c < 10
    # unrelated pair on the chain -> fallback
    assert eng._convert_cost("bsc", "0x" + "77" * 20, m.token0.address, 1000.0, eng.now) == pytest.approx(1.0)
    # _switch_cost charges conversion + gas only when the quote tokens differ
    bo = eng.ledger.books[BookKey("satellite", PA, "primary", "k1000")]
    bn = eng.ledger.books[BookKey("satellite", PB, "primary", "k1000")]
    u = eng.u_pair(PA, eng.now), eng.u_pair(PB, eng.now)
    same = eng._switch_cost(bo, bn, *u, eng.now)
    calls = []
    monkeypatch.setattr(eng, "_convert_cost", lambda *a, **kw: calls.append(a) or 3.0)
    assert eng._switch_cost(bo, bn, *u, eng.now) == same and not calls
    qa = eng.ctx[PB].quote_idx
    tok = (eng.ctx[PB].meta.token0, eng.ctx[PB].meta.token1)[qa]
    other = dataclasses.replace(tok, address="0x" + "77" * 20)
    mb = eng.ctx[PB].meta
    eng.ctx[PB].meta = dataclasses.replace(mb, **({"token0": other} if qa == 0 else {"token1": other}))
    assert eng._switch_cost(bo, bn, *u, eng.now) == pytest.approx(same + 3.0 + eng.ledger.gas_usd)
    assert len(calls) == 1


def test_retire_pool_stops_tracking_exits_shadow_books_and_replays_deterministically(tmp_path):
    t_add, t_ret = T0 + DAY, T0 + DAY + 18 * 3600
    fps = []
    for i in range(2):
        eng = _eng(tmp_path / str(i), _src(pd_start=t_add - 3600), backups=(), rot={"enabled": False})
        eng.run_until(t_add)
        eng.add_pool(PD, "satellite", t_add, sigma_seed=0.007)
        if i == 0:
            eng.run_until(t_ret - 7 * 3600)                                   # split run == single run
        eng.run_until(t_ret)
        with pytest.raises(ValueError):
            eng.retire_pool(PD, t_ret + 1)
        assert not eng.retire_pool(PA, t_ret)                                 # config member, and active
        n_ev = eng.n_events
        cur = eng._cursor[PD]
        assert eng.retire_pool(PD, t_ret)
        assert not eng.retire_pool(PD, t_ret)                                 # idempotent
        b = eng.ledger.books[BookKey("satellite", PD, "primary", "k1000")]
        assert b.state == "idle" and b.marks[-1].ts == t_ret and b.position is None
        assert eng.ledger.entries[-1].kind == "exit" and eng.ledger.entries[-1].data["trigger"] == "retired"
        assert not eng.kill_exits                                             # not a kill
        assert PD not in eng.members["satellite"] and PD not in eng.slot_pools and PD not in eng.tracked
        assert eng.retired == {PD: t_ret} and not eng.add_pool(PD, "satellite", t_ret)   # never re-added
        eng.run_until(T0 + 3 * DAY)
        assert eng._cursor[PD] == cur and eng.n_events > n_ev                 # PD's events no longer replayed
        assert b.marks[-1].ts == t_ret                                        # nor marked
        assert eng.active_pool("satellite") == PA
        fps.append(eng.fingerprint())
    assert fps[0] == fps[1]


def test_retire_refuses_the_active_dynamic_pool(tmp_path):
    t_add = T0 + DAY
    eng = _eng(tmp_path, _src(pd_start=t_add - 3600), backups=())
    eng.run_until(t_add)
    eng.add_pool(PD, "satellite", t_add, sigma_seed=0.007)
    eng.run_until(T0 + 3 * DAY)
    assert eng.active_pool("satellite") == PD                                 # rotated onto the dynamic pool
    assert not eng.retire_pool(PD, eng.now) and PD in eng.members["satellite"]


# ----------------------------------------------------------------------------- C19: score basis
def _mark(ts, equity, hodl, u0, a0, a1, fees=0.0):
    from lpbot.paper.ledger import Mark
    return Mark(ts, equity, hodl, equity - fees, fees, 0.0, 0.0, 0.0, 1.0, u0, 1.0, 1, a0, a1)


def test_window_net_is_against_the_tokens_held_at_the_window_start():
    from lpbot.paper.ledger import window_stats
    # book opened 50/50 (basket 500 tok0 @ $1 + 500 tok1); earlier pump: LP now holds 200 tok0 @ $2 + 900 tok1
    a = _mark(0, 1300.0, 1500.0, 2.0, 200.0, 900.0)
    # tok0 doubles again; LP sold 100 more tok0 on the way: 100 @ $4 + 1200 tok1 (+$10 fees)
    b = _mark(1, 1610.0, 2500.0, 4.0, 100.0, 1200.0, fees=10.0)
    s = window_stats(a, b)
    assert s["net"] == pytest.approx(310.0 - 1000.0)                  # inception basket's exposure: -53% of equity_a
    assert s["net_w"] == pytest.approx(310.0 - 200.0 * 2.0)           # vs holding 200 tok0 + 900 tok1: -$90
    assert s["net_w_pct"] == pytest.approx(-90.0 / 1300.0 * 100.0)
    # a book that sits in loose tokens while prices move earns 0 against itself, whatever its inception basket did
    c = _mark(2, 100.0 * 1.0 + 1200.0 + 10.0, 2000.0, 1.0, 100.0, 1200.0, fees=10.0)
    assert window_stats(b, c)["net_w"] == pytest.approx(0.0) and window_stats(b, c)["net"] != pytest.approx(0.0)


def test_trailing_score_basis_switches_only_from_its_since_time():
    from types import SimpleNamespace
    a = _mark(0, 1300.0, 1500.0, 2.0, 200.0, 900.0)
    b = _mark(43200, 1610.0, 2500.0, 4.0, 100.0, 1200.0, fees=10.0)
    book = SimpleNamespace(marks=[a, b], mark_at=lambda t: a if t < 43200 else b, idle_within=lambda *_: False)
    eng = SimpleNamespace(_book=lambda *a_: book, risk_scale="dust",
                          rotation={"satellite": {**ROTATION_DEFAULTS, "score_basis": "window",
                                                  "score_basis_since": "1970-01-01T12:00:01Z"}})
    old = PaperEngine._trailing(eng, "satellite", "p", 43200, 43200)
    new = PaperEngine._trailing(eng, "satellite", "p", 43201, 43201)
    assert old["net"] == pytest.approx((310.0 - 1000.0) / 13.0) and new["net"] == pytest.approx(-90.0 / 13.0)
    for sc in (old, new):                                     # both bases always reported (status page, C27)
        assert sc["net_incep"] == pytest.approx(old["net"]) and sc["net_w"] == pytest.approx(new["net"])
    eng.rotation["satellite"]["score_basis"] = "inception"
    assert PaperEngine._trailing(eng, "satellite", "p", 43201, 43201)["net"] == pytest.approx(old["net"])


# ----------------------------------------------------------------------------- C62: noback (C50 replay variant)
def test_c62_noback_doubles_the_need_of_a_recently_left_pool_only():
    rot = {**ROT, "noback_h": 48}
    sc = {"A": {"net": 0.2, "fee": 0.5}, "B": {"net": 1.0, "fee": 1.2}, "C": {"net": 0.95, "fee": 1.0}}
    # gain(B) = 1.6, gain(C) = 1.5; need = 2 x 0.7 = 1.4 for both
    assert rotation_decision("A", sc, {"B": 0.7, "C": 0.7}, rot, True, False)[0] == "B"
    t, why, d = rotation_decision("A", sc, {"B": 0.7, "C": 0.7}, rot, True, False, frozenset({"B"}))
    assert (t, why) == ("C", "rotate")                              # B needs 2.8 now; C still clears
    assert d["cands"]["B"]["need"] == pytest.approx(2.8) and d["cands"]["B"]["noback"] is True
    assert "noback" not in d["cands"]["C"]
    assert rotation_decision("A", sc, {"B": 0.7, "C": 0.7}, rot, True, False, frozenset({"B", "C"}))[:2] == (None, "hold")
    t, why, d = rotation_decision("A", sc, {"B": 0.7}, rot, False, True, frozenset({"B"}))   # decay: 1x, then noback 2x
    assert (t, why) == ("B", "decay") and d["cands"]["B"]["need"] == pytest.approx(1.4)
    assert rotation_decision("A", sc, {"B": 0.81}, rot, True, False, frozenset())[0] is None # unchanged rule otherwise


def _captured(tmp_path, monkeypatch, rot):
    import lpbot.paper.engine as E
    seen, orig, orig_rot, now = [], E.rotation_decision, E.PaperEngine._on_rotate, [None]

    def on_rotate(self, t):
        now[0] = t
        return orig_rot(self, t)

    def spy(active, scores, cost_pct, r, dwell_ok, decaying, recently_left=frozenset()):
        seen.append((now[0], active, recently_left))
        return orig(active, scores, cost_pct, r, dwell_ok, decaying, recently_left)
    monkeypatch.setattr(E, "rotation_decision", spy)
    monkeypatch.setattr(E.PaperEngine, "_on_rotate", on_rotate)
    eng = _eng(tmp_path, _src(), rot=rot)
    eng.run_until(T0 + 4 * DAY)
    return eng, seen


def test_c62_engine_passes_the_pools_rotated_out_of_within_noback_h(tmp_path, monkeypatch):
    eng, seen = _captured(tmp_path, monkeypatch, {"noback_h": 48})
    sw = next(h for h in eng.slot_active_history if h["reason"] == "rotate")
    assert sw["prev"] == PA
    after = [(t, left) for t, a, left in seen if t > sw["ts"]]
    assert after and all(left == ({PA} if t - sw["ts"] < 48 * 3600 else set()) for t, left in after)
    assert any(t - sw["ts"] >= 48 * 3600 for t, _ in after)          # the window also closes inside the run
    assert all(not left for t, a, left in seen if t <= sw["ts"])      # a T0 pool was never "left"


def test_c62_noback_off_by_default_leaves_decisions_and_switches_unchanged(tmp_path, monkeypatch):
    eng, seen = _captured(tmp_path / "off", monkeypatch, None)
    assert ROTATION_DEFAULTS["noback_h"] == 0 and all(not left for _, _, left in seen)
    eng_on, _ = _captured(tmp_path / "on", monkeypatch, {"noback_h": 48})
    strip = lambda log: [{k: v for k, v in r.items() if k != "cands"} for r in log]   # noqa: E731
    # this fixture never tempts a switch back to PA, so the doubled need changes no decision
    assert strip(eng.rotation_log) == strip(eng_on.rotation_log)
    assert eng.slot_active_history == eng_on.slot_active_history


def test_c81_noback_since_keeps_earlier_decisions_and_counts_earlier_switches(tmp_path, monkeypatch):
    # the owner's 10-21 deploy: a resume replays the whole history, so noback must not rewrite decisions before it
    eng_on, seen_on = _captured(tmp_path / "on", monkeypatch, {"noback_h": 48})
    sw = next(h for h in eng_on.slot_active_history if h["reason"] == "rotate")
    since = sw["ts"] + 3 * 3600 + 1                       # between two hourly decisions, inside the 48h window
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
    eng, seen = _captured(tmp_path / "since", monkeypatch, {"noback_h": 48, "noback_since": iso})
    assert all(not left for t, a, left in seen if t < since)                # before since: rule off
    after = [(t, left) for t, a, left in seen if t >= since]
    assert after and all(left == ({PA} if t - sw["ts"] < 48 * 3600 else set()) for t, left in after)
    assert ROTATION_DEFAULTS["noback_since"] is None


# ----------------------------------------------------------------------------- C63: fee score (C10 replay `fee`, H1)
def test_c63_fee_score_is_fee_less_the_halved_2x_window_divergence_loss_never_a_gain(tmp_path, monkeypatch):
    import lpbot.paper.engine as E
    eng = _eng(tmp_path, _src(), rot={"score": "fee_minus_div_loss"})
    tr = {(PA, 12): {"net": 0.1, "fee": 0.5}, (PA, 24): {"net": -0.6, "fee": 1.0},     # 24h loss 1.6 -> 0.8 / 12h
          (PB, 12): {"net": 0.9, "fee": 0.4}, (PB, 24): {"net": 1.5, "fee": 0.7},      # a divergence GAIN: not credited
          (PD, 12): {"net": 0.0, "fee": 0.3}}                                          # no 24h window: its own 12h loss
    eng.members["satellite"] = [PA, PB, PD]
    monkeypatch.setattr(E.PaperEngine, "_trailing", lambda self, s, p, t, w: tr.get((p, w // 3600)))
    sc = eng._rotation_scores("satellite", T0)
    assert sc[PA] == pytest.approx({"net": 0.5 - 0.8, "fee": 0.5})
    assert sc[PB] == pytest.approx({"net": 0.4, "fee": 0.4})
    assert sc[PD] == pytest.approx({"net": 0.0, "fee": 0.3})
    tr.pop((PB, 12))
    assert eng._rotation_scores("satellite", T0)[PB] is None                            # no 12h window: unscored


def test_c63_score_defaults_to_net_and_an_unknown_score_fails_at_startup(tmp_path):
    assert ROTATION_DEFAULTS["score"] == "net"
    a, b = _eng(tmp_path / "a", _src()), _eng(tmp_path / "b", _src(), rot={"score": "net"})
    a.run_until(T0 + 3 * DAY)
    b.run_until(T0 + 3 * DAY)
    assert a.slot_active_history == b.slot_active_history and a.rotation_log == b.rotation_log
    with pytest.raises(ValueError, match="unknown rotation score"):
        _eng(tmp_path / "c", _src(), rot={"score": "fees"})


def _scored(tmp_path, monkeypatch, rot):
    import lpbot.paper.engine as E
    seen, orig, orig_rot, now = [], E.rotation_decision, E.PaperEngine._on_rotate, [None]

    def on_rotate(self, t):
        now[0] = t
        return orig_rot(self, t)

    def spy(active, scores, cost_pct, r, dwell_ok, decaying, recently_left=frozenset()):
        seen.append((now[0], {p: dict(v) if v else None for p, v in scores.items()}))
        return orig(active, scores, cost_pct, r, dwell_ok, decaying, recently_left)
    monkeypatch.setattr(E, "rotation_decision", spy)
    monkeypatch.setattr(E.PaperEngine, "_on_rotate", on_rotate)
    eng = _eng(tmp_path, _src(), rot=rot)
    eng.run_until(T0 + 4 * DAY)
    monkeypatch.undo()                                        # the next run wraps the original, not this spy
    return eng, seen


def test_c88_score_since_keeps_earlier_decisions_on_net_and_scores_fee_after(tmp_path, monkeypatch):
    # package A deploy: a resume replays the whole history, so the fee score must not rewrite decisions before it
    since = T0 + 2 * DAY + 1                                  # between two hourly decisions
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
    e_net, s_net = _scored(tmp_path / "net", monkeypatch, {})
    e_fee, s_fee = _scored(tmp_path / "fee", monkeypatch, {"score": "fee_minus_div_loss"})
    e_new, s_new = _scored(tmp_path / "since", monkeypatch, {"score": "fee_minus_div_loss", "score_since": iso})
    assert s_net != s_fee                                     # the two scores differ on this source
    before = [x for x in s_new if x[0] < since]
    assert before and before == [x for x in s_net if x[0] < since]
    assert ([h for h in e_new.slot_active_history if h["ts"] < since]
            == [h for h in e_net.slot_active_history if h["ts"] < since])
    fee_at = dict(s_fee)                                      # per-pool books do not depend on the active pool
    after = [x for x in s_new if x[0] >= since]
    assert after and all(sc == fee_at[t] for t, sc in after if t in fee_at)
    assert all(v is None or v["net"] <= v["fee"] + 1e-12 for _, sc in after for v in sc.values())
    assert ROTATION_DEFAULTS["score_since"] is None


def test_c88_status_scoreboard_carries_the_decision_score_only_when_it_is_not_net(tmp_path):
    from lpbot.ops.runner import PaperRunner
    since = T0 + 2 * DAY + 1
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
    s = {"generated_iso": "x", "engine": {"iso": "x", "start_ts": T0, "week_start": "x", "events_applied": 0,
                                          "halted": False}, "slots": {}, "portfolio": {}, "pa1": {"pass": None,
                                                                                                "gate_scale": "k1000"},
         "feeds": {}, "recent_alerts": []}
    net = _eng(tmp_path / "net", _src())
    net.run_until(T0 + 4 * DAY)
    rv = PaperRunner._rotation_status(net)["satellite"]
    assert rv["score"] == "net" and all("score" not in r for r in rv["pools"].values())
    md = PaperRunner.render_status_md({**s, "rotation": {"satellite": rv}})
    assert "| net % | net_w % | fee % | gates ok |" in md and "score %" not in md     # today's page is unchanged
    fee = _eng(tmp_path / "fee", _src(), rot={"score": "fee_minus_div_loss", "score_since": iso})
    fee.run_until(T0 + 4 * DAY)
    rv = PaperRunner._rotation_status(fee)["satellite"]
    sc = fee._rotation_scores("satellite", fee.now)
    assert rv["score"] == "fee_minus_div_loss" and rv["score_since"] == iso
    assert {p: r["score"] for p, r in rv["pools"].items()} == {p: (v or {}).get("net") for p, v in sc.items()}
    assert any(r["score"] is not None and r["score"] != r["net"] for r in rv["pools"].values())
    md = PaperRunner.render_status_md({**s, "rotation": {"satellite": rv}})
    assert f"decision score: fee_minus_div_loss (since {iso})" in md and "| fee % | score % | gates ok |" in md
    rows = [ln for ln in md.splitlines() if ln.startswith("| ") and "bsc" in ln]
    vals = [float(ln.split("|")[6]) for ln in rows if ln.split("|")[6].strip() != "n/a"]
    assert vals and vals == sorted(vals, reverse=True)                                   # sorted by the decision score


def test_c64_fee_score_and_noback_compose(tmp_path, monkeypatch):
    # the 10-21 package option A+B: scores are fee-based (net <= fee) and the noback set follows this run's own switches
    import lpbot.paper.engine as E
    seen, orig = [], E.rotation_decision

    def spy(active, scores, cost_pct, r, dwell_ok, decaying, recently_left=frozenset()):
        seen.append((dict(scores), recently_left))
        return orig(active, scores, cost_pct, r, dwell_ok, decaying, recently_left)
    monkeypatch.setattr(E, "rotation_decision", spy)
    eng = _eng(tmp_path, _src(), rot={"score": "fee_minus_div_loss", "noback_h": 48})
    eng.run_until(T0 + 4 * DAY)
    assert seen and all(s["net"] <= s["fee"] + 1e-12 for sc, _ in seen for s in sc.values() if s)
    left_ever = {h["prev"] for h in eng.slot_active_history if h.get("reason") in ("rotate", "decay")}
    assert all(left <= left_ever for _, left in seen) and any(left for _, left in seen)   # a switch happened, then was guarded
