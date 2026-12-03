"""On-chain discovery shadow scanner (M4a C23e): registry, sampled activity, removed-flag audit, measured APR, selection,
comparison. Offline (fake HyperSync transport)."""
from __future__ import annotations

import pytest

from lpbot import config
from lpbot.chain import abi
from lpbot.rotation import onchain_universe as OU

CH = config.load("chains")
WBNB = CH["bsc"]["wrapped_native"].lower()
USDT = CH["bsc"]["stables"][0].lower()
MEME = "0x" + "ab" * 20
POOL = "0x" + "cd" * 20


def _t(a: str) -> str:
    return "0x" + a[2:].rjust(64, "0")


def _created(t0, t1, fee, pool, bn, removed=False):
    data = "0x" + "32".rjust(64, "0") + pool[2:].rjust(64, "0")
    return {"blockNumber": hex(bn), "logIndex": "0x1", "blockHash": "0x" + "11" * 32, "data": data, "removed": removed,
            "topics": [OU.POOL_CREATED, _t(t0), _t(t1), hex(fee)]}


class FakeHS(OU.HyperSync):
    def __init__(self, pages):
        self.pages, self.bodies = list(pages), []
        super().__init__("bsc", post=self._fake)

    def _fake(self, body):
        self.bodies.append(body)
        return self.pages.pop(0)


def test_deployments_use_the_pancake_swap_topic_and_add_uniswap_bsc_as_discovery_only():
    d = OU.deployments(CH)
    assert d["bsc"][0]["swap_topic"] == abi.topic(abi.SIG_SWAP_PCS) != abi.T_SWAP_UNI
    assert d["bsc"][0]["swap_topic"].startswith("0x19b47279")
    assert d["bsc"][1] == {"dex": "uni_v3", "factory": OU.UNI_V3_BSC_FACTORY, "swap_topic": abi.T_SWAP_UNI,
                           "tradable": False}
    assert d["robinhood"][0]["tradable"] and d["robinhood"][0]["swap_topic"] == abi.T_SWAP_UNI


def test_registry_keeps_one_quote_side_pools_incremental_and_keeps_removed_flagged_logs():
    q = OU.quote_set(CH["bsc"])
    calls = []

    def get_logs(frm, to, address, topics, logs=(_created(USDT, MEME, 2500, POOL, 10, removed=True),
                                                  _created(USDT, WBNB, 500, "0x" + "ee" * 20, 11))):
        calls.append((frm, to, address, topics))
        return list(logs) if frm == 0 else []
    dep = OU.deployments(CH)["bsc"][0]
    reg = OU.update_registry(get_logs, dep, None, 100, q)
    assert reg["pools"] == {POOL: [USDT, MEME, 2500, 0, 10]}      # USDT/WBNB (two quote sides) is not a candidate
    assert reg["n_created"] == 2 and reg["next_block"] == 101
    assert [f["kind"] for f in reg["flagged"]] == ["pool_created"]   # flagged log was KEPT (pool registered) + recorded
    assert calls[0] == (0, 100, dep["factory"], [OU.POOL_CREATED])
    reg2 = OU.update_registry(get_logs, dep, reg, 200, q)
    assert calls[1][:2] == (101, 200) and POOL in reg2["pools"] and reg2["flagged"] == []
    assert OU.update_registry(get_logs, dep, reg2, 200, q) and len(calls) == 2      # nothing new -> no call
    anchors = [[0, 1000], [100, 2000], [200, 2200]]
    assert OU.block_time(anchors, 50) == 1500 and OU.block_time(anchors, 150) == 2100 and OU.block_time(anchors, 999) == 2200


def test_hypersync_follows_next_block_and_fails_on_no_progress():
    hs = FakeHS([{"data": [{"logs": [{"address": "0x1"}]}], "next_block": 50},
                 {"data": [{"logs": [{"address": "0x2"}]}], "next_block": 100}])
    logs, _ = hs.logs(0, 100, [{}], ["address"])
    assert [x["address"] for x in logs] == ["0x1", "0x2"] and hs.bodies[1]["from_block"] == 50
    with pytest.raises(RuntimeError, match="no progress"):
        FakeHS([{"data": [], "next_block": 5}]).logs(5, 10, [{}], ["address"])
    with pytest.raises(RuntimeError, match="without next_block"):
        FakeHS([{"data": []}]).logs(5, 10, [{}], ["address"])


def test_activity_counts_flagged_swaps_and_audit_statuses():
    log = lambda a, rm=False, bh="0xaa": {"address": a, "block_number": 7, "log_index": 0, "block_hash": bh, "removed": rm}  # noqa: E731
    hs = FakeHS([{"data": [{"logs": [log(POOL), log(POOL, True), log("0x9")], "transactions": []}], "next_block": 10},
                 {"data": [{"logs": [log(POOL)], "transactions": []}], "next_block": 20}])
    act = OU.sample_activity(hs, OU.deployments(CH)["bsc"], 20, [(0, 10), (10, 20)])
    assert act["counts"][POOL] == 3 and act["n_logs"] == 4 and act["blocks"] == 20 and len(act["flagged"]) == 1
    assert {tuple(s["topics"][0]) for s in hs.bodies[0]["logs"]} == {(abi.T_SWAP_UNI,), (abi.topic(abi.SIG_SWAP_PCS),)}
    recs = [{"block_number": 7, "block_hash": "0xaa"}, {"block_number": 8, "block_hash": "0xaa"},
            {"block_number": 9, "block_hash": "0xaa"}]
    hh = {7: "0xAA", 8: "0xbb"}

    def header(b):
        if b == 9:
            raise OSError("down")
        return hh[b]
    au = OU.audit_flagged(recs, header)
    assert [r["status"] for r in au["records"]] == ["OK_CANONICAL_KEPT", "FAIL_ORPHAN_KEPT", "UNVERIFIABLE"]
    assert au["ok"] == 1 and not au["clean"]
    assert OU.audit_flagged(recs[:1], header)["clean"] and OU.audit_flagged([], header)["clean"]


def test_lp_share_pancake_67_of_100_and_uniswap():
    assert OU.lp_share("pcs_v3", 3300 + (3300 << 16)) == pytest.approx(0.67)
    assert OU.lp_share("uni_v3", 0) == 1.0 and OU.lp_share("uni_v3", 4 + (4 << 4)) == pytest.approx(0.75)


def test_measured_apr_from_fee_growth():
    """Price 1, $1/token (18 dec): fee growth worth $1/day to a $1000 probe -> 36.5 %/yr; dilution by our share."""
    u = 1e-18
    s = 1.0
    per_l = 2 * s - s * 0.95 ** 0.5 - s * s / (s * 1.05 ** 0.5)
    l_probe = 1000 / u / per_l
    d1 = 1 / (l_probe * u)                                   # raw token1 per unit L -> $1 for the probe
    prev = {"ts": 0, "sp": OU.Q96, "liq": 10 ** 40, "fg0": 0, "fg1": 0}
    now = {**prev, "ts": 86400, "fg1": int(d1 * OU.Q128)}
    m = OU.measured_apr(prev, now, u, u, 1000.0, 0.05)
    assert m["eff_apr"] == pytest.approx(0.365, rel=1e-6) and m["dt_h"] == 24
    thin = OU.measured_apr(prev, {**now, "liq": int(l_probe)}, u, u, 1000.0, 0.05)
    assert thin["eff_apr"] == pytest.approx(0.365 / 2, rel=1e-6)          # half the in-range liquidity would be ours
    wrapped = OU.measured_apr({**prev, "fg1": OU.U256 - 5}, {**now, "fg1": int(d1 * OU.Q128) - 5}, u, u, 1000.0, 0.05)
    assert wrapped["eff_apr"] == pytest.approx(0.365, rel=1e-6)            # feeGrowth wraps mod 2^256
    assert OU.pick_prev([{"ts": 0}, {"ts": 40000}, {"ts": 80000}], 86400, 3, 24) == {"ts": 0}
    assert OU.pick_prev([{"ts": 80000}], 86400, 3, 24) is None


def _row(**kw):
    r = {"chain": "bsc", "pool": POOL, "dex": "pcs_v3", "tradable": True, "fee": 0.0025, "tvl": 3e5, "quote_tvl_usd": 1.5e5,
         "vol24": 2e6, "tx24": 5000, "age_d": 30.0, "base": "MEME", "quote": "USDT", "eff_apr": 2.0, "dt_h": 24,
         "base_addr": "0x" + "ee" * 20, "quote_addr": "0x" + "55" * 20, "base_usd": 0.5, "quote_usd": 1.0}
    return {**r, **kw}


def test_select_onchain_floors_measured_apr_and_tradable_only():
    U, E = {"min_tvl_usd": 1e5, "min_vol24_usd": 5e4, "min_tx24": 200, "min_age_d": 1}, {"min_eff_apr": 1.0}
    rows = [_row(), _row(pool="0x1", eff_apr=0.5), _row(pool="0x2", tradable=False), _row(pool="0x3", base="WBNB"),
            _row(pool="0x4", age_d=0.5), _row(pool="0x5", eff_apr=None), _row(pool="0x6", eff_apr=5.0)]
    assert [c["pool"] for c in OU.select_onchain(rows, U, E)] == ["0x6", POOL]


def test_onchain_candidates_carry_the_fields_entry_gate_reads():
    """C26: entry_gate reads cand risky_addr / base_addr / base_usd / quote_usd / vol24 / adv_apr (GT candidate shape);
    on-chain candidates lacked risky_addr, so every one would have KeyError'd at the gate after the switch."""
    import inspect
    import re
    from lpbot.rotation import entry_gate as EG
    U, E = {"min_tvl_usd": 1e5, "min_vol24_usd": 5e4, "min_tx24": 200, "min_age_d": 1}, {"min_eff_apr": 1.0}
    c = OU.select_onchain([_row()], U, E)[0]
    read = set(re.findall(r'cand(?:\[|\.get\()"(\w+)"', inspect.getsource(EG.entry_gate)))
    assert {"risky_addr", "base_addr", "base_usd", "quote_usd"} <= read
    assert read <= set(c) and c["risky_addr"] == c["base_addr"] and c["adv_apr"] == c["eff_apr"]


def test_compare_recall_and_reasons():
    oc = [_row(), _row(pool="0x7", eff_apr=None)]
    gt = [_row(vol24=1e6, tvl=6e5), _row(pool="0x7"), _row(pool="0x8")]
    c = OU.compare(oc, [{**oc[0], "key": f"bsc:{POOL}"}], gt, [{"key": f"bsc:{POOL}"}, {"key": "bsc:0x7"}, {"key": "bsc:0x8"}])
    assert c["both"] == [f"bsc:{POOL}"] and c["only_gt"] == ["bsc:0x7", "bsc:0x8"] and c["only_onchain"] == []
    assert c["only_gt_why"]["bsc:0x7"].startswith("no 24h") and c["only_gt_why"]["bsc:0x8"].startswith("not snapshotted")
    assert c["median_vol24_ratio"] == 1.5 and c["median_tvl_ratio"] == 0.75 and c["gt_rows_seen_onchain"] == 2


def test_daily_summary_unions_recall_and_flags_unclean_audits():
    cmp = lambda oc, gt, v: {"onchain_candidates": oc, "gt_candidates": gt, "only_gt_why": {g: "floors" for g in gt if g not in oc},  # noqa: E731
                             "median_vol24_ratio": v, "median_tvl_ratio": 1.0}
    lines = [{"ts": 10, "chains": {"bsc": {"audit": {"n": 1, "clean": True}, "compare": cmp(["a"], ["a", "b"], 2.0)}}},
             {"ts": 100, "chains": {"bsc": {"audit": {"n": 2, "clean": False}, "compare": cmp(["a", "c"], ["a", "b"], 1.0)},
                                    "robinhood": {"error": "x"}}},
             {"ts": 200, "chains": {"bsc": {"audit": {"n": 0, "clean": True}, "compare": cmp(["b"], ["b"], 3.0)}}}]
    s = OU.daily_summary(lines, 50)
    assert s["bsc"]["scans"] == 2 and s["bsc"]["audit_unclean"] == 1 and s["bsc"]["flagged"] == 2
    assert s["bsc"]["both"] == 2 and s["bsc"]["only_onchain"] == ["c"] and s["bsc"]["only_gt"] == []
    assert s["bsc"]["median_vol24_ratio"] == 2.0 and s["robinhood"]["errors"] == 1


def test_measured_apr_scales_by_in_range_share_of_the_path_and_rounds_to_spacing():
    """C23f: probe at the window-start price; snapshots outside its range cut the credited fee growth."""
    u = 1e-18
    prev = {"ts": 0, "sp": OU.Q96, "liq": 10 ** 40, "fg0": 0, "fg1": 0}
    now = {**prev, "ts": 86400, "fg1": 10 ** 30}
    away = {**now, "sp": int(OU.Q96 * 1.2)}                 # +44 % in price: outside +-5 %
    full = OU.measured_apr(prev, now, u, u, 1000.0, 0.05, [now, now])
    half = OU.measured_apr(prev, now, u, u, 1000.0, 0.05, [away, now])
    assert full["in_range"] == 1.0 and half["in_range"] == 0.5
    assert half["eff_apr"] == pytest.approx(full["eff_apr"] / 2) and half["eff_apr_raw"] == pytest.approx(full["eff_apr"])
    wide = OU.measured_apr(prev, now, u, u, 1000.0, 0.05, [now], spacing=200)    # range rounded outward: more L per $
    assert wide["eff_apr"] < full["eff_apr"]
    assert not hasattr(OU, "SPACING")                  # C28: no fee -> spacing table; the pool's tickSpacing() is used


def test_scanner_snapshot_reads_the_pools_own_tick_spacing_and_rows_use_it(monkeypatch):
    """M4a C28 (owner): fee tiers / spacings are pool-creation parameters. A 5 % pool with spacing 1000 (no 'standard'
    tier) is snapshotted with its own tickSpacing(), and onchain_rows hands that spacing to measured_apr."""
    from lpbot.rotation import onchain_scan as OS
    p, t0, t1 = "0x" + "aa" * 20, "0x" + "ee" * 20, "0x" + "55" * 20
    word = lambda v: "0x" + f"{v:064x}"                                     # noqa: E731
    slot0 = "0x" + f"{OU.Q96:064x}" + "0" * 64 * 6
    seen = {}

    def agg(rpc, calls):
        seen["calls"] = calls
        return 100, 1_792_000_000, [(True, slot0), (True, word(10 ** 20)), (True, word(5)), (True, word(7)),
                                    (True, word(10 ** 24)), (True, word(1000))]
    monkeypatch.setattr(OS.snapshot, "aggregate", agg)
    st = OS._snapshot(None, [p], {p: [t0, t1, 50000, 1, 1]})
    assert st[p]["spacing"] == 1000 and seen["calls"][-1] == (p, True, abi.SEL["tickSpacing"])
    got = {}
    monkeypatch.setattr(OU, "measured_apr", lambda *a, **k: got.setdefault("spacing", a[8]) and None)
    prev = {**st[p], "ts": st[p]["ts"] - 86400}
    OU.onchain_rows("bsc", {p: [t0, t1, 50000, 1, 0, "pcs_v3", True]}, {p: [prev, st[p]]}, {}, {p: 10}, 1.0,
                    {t1: 1e-18}, st[p]["ts"], {**OU.DEFAULTS, "probe_usd": 1000.0})
    assert got["spacing"] == 1000


def test_measured_apr_earns_on_the_liquidity_then_and_shares_against_the_liquidity_now():
    """C23g (Q/USDT 0.01 %: in-range liquidity x8 inside one window): fee growth was earned on the liquidity active then;
    our future share is against the liquidity now. Each segment takes its lower end; a withdrawal is never credited."""
    u = 1e-18
    L = 10 ** 40
    a = {"ts": 0, "sp": OU.Q96, "liq": L, "fg0": 0, "fg1": 0}
    mid, end = {**a, "ts": 43200, "fg1": 10 ** 30}, {**a, "ts": 86400, "fg1": 2 * 10 ** 30}
    flat = OU.measured_apr(a, end, u, u, 1000.0, 0.05, [mid, end])
    jump = OU.measured_apr(a, {**end, "liq": 8 * L}, u, u, 1000.0, 0.05, [mid, {**end, "liq": 8 * L}])
    assert jump["eff_apr"] == pytest.approx(flat["eff_apr"] / 8, rel=1e-6)            # same fees, 8x the competitors
    assert jump["lp_fees_usd_day"] == pytest.approx(flat["lp_fees_usd_day"], rel=1e-6)  # pool fees unchanged
    assert jump["liq_then_over_now"] == pytest.approx(1 / 8)
    half = OU.measured_apr(a, end, u, u, 1000.0, 0.05, [{**mid, "liq": 8 * L}, end])     # added then removed mid-window
    assert half["eff_apr"] == pytest.approx(flat["eff_apr"], rel=1e-6)                 # lower end of each segment: L
    pulled = OU.measured_apr(a, {**end, "liq": L // 4}, u, u, 1000.0, 0.05, [mid, {**end, "liq": L // 4}])
    assert pulled["eff_apr"] <= flat["eff_apr"] * (1 + 1e-9)                          # a pull is never credited


def test_measured_apr_credits_each_segments_fee_growth_on_that_segments_liquidity():
    """C35 review (adversarial): liquidity [1, 1, 100, 100] x L at 2 h snapshots, ALL fee growth in the first (1 L)
    segment, then a high-liquidity zero-fee period. The fees were earned on 1 L, not on the time-averaged 34 L: the old
    estimate overstated our APR 34x. Mirror: the same fee growth earned in the 100 L period is credited on 100 L."""
    u, L, G, H = 1e-18, 10 ** 40, 10 ** 30, 7200
    q = lambda t, liq, fg: {"ts": t * H, "sp": OU.Q96, "liq": liq * L, "fg0": 0, "fg1": fg}   # noqa: E731
    s_ = 1.0
    l_probe = 1000.0 / u / (2 * s_ - 0.95 ** 0.5 - 1 / 1.05 ** 0.5)
    ann = OU.YEAR_S / (3 * H) / 1000.0
    g_usd = G / OU.Q128 * u                                       # USD per unit L of the window's fee growth
    early = [q(1, 1, G), q(2, 100, G), q(3, 100, G)]              # all fees while only 1 L was in range
    m = OU.measured_apr(q(0, 1, 0), early[-1], u, u, 1000.0, 0.05, early)
    assert m["liq_then_over_now"] == pytest.approx(1 / 100)
    assert m["eff_apr"] == pytest.approx(l_probe * g_usd * L / (100 * L + l_probe) * ann, rel=1e-9)
    old = l_probe * g_usd * (34 * L) / (100 * L + l_probe) * ann   # the time-averaged l_then the review rejected
    assert old / m["eff_apr"] == pytest.approx(34.0, rel=1e-9)
    assert m["lp_fees_usd_day"] == pytest.approx(L * g_usd * 86400 / (3 * H), rel=1e-9)
    late = [q(1, 1, 0), q(2, 100, 0), q(3, 100, G)]               # the same fees, earned on 100 L
    m2 = OU.measured_apr(q(0, 1, 0), late[-1], u, u, 1000.0, 0.05, late)
    assert m2["liq_then_over_now"] == pytest.approx(1.0)
    assert m2["eff_apr"] == pytest.approx(100 * m["eff_apr"], rel=1e-9)
    bare = [{k: v for k, v in x.items() if k not in ("fg0", "fg1")} for x in early[:-1]] + [early[-1]]
    m3 = OU.measured_apr(q(0, 1, 0), early[-1], u, u, 1000.0, 0.05, bare)   # no per-snapshot fee growth: one segment,
    assert m3["liq_then_over_now"] == pytest.approx(1 / 100)                 # credited on its lower end (1 L)


def test_runner_onchain_source_reads_the_shadow_candidates_and_falls_back_when_unusable(tmp_path):
    """C29: universe.source "onchain" gates the shadow scanner's measured candidates (ranked by eff_apr across chains,
    tracked / recently rejected keys excluded, top_n); a missing, stale (> 3 h) or errored output means GT fallback."""
    import inspect
    import json
    import re
    from types import SimpleNamespace
    from lpbot.ops.runner import PaperRunner
    from lpbot.rotation import entry_gate as EG
    U, E = {"min_tvl_usd": 1e5, "min_vol24_usd": 5e4, "min_tx24": 200, "min_age_d": 1}, {"min_eff_apr": 1.0}
    bsc = OU.select_onchain([_row(pool="0xb1", eff_apr=3.0), _row(pool="0xb2", eff_apr=9.0)], U, E)
    rh = OU.select_onchain([_row(chain="robinhood", pool="0xr1", eff_apr=5.0, dex="uni_v3")], U, E)
    state = tmp_path / "paper_state"
    state.mkdir()
    f = tmp_path / "onchain_universe" / "universe_onchain.json"
    f.parent.mkdir()
    now = 1_792_000_000

    def write(ts, chains):
        f.write_text(json.dumps({"ts": ts, "chains": chains}))
    me = SimpleNamespace(ucfg={"top_n": 2}, dir=state, ONCHAIN_MAX_AGE_S=PaperRunner.ONCHAIN_MAX_AGE_S)
    get = lambda excl=frozenset(): PaperRunner._onchain_candidates(me, ["bsc", "robinhood"], set(excl), now)  # noqa: E731
    assert get() == (None, "unreadable: FileNotFoundError")
    write(now - 600, {"bsc": {"cands": bsc, "measured": 40}, "robinhood": {"cands": rh, "measured": 20}})
    c, why = get()
    assert why == "ok" and [x["pool"] for x in c] == ["0xb2", "0xr1"] and me._uni_rows == 60
    keys = set(re.findall(r'cand(?:\.get\(|\[)"(\w+)"', inspect.getsource(EG)))
    assert keys <= set(c[0])                                       # every field the gate reads survives the JSON trip
    # a REAL on-chain row (onchain_rows -> select_onchain) carries what the gate and the runner's job both read
    p, t0, t1 = "0x" + "aa" * 20, "0x" + "ee" * 20, "0x" + "55" * 20
    h1 = {"ts": now, "sp": OU.Q96, "tick": 0, "liq": 10 ** 20, "fg0": 0, "fg1": 0, "qbal": 10 ** 24, "spacing": 50}
    m = {"lp_fees_usd_day": 5e4, "eff_apr": 4.0, "eff_apr_raw": 4.0, "in_range": 1.0, "dt_h": 24.0}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(OU, "measured_apr", lambda *a, **k: m)
        rows = OU.onchain_rows("bsc", {p: [t0, t1, 2500, 1, now - 30 * 86400, "pcs_v3", True]}, {p: [{**h1, "ts": now - 86400}, h1]},
                               {t0: {"symbol": "MEME", "decimals": 18}, t1: {"symbol": "USDT", "decimals": 18}},
                               {p: 10 ** 6}, 1.0, {t1: 1e-18}, now, {**OU.DEFAULTS, "probe_usd": 1000.0})
    real = OU.select_onchain(rows, U, E)
    assert real and (keys | {"key", "name", "adv_apr", "estimated", "chain", "pool", "eff_apr"}) <= set(real[0])
    assert [x["pool"] for x in get({"bsc:0xb2"})[0]] == ["0xr1", "0xb1"]
    write(now - 4 * 3600, {"bsc": {"cands": bsc}, "robinhood": {"cands": rh}})
    assert get()[0] is None and get()[1].startswith("stale")
    write(now, {"bsc": {"cands": bsc}, "robinhood": {"chain": "robinhood", "error": "HyperSync 503"}})
    assert get() == (None, "robinhood: HyperSync 503")
    write(now, {"bsc": {"cands": bsc}, "robinhood": {"measured": 3}})                 # pre-C29 output: no cands field
    assert get() == (None, "robinhood: no candidates field")


def test_universe_job_gates_onchain_candidates_and_notes_the_gt_fallback(tmp_path, monkeypatch):
    """C29: the job itself - source "onchain" gates the shadow candidates (summary source onchain); unusable output
    falls back to the GT path with the reason in gt_error; the default source never reads the shadow file."""
    import json
    from types import SimpleNamespace
    from lpbot.ops.runner import PaperRunner
    from lpbot.rotation import entry_gate as EG
    U, E = {"min_tvl_usd": 1e5, "min_vol24_usd": 5e4, "min_tx24": 200, "min_age_d": 1}, {"min_eff_apr": 1.0}
    cands = OU.select_onchain([_row(pool="0xb1", eff_apr=3.0, name="MEME / USDT 0.25%", estimated=True)], U, E)
    state = tmp_path / "paper_state"
    state.mkdir()
    (tmp_path / "onchain_universe").mkdir()
    now = 1_792_000_000
    (tmp_path / "onchain_universe" / "universe_onchain.json").write_text(
        json.dumps({"ts": now - 60, "chains": {"bsc": {"cands": cands, "measured": 7}}}))
    gated = []
    probes = []
    monkeypatch.setattr(EG, "entry_gate", lambda rpc, h, cc, tc, c, meta, e, cache: gated.append(c["key"]) or
                        probes.append((e["exit_probe_usd"], e["eff_probe_usd"])) or
                        {"ok": False, "checks": {"exit": ["FAIL", "x"]}})
    gt_calls = []

    def gt(chains, exclude, now_, note):
        gt_calls.append(note)
        me._uni_rows = 80
        return [], "geckoterminal", note
    me = SimpleNamespace(ucfg={"source": "onchain", "chains": ["bsc"], "top_n": 6, "entry": {}, "slot": "satellite"},
                         dir=state, ONCHAIN_MAX_AGE_S=PaperRunner.ONCHAIN_MAX_AGE_S, chains_cfg={"bsc": {"dex": "pcs_v3"}},
                         targets_cfg={"live_satellite_max_usd": 44.9, "universe": {"entry": {      # C35: sized
                             "exit_probe_multiple": 4.0, "eff_probe_multiple": 1.0}}}, rpc_factory=lambda ch, use_hyperrpc=False: None,
                         hyper_rpc_factory=lambda ch: None, _gt_candidates=gt,
                         snapshotter=SimpleNamespace(pool_meta=lambda rpc, dex, pool: None))
    me._onchain_candidates = lambda *a: PaperRunner._onchain_candidates(me, *a)
    out = list(PaperRunner._universe_job(me, set(), 2, now))
    assert gated == ["bsc:0xb1"] and not gt_calls
    assert probes == [(pytest.approx(179.6), pytest.approx(44.9))]          # the runner gates with capital-derived probes
    assert out[-1]["summary"]["source"] == "onchain" and out[-1]["summary"]["rows"] == 7 and out[0] == {"rejects": {"bsc:0xb1": now}}
    assert json.loads((state / "universe.json").read_text())["source"] == "onchain"
    out = list(PaperRunner._universe_job(me, set(), 2, now + 4 * 3600))           # stale -> GT, reason kept
    assert out[-1]["summary"]["source"] == "geckoterminal" and "stale" in out[-1]["summary"]["gt_error"]
    me.ucfg["source"] = "geckoterminal"
    gt_calls.clear()
    list(PaperRunner._universe_job(me, set(), 2, now))
    assert gt_calls == [None]
