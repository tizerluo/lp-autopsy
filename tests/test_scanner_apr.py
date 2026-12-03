"""APR regression: measured candidates, strict sampled arithmetic, and discovery boundaries."""
from copy import deepcopy
from datetime import datetime, timezone
import math
import json
from types import SimpleNamespace

from eth_abi import encode
import pytest

from lpbot.chain import abi
from lpbot.rotation import discovery as D, onchain_universe as OU
from test_discovery_features import NOW, POOL, build, history, row, samples

Q96 = 1 << 96
PREV = {"ts": NOW - 86400, "block": 1000, "sp": Q96, "liq": 10**24, "fg0": 0, "fg1": 0, "fp": 0}
END = {**PREV, "ts": NOW, "block": 11000, "spacing": 10}


def swap(*, block=1001, index=0, amount=10**21, liquidity=10**24, tick=0, pcs=False):
    from lpbot.v3math import get_sqrt_ratio_at_tick
    values = [amount, -amount, get_sqrt_ratio_at_tick(tick), liquidity, tick] + ([999999, 999999] if pcs else [])
    types = ["int256", "int256", "uint160", "uint128", "int24"] + (["uint128", "uint128"] if pcs else [])
    return {"address": POOL, "block_number": block, "log_index": index, "removed": False,
            "topic0": abi.T_SWAP_PCS if pcs else abi.T_SWAP_UNI, "data": "0x" + encode(types, values).hex()}


def measure(logs=None, *, prev=None, now=None, windows=None, **kw):
    return OU.sampled_apr(prev or PREV, now or END, 1e-18, 1e-18, 90., .05,
                          logs if logs is not None else [swap()], windows or [(1001, 11001)],
                          kw.pop("fee", 3000), kw.pop("dex", "uni_v3"), spacing=10, **kw)


def test_thin_interval_large_trade_no_longer_multiplies_fees_by_endpoint_liquidity():
    # Same-price Swap in a thin interval, followed by a liquidity add before the next scanner snapshot.
    thin = 10**18
    net_fee = 10**21 * 3000 // 1_000_000
    end = {**END, "fg0": net_fee * OU.Q128 // thin}
    old = OU.measured_apr(PREV, end, 1e-18, 1e-18, 90., .05, spacing=10)
    actual = measure([swap(liquidity=thin)], now=end)
    assert old["lp_fees_usd_day"] > 1_000_000 * 0.99
    assert actual["lp_fees_usd_day"] == 3.0
    # The probe's liquidity is much larger than the thin interval: it earns almost the actual $3 fee.
    assert 2.99 < actual["eff_apr"] * 90 / 365 < 3.0
    assert old["eff_apr"] > actual["eff_apr"] * 1000


@pytest.mark.parametrize("dex,fp,share", [("uni_v3", 4, .75), ("pcs_v3", 3300 | (3300 << 16), .67)])
def test_protocol_configuration_not_cumulative_event_fields_determines_net_pool_fee(dex, fp, share):
    result = measure([swap(pcs=dex == "pcs_v3")], prev={**PREV, "fp": fp}, now={**END, "fp": fp}, dex=dex)
    assert result["lp_fees_usd_day"] == pytest.approx(3 * share)
    assert result["volume_usd_day"] == pytest.approx(1000.)


def test_window_union_clipping_and_sample_share_have_no_double_credit():
    full = measure()
    partial = measure(windows=[(900, 1050), (1000, 1101), (1050, 1101)])
    assert partial["sample_share"] == .01
    assert partial["eff_apr"] == pytest.approx(full["eff_apr"] * 100)
    assert measure([swap(block=1000)]) is None  # start block belongs to the previous interval
    assert measure([swap(block=11001)]) is None


@pytest.mark.parametrize("change", [
    {"data": "0x12"}, {"removed": True}, {"removed": None}, {"block_number": None},
    {"log_index": -1}, {"topic0": abi.T_MINT}, {"data": None},
])
def test_bad_sample_cannot_leave_a_high_partial_score(change):
    assert measure([swap(), {**swap(index=1), **change}]) is None


@pytest.mark.parametrize("change", [{"ts": float("nan")}, {"sp": float("inf")}, {"fp": -1}, {"block": 1000}])
def test_bad_endpoint_has_no_score(change):
    assert measure(now={**END, **change}) is None


def test_empty_duplicate_zero_liquidity_and_changed_protocol_supply_no_score():
    assert measure([]) is None
    assert measure([swap(), swap()]) is None
    assert measure([swap(liquidity=0)]) is None
    assert measure(now={**END, "fp": 4}) is None
    assert measure(u1_prev=float("nan")) is None


def test_range_boundary_is_lower_inclusive_upper_exclusive():
    spacing = 10
    lower = math.floor(math.log(.95, 1.0001) / spacing) * spacing
    upper = math.ceil(math.log(1.05, 1.0001) / spacing) * spacing
    assert measure([swap(tick=lower)])["eff_apr"] > 0
    assert measure([swap(tick=upper)])["eff_apr"] == 0


@pytest.mark.parametrize("since,enabled", [(None, False), (NOW + 1, False), (NOW, True), (NOW - 1, True)])
@pytest.mark.parametrize("scan_ts", [NOW - 1000, NOW + 1000])
def test_effective_time_selects_only_new_admission_rows(since, enabled, scan_ts):
    cfg = {**OU.DEFAULTS, "probe_usd": 90., "eff_apr_method_since": None if since is None
           else datetime.fromtimestamp(since, timezone.utc).isoformat()}
    assert OU.apr_method_enabled(cfg, NOW) is enabled
    t0, t1 = "0x" + "21" * 20, "0x" + "22" * 20
    previous, current = {**PREV, "qbal": 10**24}, {**END, "qbal": 10**24, "fg0": 10**30}
    rows = OU.onchain_rows("bsc", {POOL: [t0,t1,3000,1,NOW-100*86400,"uni_v3",True]},
                           {POOL:[previous,current]}, {t0:{"symbol":"MEME"},t1:{"symbol":"USD"}},
                           {POOL:1}, 1., {t1:1e-18}, scan_ts, cfg,
                           activity={"samples":[swap()],"windows":[(1001,11001)]})
    legacy = OU.measured_apr(previous,current,1e-18,1e-18,90.,.05,[current],None,10)
    assert rows[0].get("eff_apr_method") == (OU.APR_METHOD if enabled else None)
    if enabled:
        assert rows[0]["eff_apr"] == min(legacy["eff_apr"], 5 * measure()["eff_apr"])
    else:
        assert rows[0]["eff_apr"] == legacy["eff_apr"]


def test_null_scan_candidate_bytes_and_requests_match_independent_master(tmp_path, monkeypatch):
    import test_discovery_compatibility as C
    monkeypatch.setattr(C,"BASELINE","d500f86")
    monkeypatch.setitem(OU.DEFAULTS,"eff_apr_method_since",None)
    scenario = C.scans.__wrapped__(SimpleNamespace(param="cold"),tmp_path,monkeypatch)
    for old,new in scenario.compared:
        for chain in C.CHAINS:
            a,b = old["result"]["chains"][chain],new["result"]["chains"][chain]
            assert "error" not in a and "error" not in b
            assert json.dumps(a["cands"],default=str).encode() == json.dumps(b["cands"],default=str).encode()
    assert scenario.worlds["old"].queries == scenario.worlds["new"].queries
    assert scenario.worlds["old"].rpc_reads == scenario.worlds["new"].rpc_reads


@pytest.mark.parametrize("n,expected", [(19, False), (20, True), (21, True)])
def test_steady_minimum_samples_boundary(n, expected):
    result = build(row(base="NVDA"), history(), samples(n=n))
    assert bool(result["top_steady"]) is expected
    assert bool(result["insufficient_samples"]) is (not expected)
    assert result["rules"]["min_steady_samples"] == 20


def test_apr_window_sample_count_cannot_borrow_samples_from_outside_its_window():
    result = build(row(valid_sample_count=19), logs=samples(n=20))
    assert not result["top_steady"]
    assert len(result["insufficient_samples"]) == 1


def test_volatile_stock_hint_remains_visible_but_cannot_be_steady():
    result = build(row(base="HOOD"), history(.25), samples())
    assert result["rows"][0]["category"] == ["tokenized_stock_hint"]
    assert not result["top_steady"]
    assert result["rows"][0]["identity_verified"] is None
    assert result["eff_apr_method"] == OU.APR_METHOD


@pytest.mark.parametrize("sigma,width,expected", [(.03,.05,True),(.030001,.05,False),(.03,.050001,False),(None,.01,False)])
def test_stock_steady_sigma_and_width_boundaries(monkeypatch,sigma,width,expected):
    monkeypatch.setattr(D,"_history_features",lambda *a:(sigma,width,{},[]))
    assert bool(build(row(base="NVDA"))["top_steady"]) is expected


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), -1, True])
def test_bad_apr_has_no_steady_rank(value):
    assert not build(row(eff_apr=value))["top_steady"]


def components():
    legacy = {"eff_apr": 20., "eff_apr_raw": 40., "lp_fees_usd_day": 200., "dt_h": 24., "in_range": .5}
    sampled = {"eff_apr": 2., "eff_apr_raw": 4., "lp_fees_usd_day": 20., "dt_h": 24., "in_range": .5,
               "valid_sample_count": 20, "sample_share": .02}
    return legacy, sampled


@pytest.mark.parametrize("k,expected", [(2,4), (3,6), (5,10)])
def test_cap_controls_all_fee_metrics_and_does_not_mutate_components(k,expected):
    legacy,sampled=components();before=deepcopy((legacy,sampled))
    actual=OU.capped_apr(legacy,sampled,k)
    assert (actual["eff_apr"],actual["eff_apr_raw"],actual["lp_fees_usd_day"]) == (expected,2*expected,10*expected)
    assert actual["apr_capped"] is True
    assert (legacy,sampled)==before


def test_ordinary_legacy_score_is_preserved_and_no_sample_has_no_fallback():
    legacy,sampled=components()
    legacy.update(eff_apr=1.,eff_apr_raw=2.,lp_fees_usd_day=10.)
    actual=OU.capped_apr(legacy,sampled)
    for key in ("eff_apr","eff_apr_raw","lp_fees_usd_day"):
        assert actual[key]==legacy[key]
    assert actual["apr_capped"] is False
    assert OU.capped_apr(legacy,None) is None
    assert OU.capped_apr(None,sampled) is None


@pytest.mark.parametrize("key", ["eff_apr","eff_apr_raw","lp_fees_usd_day","dt_h"])
@pytest.mark.parametrize("bad", [None,float("nan"),float("inf"),-1,True])
def test_invalid_component_cannot_survive_as_a_hybrid_score(key,bad):
    legacy,sampled=components()
    legacy[key]=bad
    assert OU.capped_apr(legacy,sampled) is None


@pytest.mark.parametrize("which", [0,1,2])
@pytest.mark.parametrize("key", ["ts","block","sp","fp","liq","fg0","fg1"])
def test_missing_snapshot_field_retains_named_unscored_row_and_discovery_reason(which,key):
    t0,t1="0x"+"21"*20,"0x"+"22"*20
    hist=[{**PREV,"qbal":10**24},
          {**PREV,"ts":NOW-43200,"block":6000,"qbal":10**24},
          {**END,"qbal":10**24,"fg0":10**30}]
    del hist[which][key]
    cfg={**OU.DEFAULTS,"probe_usd":90.,"eff_apr_method":OU.APR_METHOD}
    reg={POOL:[t0,t1,3000,1,NOW-100*86400,"uni_v3",True]}
    actual=OU.onchain_rows("bsc",reg,{POOL:hist},{t0:{"symbol":"MEME"},t1:{"symbol":"USD"}},
                           {POOL:20},1.,{t1:1e-18},NOW,cfg,
                           activity={"samples":[swap()],"windows":[(1001,11001)]})
    assert len(actual)==1 and actual[0]["pool"]==POOL
    assert actual[0]["base"]=="MEME" and actual[0]["quote"]=="USD"
    assert actual[0]["eff_apr"] is None and actual[0]["vol24"] is None
    assert actual[0]["apr_reason"]=="snapshot_history_incomplete"
    payload=D.build_discovery("bsc",actual,{POOL:hist},[],reg,NOW)
    assert payload["rows"][0]["name"]==actual[0]["name"]
    assert "snapshot_history_incomplete" in payload["rows"][0]["reasons"]
    assert not payload["top_steady"]


def test_publish_discovery_retains_name_and_reason_when_latest_timestamp_is_missing(tmp_path):
    from lpbot.rotation import onchain_scan as OS
    t0,t1="0x"+"21"*20,"0x"+"22"*20
    hist=[{**PREV,"qbal":10**24},{**END,"qbal":10**24}]
    del hist[-1]["ts"]
    cfg={**OU.DEFAULTS,"probe_usd":90.}
    reg={POOL:[t0,t1,3000,1,NOW-100*86400,"uni_v3",True]}
    OS._publish_discovery("bsc",tmp_path,[],{POOL:{"hist":hist}},
                          {t0:{"symbol":"MEME"},t1:{"symbol":"USD"}}, {POOL:0},[],{t1:1e-18},cfg,NOW,
                          {},None,{"wrapped_native":t1,"stables":[t1]},1.,None,reg)
    payload=json.loads((tmp_path/"discovery_bsc.json").read_text())
    assert "error_class" not in payload and len(payload["rows"])==1
    actual=payload["rows"][0]
    assert actual["base"]=="MEME" and actual["quote"]=="USD"
    assert actual["metrics"]["eff_apr"] is None
    assert "snapshot_history_incomplete" in actual["reasons"]


def test_no_sample_does_not_restore_a_large_legacy_score_in_onchain_rows():
    t0,t1="0x"+"21"*20,"0x"+"22"*20
    hist=[{**PREV,"qbal":10**24},{**END,"qbal":10**24,"fg0":10**35}]
    cfg={**OU.DEFAULTS,"probe_usd":90.,"eff_apr_method":OU.APR_METHOD}
    actual=OU.onchain_rows("bsc",{POOL:[t0,t1,3000,1,NOW-100*86400,"uni_v3",True]},
                           {POOL:hist},{t0:{"symbol":"MEME"},t1:{"symbol":"USD"}},
                           {POOL:20},1.,{t1:1e-18},NOW,cfg,activity={"samples":[],"windows":[(1001,11001)]})
    assert len(actual)==1 and actual[0]["name"]=="MEME / USD 0.3%"
    assert actual[0]["eff_apr"] is None and actual[0]["apr_reason"]=="sampled_apr_unavailable"
