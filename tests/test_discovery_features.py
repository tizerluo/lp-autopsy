"""Pure shadow features: synthetic snapshots/logs only; no reads, writes or input mutation."""
from __future__ import annotations

import copy
import json
import math

import pytest

from lpbot.chain.abi import T_SWAP_PCS, T_SWAP_UNI
from lpbot.rotation import discovery as D
from lpbot.rotation.onchain_universe import sigma_from_snapshots

NOW = 1_800_000_000
Q96 = 1 << 96
POOL = "0x" + "11" * 20
OTHER_POOL = "0x" + "12" * 20
TOKEN0, TOKEN1 = "0x" + "21" * 20, "0x" + "22" * 20


def row(pool=POOL, **kwargs):
    return {"chain": "bsc", "pool": pool, "name": "TSLAB / USDT", "base": "TSLAB", "quote": "USDT",
            "dex": "pcs_v3", "tradable": True, "eff_apr": 2.0, "tvl": 1_000_000.0,
            "vol24": 50_000_000.0, **kwargs}


def history(width=0.0):
    return [{"ts": NOW - 86400 + i * 7200, "sp": int(Q96 * math.sqrt(1 + width * (i % 2)))}
            for i in range(13)]


def registry(pool=POOL, qi=0):
    return {pool: [TOKEN0, TOKEN1, 2500, qi, NOW - 30 * 86400, "pcs_v3", True]}


def data(a0, a1, topic=T_SWAP_PCS):
    values = [a0, a1, Q96, 10**18, 0] + ([0, 0] if topic == T_SWAP_PCS else [])
    return "0x" + "".join(format(value % (1 << 256), "064x") for value in values)


def samples(pool=POOL, qi=0, n=20, balanced=True, concentration=1):
    logs = []
    for i in range(n):
        quote = 100 if not balanced or i % 2 == 0 else -100
        amounts = (quote, -2 * quote) if qi == 0 else (-2 * quote, quote)
        logs.append({"address": pool, "topics": [T_SWAP_PCS, "0x" + "00" * 32, "0x" + "00" * 32],
                     "data": data(*amounts), "transaction_from": "0x" + format(1 + i % concentration, "040x"),
                     "removed": False})
    return logs


def build(r=None, h=None, logs=None, reg=None, now=NOW, **kwargs):
    return D.build_discovery("bsc", [r if r is not None else row()], {POOL: h if h is not None else history()},
                             logs if logs is not None else samples(), reg if reg is not None else registry(), now, **kwargs)


@pytest.mark.parametrize("chain,base,quote,category", [
    ("bsc", "TSLAB", "USDT", "tokenized_stock_hint"),
    ("bsc", "FXIon", "WBNB", "tokenized_stock_hint"),
    ("bsc", "SPYON", "USDC", "tokenized_stock_hint"),
    ("robinhood", "NVDA", "USDG", "tokenized_stock_hint"),
    ("robinhood", "FXI", "USDG", "tokenized_stock_hint"),
    ("robinhood", "SPY", "USDG", "tokenized_stock_hint"),
    ("bsc", "USDT", "USDC", "major_stable_pair"),
    ("bsc", "WBNB", "ETH", "major_stable_pair"),
    ("bsc", "MEME", "USDT", None),
    ("bsc", "FAKEUSD", "USDT", None),
    ("bsc", "FROB", "USDT", None),
    ("bsc", "TSLABAD", "USDT", None),
])
def test_named_categories_are_explicit_unverified_hints(chain, base, quote, category):
    payload = D.build_discovery(chain, [row(base=base, quote=quote)], {POOL: []}, [], registry(), NOW)
    actual = payload["rows"][0]
    assert actual["key"] == f"{chain}:{POOL}"
    assert actual["category"] == ([category] if category else [])
    assert not payload["top_steady"]  # A naming hint with no price history or Swap samples cannot rank as steady.
    if category:
        assert "symbol_hint_identity_unverified" in actual["reasons"]
    assert actual["wash_score"] is None


def test_low_volatility_uses_existing_sigma_and_squared_price_width():
    h = history(0.002)
    actual = build(row(base="MEME"), h)["rows"][0]
    assert actual["category"] == ["low_volatility"]
    assert actual["metrics"]["sigma"] == sigma_from_snapshots(h, NOW)
    assert actual["metrics"]["price_width_24h"] == pytest.approx(0.002)
    assert build(h=history(3.0))["rows"][0]["metrics"]["price_width_24h"] == pytest.approx(3.0)


@pytest.mark.parametrize("qi", [0, 1])
def test_balanced_concentrated_swaps_rank_above_one_sided_trend_and_dispersion(qi):
    reg = registry(qi=qi)
    balanced = build(logs=samples(qi=qi), reg=reg)["rows"][0]
    one_sided = build(logs=samples(qi=qi, balanced=False), reg=reg)["rows"][0]
    broad = build(h=history(0.2), logs=samples(qi=qi), reg=reg)["rows"][0]
    dispersed = build(logs=samples(qi=qi, concentration=20), reg=reg)["rows"][0]
    low_turnover = build(row(vol24=1_000_000), logs=samples(qi=qi), reg=reg)["rows"][0]
    m = balanced["metrics"]
    assert m["buy_count"] == m["sell_count"] == 10
    assert m["buy_quote_raw"] == m["sell_quote_raw"] == "1000"
    assert m["count_symmetry"] == m["amount_symmetry"] == m["top5_from_share"] == 1
    assert balanced["wash_score"] == pytest.approx(1)
    assert one_sided["wash_score"] == broad["wash_score"] == 0
    assert 0 < dispersed["wash_score"] < balanced["wash_score"]
    assert dispersed["metrics"]["top5_from_share"] == 0.25
    assert 0 < low_turnover["wash_score"] < balanced["wash_score"]


@pytest.mark.parametrize("kind", ["few", "short", "gap", "stale", "duplicates", "conflict", "future"])
def test_incomplete_24h_price_coverage_never_supplies_a_wash_factor(kind):
    h = history()
    if kind == "few":
        h = h[:7]
    elif kind == "short":
        h = h[2:]
    elif kind == "gap":
        h = h[:3] + h[5:]
    elif kind == "stale":
        h = h[:-2]
    elif kind == "duplicates":
        h = h[::2] * 2
    elif kind == "conflict":
        h = h + [{**h[0], "sp": 2 * Q96}]
    else:
        h = h + [{"ts": NOW + 1, "sp": Q96}]
    actual = build(h=h)["rows"][0]
    assert actual["metrics"]["price_width_24h"] is None and actual["wash_score"] is None


@pytest.mark.parametrize("change", [
    {"data": None}, {"data": "0x12"}, {"data": "0x" + "g" * 128}, {"data": data(100, 100)},
    {"data": data(0, -1)}, {"topics": []}, {"topics": ["0x" + "33" * 32]}, {"topic0": 7},
    {"transaction_from": None}, {"transaction_from": ""}, {"transaction_from": float("nan")},
    {"transaction_from": "https://not-an-origin.invalid"}, {"transaction_from": "0x" + "00" * 20},
])
def test_one_invalid_log_or_origin_poisons_the_pool_score_instead_of_partial_high_score(change):
    logs = samples()
    logs.append({**logs[0], **change})  # Keep at least 20 good swaps: a bad extra log still invalidates the score.
    payload = build(logs=logs)
    assert payload["rows"][0]["wash_score"] is None and payload["top_wash"] == []
    assert payload["rows"][0]["metrics"]["valid_sample_count"] >= 20


def test_transaction_origin_never_falls_back_to_indexed_router_and_topic0_is_supported():
    logs = [{**log, "topic0": T_SWAP_UNI, "topics": None,
             "data": data(100 if i % 2 == 0 else -100, -200 if i % 2 == 0 else 200, T_SWAP_UNI)}
            for i, log in enumerate(samples())]
    assert build(logs=logs)["rows"][0]["wash_score"] == 1
    logs[0].pop("transaction_from")
    logs[0]["topics"] = [T_SWAP_UNI, "0x" + "11" * 32, "0x" + "22" * 32]
    actual = build(logs=logs)["rows"][0]
    assert actual["wash_score"] is None and actual["metrics"]["from_coverage"] < 1


@pytest.mark.parametrize("topic,words", [(T_SWAP_UNI, 5), (T_SWAP_PCS, 7)])
@pytest.mark.parametrize("body", ["amounts_only", "truncated", "extra_word"])
def test_swap_body_must_have_the_complete_abi_word_count(topic, words, body):
    logs = samples()
    for i, log in enumerate(logs):
        log["topics"] = [topic]
        log["data"] = data(100 if i % 2 == 0 else -100, -200 if i % 2 == 0 else 200, topic)
    assert build(logs=logs)["rows"][0]["wash_score"] == 1
    valid = logs[0]["data"]
    logs.append({**logs[0], "data": valid[:2 + 128] if body == "amounts_only"
                 else valid[:-64] if body == "truncated" else valid + "0" * 64})
    actual = build(logs=logs)["rows"][0]
    assert len(valid[2:]) == words * 64
    assert actual["metrics"]["valid_sample_count"] == 20 and actual["wash_score"] is None


@pytest.mark.parametrize("field,value", [
    ("vol24", None), ("vol24", float("nan")), ("vol24", float("inf")), ("vol24", -1),
    ("tvl", 0), ("tvl", float("-inf")), ("tvl", True), ("tvl", "100"),
])
def test_missing_or_nonfinite_turnover_fields_never_score(field, value):
    payload = build(row(**{field: value}))
    actual = payload["rows"][0]
    assert actual["metrics"]["vol_tvl"] is None and actual["wash_score"] is None
    json.dumps(payload, allow_nan=False)


@pytest.mark.parametrize("field", ["ts", "sp"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 10**400])
def test_invalid_snapshot_values_never_escape_as_high_scores_or_json_nonfinite(field, value):
    h = history()
    h[5][field] = value
    payload = build(h=h)
    assert payload["rows"][0]["wash_score"] is None
    assert payload["rows"][0]["metrics"]["sigma"] is None
    json.dumps(payload, allow_nan=False)


@pytest.mark.parametrize("qi", [None, True, 0.0, -1, 2, float("nan"), float("inf")])
def test_invalid_quote_leg_does_not_guess_direction(qi):
    payload = build(reg=registry(qi=qi))
    assert payload["rows"][0]["wash_score"] is None
    assert "registry_quote_index_unavailable" in payload["rows"][0]["reasons"]


def test_small_sample_and_turnover_overflow_are_unscored_but_actual_zero_is_zero_score():
    assert build(logs=samples(n=19))["rows"][0]["wash_score"] is None
    assert build(row(vol24=1e308, tvl=5e-324))["rows"][0]["wash_score"] is None
    assert build(row(vol24=0))["rows"][0]["wash_score"] == 0


def test_raw_signed_int256_totals_stay_exact_decimal_strings():
    logs = samples()
    raw = (1 << 255) - 1
    for i, log in enumerate(logs):
        log["data"] = data(raw, -1) if i % 2 == 0 else data(-raw, 1)
    actual = build(logs=logs)["rows"][0]
    assert actual["metrics"]["buy_quote_raw"] == actual["metrics"]["sell_quote_raw"] == str(10 * raw)
    assert actual["wash_score"] == 1


def test_all_snapshot_pools_survive_input_is_untouched_and_top_lists_only_use_finite_scores():
    rows = [row(eff_apr=float("nan")), row(OTHER_POOL, base="USDT", quote="USDC", eff_apr=3)]
    histories = {POOL: history(), OTHER_POOL: history(), "0x" + "14" * 20: history()}
    logs = samples() + samples(OTHER_POOL)
    reg = {**registry(), **registry(OTHER_POOL)}
    before = copy.deepcopy((histories, logs, reg))
    payload = D.build_discovery("bsc", rows, histories, logs, reg, NOW, top_n=1)
    assert (histories, logs, reg) == before
    assert math.isnan(rows[0]["eff_apr"]) and len(rows) == 2
    assert len(payload["rows"]) == 3
    assert [item["pool"] for item in payload["top_steady"]] == [OTHER_POOL]
    assert len(payload["top_wash"]) == 1
    assert payload["top_wash"][0]["pool"] == POOL  # equal shape scores have a deterministic key tie break
    assert payload["rules"]["wash_score"] == "shape_only_not_confirmation"
    json.dumps(payload, allow_nan=False)


def replace_word(encoded, index, value):
    start = 2 + index * 64
    return encoded[:start] + format(value % (1 << 256), "064x") + encoded[start + 64:]


@pytest.mark.parametrize("present,removed", [
    pytest.param(False, None, id="missing"),
    pytest.param(True, True, id="true"),
    pytest.param(True, None, id="null"),
    pytest.param(True, 0, id="integer-zero"),
    pytest.param(True, 1, id="integer-one"),
    pytest.param(True, "false", id="string-false"),
    pytest.param(True, {}, id="object"),
])
def test_r2_one_removed_or_unknown_flag_invalidates_the_whole_pool(present, removed):
    logs = samples()
    assert build(logs=logs)["rows"][0]["wash_score"] == 1
    bad = {**logs[0]}
    if present:
        bad["removed"] = removed
    else:
        bad.pop("removed")
    logs.append(bad)
    payload = build(logs=logs)
    actual = payload["rows"][0]
    assert actual["wash_score"] is None and payload["top_wash"] == []
    assert actual["metrics"]["sample_count"] == 21 and actual["metrics"]["valid_sample_count"] == 20
    assert "removed_status_not_false" in actual["reasons"]


_BAD_ABI_WORDS = [
    (2, 1 << 160, "sqrt-uint160-overflow"),
    (2, Q96 | (1 << 255), "sqrt-high-padding"),
    (3, 1 << 128, "liquidity-uint128-overflow"),
    (3, 10**18 | (1 << 255), "liquidity-high-padding"),
    (4, 1 << 23, "tick-int24-positive-overflow"),
    (4, -(1 << 23) - 1, "tick-int24-negative-overflow"),
    (4, (1 << 24) - 1, "tick-negative-missing-sign-padding"),
    (4, (1 << 256) - (1 << 24) + 1, "tick-positive-dirty-sign-padding"),
    (2, 0, "sqrt-zero"),
    (4, 887273, "tick-outside-v3-upper-bound"),
    (4, -887273, "tick-outside-v3-lower-bound"),
]


@pytest.mark.parametrize("topic,index,value", [
    pytest.param(topic, index, value, id=f"{name}-{kind}")
    for topic, name in ((T_SWAP_UNI, "uni"), (T_SWAP_PCS, "pcs"))
    for index, value, kind in _BAD_ABI_WORDS
] + [
    pytest.param(T_SWAP_PCS, 5, 1 << 128, id="pcs-fee0-uint128-overflow"),
    pytest.param(T_SWAP_PCS, 6, (1 << 255) | 3, id="pcs-fee1-high-padding"),
])
def test_r2_one_full_length_but_invalid_abi_body_invalidates_the_whole_pool(topic, index, value):
    logs = samples()
    for i, log in enumerate(logs):
        log["topics"] = [topic]
        log["data"] = data(100 if i % 2 == 0 else -100, -200 if i % 2 == 0 else 200, topic)
    assert build(logs=logs)["rows"][0]["wash_score"] == 1
    bad = {**logs[0], "data": replace_word(logs[0]["data"], index, value)}
    logs.append(bad)
    payload = build(logs=logs)
    actual = payload["rows"][0]
    assert actual["wash_score"] is None and payload["top_wash"] == []
    assert actual["metrics"]["sample_count"] == 21 and actual["metrics"]["valid_sample_count"] == 20
    assert "invalid_swap_log" in actual["reasons"]


def test_r2_canonical_signed_tick_and_uint128_edges_remain_valid_before_rejecting_bad_padding():
    for topic in (T_SWAP_UNI, T_SWAP_PCS):
        for tick in (-887272, -1, 0, 887272):
            logs = samples()
            for i, log in enumerate(logs):
                encoded = data(100 if i % 2 == 0 else -100, -200 if i % 2 == 0 else 200, topic)
                encoded = replace_word(replace_word(encoded, 3, (1 << 128) - 1), 4, tick)
                if topic == T_SWAP_PCS:
                    encoded = replace_word(replace_word(encoded, 5, (1 << 128) - 1), 6, 0)
                log.update(topics=[topic], data=encoded)
            assert build(logs=logs)["rows"][0]["wash_score"] == 1
            logs.append({**logs[0], "data": replace_word(logs[0]["data"], 3, 1 << 128)})
            assert build(logs=logs)["rows"][0]["wash_score"] is None
