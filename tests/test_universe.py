"""Rotation universe: GeckoTerminal parsing / candidate selection (offline, M1 recorded pages) and the sigma seed."""
from __future__ import annotations

import json
import math

import pytest

from lpbot import config
from lpbot.rotation import universe as U

U_CFG = {"min_tvl_usd": 100000, "min_vol24_usd": 50000, "min_tx24": 200, "min_age_d": 1, "top_n": 10}


def _rows(fee_fn=None):
    """Recorded GT pages; the fee comes from `fee_fn` (on-chain fee() in production). The default stands in for the
    chain with the tier GT printed in the name, which is what fee() returned for these recorded pools."""
    rows = []
    for n in ("robinhood", "bsc"):
        rows += U.parse_pools(json.load(open(config.FIXTURES_DIR / "gt" / f"gt_{n}_1.json")), n, 1_792_000_000)
    names = {(r["chain"], r["pool"]): r["fee_name"] for r in rows}
    return U.fill_onchain_fees(rows, U_CFG, fee_fn or (lambda ch, p: names[(ch, p)]))


def test_gt_candidates_rank_on_the_onchain_fee_never_the_listing_name():
    """M4a C28 (owner): a tier is a pool-creation parameter (forks enable non-standard tiers; 5 %+ pools exist), so the
    fee must be the pool's own fee(): a pool GT names "1%" whose fee() is 5 % ranks at 5 %; non-standard tiers pass;
    a failed lookup is not a candidate; rows below the floors are never looked up."""
    ch = config.load("chains")
    base = U.select_candidates(_rows(), ch, U_CFG, set())
    k0 = base[0]
    looked = []

    def fee_fn(c, p):
        looked.append(p)
        if p == k0["pool"]:
            return 0.05                                        # 5 % tier: not in any 'standard' list
        if p == base[1]["pool"]:
            return 0.008                                       # 0.8 %: non-standard
        return {(r["chain"], r["pool"]): r["fee_name"] for r in _rows()}[(c, p)]
    rows = _rows(fee_fn)
    by = {c["pool"]: c for c in U.select_candidates(rows, ch, {**U_CFG, "top_n": 50}, set())}
    assert by[k0["pool"]]["fee"] == 0.05 and by[k0["pool"]]["adv_apr"] == pytest.approx(
        0.05 * k0["vol24"] / k0["tvl"] * 365)
    assert by[base[1]["pool"]]["fee"] == 0.008

    def broken(c, p):
        if p == k0["pool"]:
            raise RuntimeError("fee() reverted")
        return fee_fn(c, p)
    assert k0["pool"] not in {c["pool"] for c in U.select_candidates(_rows(broken), ch, {**U_CFG, "top_n": 50}, set())}
    assert all(r["fee"] is None for r in rows if r["tvl"] < U_CFG["min_tvl_usd"] or r["vol24"] < U_CFG["min_vol24_usd"])
    assert all(r["pool"] in looked for r in rows if r["fee"] is not None)
    raw = U.parse_pools(json.load(open(config.FIXTURES_DIR / "gt" / "gt_bsc_1.json")), "bsc", 1_792_000_000)
    assert all(r["fee"] is None for r in raw) and U.select_candidates(raw, ch, U_CFG, set()) == []   # name alone: nothing
    # a 0 tier is the pool's real fee (falsy, not missing): kept and ranked at adv_apr 0, not dropped as "no fee"
    zero = U.select_candidates(_rows(lambda c, p: 0.0 if p == k0["pool"] else fee_fn(c, p)), ch,
                               {**U_CFG, "top_n": 50}, set())
    assert {c["pool"]: c for c in zero}[k0["pool"]]["adv_apr"] == 0.0


def test_parse_pools_rows_have_money_fields():
    rows = _rows()
    assert len(rows) == 40 and all(r["pool"].startswith("0x") and r["chain"] in ("bsc", "robinhood") for r in rows)
    assert all(r["tvl"] >= 0 and r["vol24"] >= 0 for r in rows)


def test_select_candidates_only_supported_dex_meme_vs_quote_ranked():
    ch = config.load("chains")
    cands = U.select_candidates(_rows(), ch, U_CFG, set())
    assert cands
    for c in cands:
        assert c["dex"] == U.GT_DEX[c["chain"]]
        q = {ch[c["chain"]]["wrapped_native"].lower(), *(s.lower() for s in ch[c["chain"]]["stables"])}
        assert c["risky_addr"] not in q and (c["base_addr"] in q or c["quote_addr"] in q)
        assert c["risky"] not in U.NON_MEME | U.STABLE_SYMS and c["tvl"] >= 1e5
    assert [c["adv_apr"] for c in cands] == sorted((c["adv_apr"] for c in cands), reverse=True)
    excl = U.select_candidates(_rows(), ch, U_CFG, {cands[0]["key"]})
    assert cands[0]["key"] not in {c["key"] for c in excl}
    assert len(U.select_candidates(_rows(), ch, {**U_CFG, "top_n": 1}, set())) == 1


def test_sigma_from_ohlcv_matches_strategy_estimator():
    now = 1_792_000_000
    candles = [[now - 3600 * (60 - i), 1, 1, 1, 1.0 * math.exp(0.01 * (-1) ** i), 1] for i in range(60)]
    s = U.sigma_from_ohlcv(candles, now)
    assert abs(s - 0.02 * math.sqrt(24)) < 1e-3                     # alternating +-1 % moves: ~2 % per hour
    assert U.sigma_from_ohlcv(candles[:10], now) is None               # < 24 hourly samples -> no seed


# ----------------------------------------------------------------------------- GoPlus verdict (M1 recorded records)
from lpbot.rotation.entry_gate import goplus_verdict  # noqa: E402

E_CFG = {"max_sell_tax": 0.01, "max_top1": 0.20, "max_top10": 0.60}


def _gp(addr):
    return json.load(open(config.FIXTURES_DIR / "goplus" / f"goplus_bsc_{addr}.json"))["data"]


def test_goplus_clean_renounced_meme_passes_and_pools_dead_are_excluded_from_holders():
    tok = "0x4fa7c69a7b69f8bc48233024d546bc299d6b03bf"                      # quq: owner renounced, no flags
    d = _gp(tok)
    pools = {h["address"].lower() for h in d["holders"] if h.get("tag")}  # tagged DEX pools
    flags, hold = goplus_verdict(d, tok, lambda a: a in pools, E_CFG)
    assert flags[0] == "PASS" and "renounced" in flags[1]
    assert "top1" in hold[1]
    # the 49.5 % PancakeV3 pool and the 20.8 % dead address are not holders; counting the pool would fail top1
    flags2, hold2 = goplus_verdict(d, tok, lambda a: False, E_CFG)
    assert hold2[0] == "FAIL" and hold[1] != hold2[1]


def test_goplus_owner_active_privileges_fail_and_missing_record_is_uncertain():
    tok = "0x0c69199c1562233640e0db5ce2c399a88eb507c7"                      # CYS: mintable + blacklist, owner active
    flags, _ = goplus_verdict(_gp(tok), tok, lambda a: False, E_CFG)
    assert flags[0] == "FAIL" and "is_mintable" in flags[1] and "is_blacklisted" in flags[1]
    tok = "0x0e63b9c287e32a05e6b9ab8ee8df88a2760225a9"                      # PIEVERSE: hidden owner -> always fails
    flags, _ = goplus_verdict(_gp(tok), tok, lambda a: False, E_CFG)
    assert flags[0] == "FAIL" and "hidden_owner" in flags[1]
    f, h = goplus_verdict(None, tok, lambda a: False, E_CFG)
    assert f[0] == h[0] == "FAIL" and "uncertain" in f[1]


def test_min_adv_apr_floor_drops_low_yield_pools():
    """M4a C6: AGT (16 %) and AKE (12 %) took dynamic places; a 100 % advertised-APR floor keeps quq (443 %) and
    IGNITION (159 %) from the recorded pages and drops Q (42 %)."""
    ch = config.load("chains")
    allc = U.select_candidates(_rows(), ch, U_CFG, set())
    hi = U.select_candidates(_rows(), ch, {**U_CFG, "min_adv_apr": 1.0}, set())
    assert {c["key"] for c in hi} == {c["key"] for c in allc if c["adv_apr"] >= 1.0}
    assert len(hi) < len(allc) and all(c["adv_apr"] >= 1.0 for c in hi)
    assert U.select_candidates(_rows(), ch, U_CFG, set()) == allc          # no key -> no floor (older configs)


# ----------------------------------------------------------------------------- DexScreener fallback (M4a C7)
def _ds():
    return json.load(open(config.FIXTURES_DIR / "dexscreener" / "ds_1.json"))

WALLET_TOK = "0x0339f5459fc690ac85f1782e15782a151b4a9e1b"
AGT_TOK = "0x5dbde81fce337ff4bcaaee4ca3466c00aecae274"


def test_parse_ds_pairs_maps_only_the_supported_v3_deployment():
    fx = _ds()
    rows = U.parse_ds_pairs(fx["token_pairs"][f"robinhood:{WALLET_TOK}"], "robinhood", fx["fetched_ts"])
    sup = [r for r in rows if r["dex"] == U.GT_DEX["robinhood"]]
    r = next(x for x in sup if x["pool"] == "0x9501a20bedb8bea0798fe5d4c411f5e270965d49")   # WALLET/WETH 1 %
    assert r["base_addr"] == WALLET_TOK and r["quote"] == "WETH" and r["fee"] is None and r["estimated"]
    assert r["tvl"] > 1e5 and r["vol24"] > 0 and r["tx24"] > 0 and r["age_d"] > 1 and r["quote_usd"] > 1000
    assert any(x["dex"].startswith("ds:") for x in rows)                      # v4 / v2 / other dexes never match
    assert all(x["dex"].startswith("ds:") for x in rows if x not in sup)
    assert U.parse_ds_pairs(fx["token_pairs"][f"robinhood:{WALLET_TOK}"], "bsc", 0) == []


def test_scan_ds_expands_seed_tokens_reads_fee_on_chain_and_flags_estimated():
    fx = _ds()
    ch = config.load("chains")
    calls = []

    def get(url):
        chain, tok = url.rsplit("/", 2)[-2:]
        return fx["token_pairs"].get(f"{chain}:{tok}", [])

    def fee_fn(chain, pool):
        calls.append((chain, pool))
        return 0.01 if chain == "robinhood" else 0.0001
    seeds = {"robinhood": {WALLET_TOK}, "bsc": {AGT_TOK}}
    rows = U.scan_ds(["robinhood", "bsc"], seeds, U_CFG, fx["fetched_ts"], fee_fn, get=get)
    # fee looked up only for supported-deployment rows above the TVL / volume floors
    assert calls and all(next(r for r in rows if r["pool"] == p)["dex"] == U.GT_DEX[c] for c, p in calls)
    cands = U.select_candidates(rows, ch, U_CFG, set())
    w = next(c for c in cands if c["pool"] == "0x9501a20bedb8bea0798fe5d4c411f5e270965d49")
    assert w["estimated"] and w["fee"] == 0.01 and w["risky"] == "WALLET"
    assert w["adv_apr"] == pytest.approx(0.01 * w["vol24"] / w["tvl"] * 365)
    agt = [c for c in cands if c["chain"] == "bsc"]
    assert agt and all(c["risky_addr"] == AGT_TOK and c["quote_addr"] in
                       {ch["bsc"]["wrapped_native"], *ch["bsc"]["stables"]} | {c["base_addr"]} for c in agt)
    # GT rows keep estimated False
    assert not any(c["estimated"] for c in U.select_candidates(_rows(), ch, U_CFG, set()))


def test_seed_tokens_from_gt_rows_are_risky_sides_of_supported_pools():
    ch = config.load("chains")
    seeds = U.seed_tokens_from_rows(_rows(), ch)
    quotes = {a.lower() for c in ch.values() for a in [c["wrapped_native"], *c["stables"]]}
    assert seeds["bsc"] and seeds["robinhood"] and not (set().union(*seeds.values()) & quotes)
    q = next(r for r in _rows() if r["name"].startswith("quq"))
    assert q["base_addr"] in seeds["bsc"]


# ----------------------------------------------------------------------------- effective-APR entry floor (M4a C8)
from lpbot.rotation import entry_gate as EG  # noqa: E402
from lpbot.types import PoolMeta, TokenMeta  # noqa: E402
from lpbot.v3math.liquidity import get_amounts_for_liquidity  # noqa: E402

SP = int(2 ** 96 * (2e-4) ** 0.5)                      # token1 per token0 (raw) = 2e-4, e.g. a meme quoted in WETH


def test_effective_apr_empty_pool_is_the_full_fee_and_mm_stacked_pool_is_near_zero():
    full = EG.effective_apr(SP, 0, 0.05, 1000.0, 4000.0, 18, 0.01, 100_000)
    assert full == pytest.approx(0.01 * 100_000 / 1000 * 365)
    l_ours = 1000 / 4000 * 1e18 / ((SP / 2 ** 96) * (2 - (0.95) ** 0.5 - 1 / (1.05) ** 0.5))
    assert EG.effective_apr(SP, int(l_ours), 0.05, 1000.0, 4000.0, 18, 0.01, 100_000) == pytest.approx(full / 2, rel=1e-6)
    # quq-like: a market maker stacks ~1e6x our liquidity at the price -> the advertised APR is not ours
    assert EG.effective_apr(SP, int(l_ours * 1e6), 0.05, 1000.0, 4000.0, 18, 0.01, 100_000) < 0.01
    assert EG.effective_apr(SP, 0, 0.05, 1000.0, 0.0, 18, 0.01, 100_000) == 0.0             # no price -> fails a floor


def test_effective_apr_liquidity_is_what_the_probe_buys():
    """L_ours from the closed form, fed back through the v3 amount math, is worth probe_usd."""
    w, usd, px1 = 0.05, 1000.0, 4000.0
    s = SP / 2 ** 96
    l_ours = usd / px1 * 1e18 / (2 * s - s * (1 - w) ** 0.5 - s / (1 + w) ** 0.5)
    a0, a1 = get_amounts_for_liquidity(SP, int(SP * (1 - w) ** 0.5), int(SP * (1 + w) ** 0.5), int(l_ours))
    assert (a0 * s * s + a1) / 1e18 * px1 == pytest.approx(usd, rel=1e-6)


def _targets(capital: float, **entry) -> dict:
    return {"live_satellite_max_usd": capital, "universe": {"slot": "satellite", "entry": {
        "max_sell_tax": 0.01, "exit_probe_multiple": 4.0, "max_exit_bps": 100, "min_quote_tvl_usd": 25000,
        "max_top1": 0.2, "max_top10": 0.6, "min_eff_apr": 1.0, "eff_probe_multiple": 1.0, **entry}}}


def _gate_fixture(monkeypatch, liquidity: int, exit_bps: float = 30.0, capital: float = 250.0, sold: list | None = None):
    ch = config.load("chains")
    weth = ch["robinhood"]["wrapped_native"]
    meme, pool = "0x" + "11" * 20, "0x" + "22" * 20
    meta = PoolMeta("robinhood", pool, "uniswap_v3", TokenMeta(meme, "MEME", 18), TokenMeta(weth, "WETH", 18), 10000, 200, 0)
    G = EG.G
    monkeypatch.setattr(G, "token_status", lambda rpc, a: {"baseline": {}, "code_size": 5000})
    monkeypatch.setattr(G, "sell_tax_estimate", lambda *a: (0.0, ""))
    monkeypatch.setattr(G, "exit_quote_cost_bps", lambda *a: (sold.append(a[3]) if sold is not None else None) or exit_bps)
    monkeypatch.setattr(G, "pool_balances", lambda rpc, m: (10 ** 24, 50 * 10 ** 18))

    class Rpc:
        def eth_call(self, to, data):
            if data.startswith(EG.abi.selector("getPool(address,address,uint24)")):
                return "0x" + "0" * 24 + pool[2:]
            if data == EG.abi.selector("slot0()"):
                return "0x" + f"{SP:064x}" + "0" * 64 * 6
            if data == EG.abi.selector("liquidity()"):
                return "0x" + f"{liquidity:064x}"
            raise AssertionError(data)
    cand = {"risky_addr": meme, "base_addr": meme, "base_usd": 0.8, "quote_usd": 4000.0, "vol24": 100_000, "adv_apr": 3.0}
    ecfg = EG.sized_entry(_targets(capital), "satellite")             # C35: probes from the capital
    gp = lambda chain, tok: None                                       # noqa: E731 - stops right after eff_apr
    return lambda cfg: EG.entry_gate(Rpc(), None, ch, {}, cand, meta, cfg, None, goplus=gp), ecfg


def test_entry_gate_eff_apr_floor_rejects_mm_stacked_pool_and_is_off_without_the_key(monkeypatch):
    gate, ecfg = _gate_fixture(monkeypatch, 10 ** 30)
    g = gate(ecfg)
    assert not g["ok"] and g["checks"]["eff_apr"][0] == "FAIL" and "advertised 300%" in g["checks"]["eff_apr"][1]
    assert "goplus" not in g["checks"]
    g = gate({k: v for k, v in ecfg.items() if k != "min_eff_apr"})   # older configs: no floor, goes on to GoPlus
    assert "eff_apr" not in g["checks"] and g["checks"]["goplus"][0] == "FAIL"
    gate, ecfg = _gate_fixture(monkeypatch, 10 ** 18)                  # thin pool: our share is large -> passes
    g = gate(ecfg)
    assert g["checks"]["eff_apr"][0] == "PASS" and g["checks"]["goplus"][0] == "FAIL"


def test_price_impact_takes_exactly_the_fee_tier_out_of_the_quote():
    # 1 % fee, 0.5 % impact: out = 0.99 x 0.995 of mid -> quote cost 149.5bp, impact 50bp
    assert EG.G.price_impact_bps(1e4 * (1 - 0.99 * 0.995), 10000) == pytest.approx(50.0)
    assert EG.G.price_impact_bps(1e4 * (1 - 0.97 * 0.999), 30000) == pytest.approx(10.0)   # 3 % tier
    assert EG.G.price_impact_bps(1.0, 100) == pytest.approx(0.0, abs=1e-9)                 # 0.01 %: fee only


def test_entry_gate_exit_limit_measures_depth_not_the_fee_tier(monkeypatch):
    """Owner ruling 2026-10-18 (M4a C28): a 1 % pool quoting 104bp (WALLET, C26) is 4bp of impact -> passes the 100bp
    exit check; a 1 % pool whose quote is 1 % fee + 1.5 % impact still fails."""
    gate, ecfg = _gate_fixture(monkeypatch, 10 ** 18, exit_bps=104.1)
    g = gate(ecfg)
    assert g["checks"]["exit"][0] == "PASS" and "impact 4.1bp" in g["checks"]["exit"][1]
    assert "quote 104.1bp incl. 1% fee" in g["checks"]["exit"][1]
    gate, ecfg = _gate_fixture(monkeypatch, 10 ** 18, exit_bps=1e4 * (1 - 0.99 * 0.985))
    g = gate(ecfg)
    assert not g["ok"] and g["checks"]["exit"][0] == "FAIL" and "impact 150.0bp" in g["checks"]["exit"][1]


def test_scan_lists_the_supported_v3_deployment_not_the_whole_chain():
    """M4a C23d: the chain-wide top-volume listing was mostly v4 / v2 pools, so v3 candidates never made 2 pages."""
    urls = []

    def get(url):
        urls.append(url)
        n = "robinhood" if "/networks/robinhood/" in url else "bsc"
        return json.load(open(config.FIXTURES_DIR / "gt" / f"gt_{n}_1.json"))
    rows = U.scan(["robinhood", "bsc"], 2, 1_792_000_000, get=get)
    assert len(urls) == 4 and len(rows) == 80
    for u in urls:
        ch = "robinhood" if "/networks/robinhood/" in u else "bsc"
        assert f"/networks/{ch}/dexes/{U.GT_DEX[ch]}/pools?" in u and "sort=h24_volume_usd_desc" in u


# ----------------------------------------------------------------------------- C35: probe sizes from the capital
def test_probe_sizes_are_the_configured_capital_times_the_multiples():
    """Owner rule 2026-10-18 (M4a C35): exit / eff_apr probes = multiple x the slot's deployable capital from targets.yaml
    (satellite: live_satellite_max_usd; other slots: live_allocation_usd), so a capital change rescales them."""
    t = config.load("targets")
    e = EG.sized_entry(t, "satellite")
    assert e["capital_usd"] == t["live_satellite_max_usd"] == 44.9
    assert e["exit_probe_usd"] == pytest.approx(4.0 * 44.9) and e["eff_probe_usd"] == pytest.approx(44.9)
    m = EG.sized_entry(t, "main")
    assert m["capital_usd"] == 90.0 and m["exit_probe_usd"] == pytest.approx(360.0) and m["eff_probe_usd"] == 90.0
    big = EG.sized_entry({**t, "live_satellite_max_usd": 100_000}, "satellite")       # a future $100k satellite book
    assert big["exit_probe_usd"] == pytest.approx(400_000) and big["eff_probe_usd"] == pytest.approx(100_000)
    no_cap = {k: v for k, v in t.items() if k != "live_satellite_max_usd"}           # falls back to the live allocation
    assert EG.slot_capital_usd({**no_cap, "live_allocation_usd": {"satellite": 30}}, "satellite") == 30.0
    for k in ("exit_probe_usd", "eff_probe_usd", "capital_usd"):                     # resolved values never live in config
        assert k not in t["universe"]["entry"]


def test_sized_entry_refuses_fixed_probes_missing_multiples_and_no_capital():
    with pytest.raises(ValueError, match="directly"):
        EG.sized_entry(_targets(44.9, exit_probe_usd=350), "satellite")
    with pytest.raises(ValueError, match="directly"):
        EG.sized_entry(_targets(44.9, eff_probe_usd=1000), "satellite")
    with pytest.raises(ValueError, match="exit_probe_multiple"):
        EG.sized_entry(_targets(44.9, exit_probe_multiple=None), "satellite")
    with pytest.raises(ValueError, match="eff_probe_multiple"):
        EG.sized_entry(_targets(44.9, eff_probe_multiple=0), "satellite")
    with pytest.raises(ValueError, match="no deployable capital"):
        EG.sized_entry(_targets(0), "satellite")
    with pytest.raises(ValueError, match="no deployable capital"):
        EG.sized_entry({**_targets(44.9), "live_allocation_usd": {"stock": 0}}, "stock")
    for bad in (float("nan"), float("inf"), -1.0, True, "44.9"):           # C35 review: NaN would slip past the floors
        with pytest.raises(ValueError, match="no deployable capital"):
            EG.sized_entry(_targets(bad), "satellite")
        with pytest.raises(ValueError, match="exit_probe_multiple"):
            EG.sized_entry(_targets(44.9, exit_probe_multiple=bad), "satellite")


def test_live_satellite_cap_is_within_the_33pct_satellite_share_of_the_live_book():
    """The capital the probes read is a safety-line number: satellite <= cap_share x (main + satellite)."""
    t = config.load("targets")
    main, sat, share = t["live_allocation_usd"]["main"], t["live_satellite_max_usd"], t["slots"]["satellite"]["cap_share"]
    assert sat <= share * (main + sat) + 1e-9


def test_gate_sells_the_capital_derived_probe_and_scales_with_it(monkeypatch):
    """The exit quote sells exit_probe_multiple x capital of the risky token at its USD price (meme $0.8, 18 dec);
    the eff_apr probe is the capital itself and is named in the verdict. Small and large books asserted separately."""
    sold = []
    gate, ecfg = _gate_fixture(monkeypatch, 10 ** 18, capital=44.9, sold=sold)             # today's satellite cap
    g = gate(ecfg)
    assert (ecfg["exit_probe_usd"], ecfg["eff_probe_usd"]) == (pytest.approx(179.6), pytest.approx(44.9))
    assert sold == [int(179.6 / 0.8 * 10 ** 18)]                                           # 224.5 MEME
    assert "for $179.6" in g["checks"]["exit"][1] and "for $44.9" in g["checks"]["eff_apr"][1]
    sold = []
    gate, ecfg = _gate_fixture(monkeypatch, 10 ** 18, capital=100_000.0, sold=sold)        # a future $100k book
    g = gate(ecfg)
    assert (ecfg["exit_probe_usd"], ecfg["eff_probe_usd"]) == (pytest.approx(400_000), pytest.approx(100_000))
    assert sold == [int(400_000 / 0.8 * 10 ** 18)]                                         # 500k MEME
    assert "for $400,000.0" in g["checks"]["exit"][1] and "for $100,000.0" in g["checks"]["eff_apr"][1]


def test_eff_apr_at_our_size_is_higher_than_at_a_larger_probe_and_mm_stacked_pools_fail_at_any_size(monkeypatch):
    """Smaller (real-size) probe -> less self-dilution -> eff_apr closer to the pool's fee rate; a market-maker-stacked
    pool (quq class) stays far below the floor whatever the probe size: the floor still means something."""
    lp = 10 ** 18
    small, large = (EG.effective_apr(SP, lp, 0.05, usd, 4000.0, 18, 0.01, 100_000) for usd in (44.9, 1000.0))
    assert small > large
    for usd in (44.9, 1000.0, 400_000.0):
        assert EG.effective_apr(SP, 10 ** 30, 0.05, usd, 4000.0, 18, 0.01, 100_000) < 0.05
    for cap in (44.9, 1000.0):
        gate, ecfg = _gate_fixture(monkeypatch, 10 ** 30, capital=cap)
        assert gate(ecfg)["checks"]["eff_apr"][0] == "FAIL"


def test_exit_probe_multiple_is_a_depth_margin_k_x_size_equals_depth_over_k():
    """The 4x default's justification (targets.yaml): in v3 the price move of a sell is set by amount / L, so selling
    k x the capital at today's depth moves the price exactly as selling 1 x at depth / k (here k = 4 -> depth at 25 %)."""
    from lpbot.v3math.sqrtprice import get_next_sqrt_price_from_input
    sp, liq, amt = 2 ** 96, 10 ** 24, 10 ** 21
    for z in (True, False):
        a = get_next_sqrt_price_from_input(sp, liq, 4 * amt, z)
        b = get_next_sqrt_price_from_input(sp, liq // 4, amt, z)
        assert abs(a - b) <= 2
