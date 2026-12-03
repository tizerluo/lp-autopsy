"""FLASH: integer allocation, activation boundary, and the paper ledger path."""
from copy import deepcopy
from dataclasses import asdict, replace

import pytest
import yaml

from lpbot.accounting import PoolReplayer
from lpbot.accounting.replay import FlashEvent, ReplayRecord
from lpbot.paper import BookKey, PaperEngine
from lpbot.v3math import Q128, get_sqrt_ratio_at_tick, mul_div, protocol_fee_cut

from test_c100_mint_exit_cap import AT, E18, POOL, T0, StaticSource, engine, iso


def master_flash(self, ev):
    """Frozen d500f86 implementation, for value-by-value legacy comparisons."""
    for z, paid in ((True, ev.paid0), (False, ev.paid1)):
        if paid > 0 and self.liquidity > 0:
            growth = mul_div(paid - protocol_fee_cut(self.meta.dex, paid, self.fee_protocol, z), Q128, self.liquidity)
            if z:
                self.fee_growth_global0_x128 = (self.fee_growth_global0_x128 + growth) & ((1 << 256) - 1)
            else:
                self.fee_growth_global1_x128 = (self.fee_growth_global1_x128 + growth) & ((1 << 256) - 1)
    return ReplayRecord("flash", ev.block, ev.log_index)


def replayer(*, since=AT, liquidity=1000, dex="uni_v3", protocol=0, tick=0):
    src = StaticSource(10000, 30000, 1)
    meta = replace(src.pool, dex=dex)
    snap = replace(src.snap, state=replace(src.snap.state, liquidity=liquidity, fee_protocol=protocol,
                                          tick=tick, sqrt_price_x96=get_sqrt_ratio_at_tick(tick)))
    return PoolReplayer(meta, snap, flash_fees_since=since)


def event(*, ts=AT, block=2, paid0=10003, paid1=7009):
    # Principal borrowed is deliberately unrelated to paid fees.
    return FlashEvent(block, 0, "0xflash", 10**30, 10**29, paid0, paid1, ts)


@pytest.mark.parametrize("tick,expected", [(-11, False), (-10, True), (0, True), (10, False), (11, False)])
def test_flash_range_is_lower_inclusive_upper_exclusive(tick, expected):
    rp = replayer(tick=tick)
    rp.add_virtual("v", -10, 10, 317)
    rec = rp.apply(event())
    fees = (10003 * 317 // 1317, 7009 * 317 // 1317) if expected else (0, 0)
    assert rec.virtual_fees == {"v": fees}
    assert rp.virtual_fees("v") == fees
    assert rp.remove_virtual("v") == fees


@pytest.mark.parametrize("dex,protocol,lp0,lp1", [
    ("uni_v3", 4 | (5 << 4), 10003 - 10003 // 4, 7009 - 7009 // 5),
    ("pcs_v3", 2500 | (4000 << 16), 10003 - 10003 * 2500 // 10000, 7009 - 7009 * 4000 // 10000),
])
def test_protocol_share_is_removed_per_token_and_positions_are_independent(dex, protocol, lp0, lp1):
    rp = replayer(dex=dex, protocol=protocol)
    for pid, size in (("a", 317), ("b", 503)):
        rp.add_virtual(pid, -10, 10, size)
    rec = rp.apply(event())
    for pid, size in (("a", 317), ("b", 503)):
        assert rec.virtual_fees[pid] == (lp0 * size // (1000 + size), lp1 * size // (1000 + size))
    assert rp.fee_growth_global0_x128 == lp0 * Q128 // 1000
    assert rp.fee_growth_global1_x128 == lp1 * Q128 // 1000


@pytest.mark.parametrize("paid0,paid1", [(0, 0), (0, 7009), (10003, 0), (1, 1)])
def test_zero_and_single_sided_payments_round_down(paid0, paid1):
    rp = replayer()
    rp.add_virtual("v", -10, 10, 317)
    assert rp.apply(event(paid0=paid0, paid1=paid1)).virtual_fees["v"] == (
        paid0 * 317 // 1317, paid1 * 317 // 1317)


def test_zero_pool_liquidity_pays_neither_virtual_nor_global_growth():
    rp = replayer(liquidity=0)
    rp.add_virtual("v", -10, 10, 317)
    assert rp.apply(event()).virtual_fees == {"v": (0, 0)}
    assert rp.remove_virtual("v") == (0, 0)
    assert rp.fee_growth_global0_x128 == rp.fee_growth_global1_x128 == 0


@pytest.mark.parametrize("since,ts", [(None, AT), (AT + 1, AT), (AT, None)])
def test_disabled_flash_matches_master_every_value_and_remove(since, ts):
    actual = replayer(since=since)
    actual.add_virtual("v", -10, 10, 317)
    actual._virtual["v"].fees0, actual._virtual["v"].fees1 = 91, 72
    legacy = deepcopy(actual)
    legacy._apply_flash = master_flash.__get__(legacy)
    assert actual.apply(event(ts=ts)) == legacy.apply(event(ts=ts))
    for name in ("state", "last_key", "ticks", "_virtual"):
        a, b = getattr(actual, name), getattr(legacy, name)
        assert (vars(a) if name == "ticks" else a) == (vars(b) if name == "ticks" else b)
    assert actual.remove_virtual("v") == legacy.remove_virtual("v") == (91, 72)


def paper(tmp_path, since):
    seed, _, _ = engine(tmp_path, state="pending", since=None)
    cfg = seed.cfg_dir
    strategy = yaml.safe_load((cfg / "strategy.yaml").read_text())
    strategy["accounting"] = {"flash_fees_since": None if since is None else iso(since)}
    (cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy))
    eng = PaperEngine(cfg, seed.source, scales={"k1000": 1000}, arms=["primary"],
                      sigma_fallback={POOL: 0.01}, apply_static_caps=False)
    book = eng.ledger.books[BookKey("main", POOL, "primary", "k1000")]
    ctx = eng.ctx[POOL]
    eng.ledger.open_initial(book, ctx, T0, -100, 100, *eng.u_pair(POOL, T0))
    return eng, book, ctx


@pytest.mark.parametrize("since,enabled", [(None, False), (AT + 1, False), (AT, True), (AT - 1, True)])
def test_engine_activation_accrues_both_tokens_in_usd_without_swap_samples(tmp_path, since, enabled):
    eng, book, ctx = paper(tmp_path, since)
    assert ctx.rp.flash_fees_since == since
    size, pool_l = book.position.liquidity, ctx.rp.liquidity
    eng.u_pair = lambda pool, ts: (2 / E18, 3 / E18)  # distinguish token valuation, as for swaps
    eng._apply_event(POOL, event(paid0=13 * E18, paid1=7 * E18))
    f0, f1 = (13 * E18 * size // (pool_l + size), 7 * E18 * size // (pool_l + size)) if enabled else (0, 0)
    assert (book.fees_raw0, book.fees_raw1) == (f0, f1)
    assert (book.pos_fee0, book.pos_fee1) == ctx.rp.virtual_fees(book.pos_id) == (f0, f1)
    assert (book.position.fees0, book.position.fees1) == (f0, f1)
    assert book.fees_usd == f0 * 2 / E18 + f1 * 3 / E18
    assert eng.swap_log[POOL] == []
    assert eng.swap_series(POOL, T0, AT) == []
    # Removal must not pay the same event twice or change lifetime fees.
    before = book.fees_raw0, book.fees_raw1, book.fees_usd
    eng.ledger.exit(book, ctx, AT + 1, *eng.u_pair(POOL, AT + 1), trigger="test")
    assert (book.fees_raw0, book.fees_raw1, book.fees_usd) == before


def test_since_boundary_preserves_entire_legacy_engine_until_activation(tmp_path):
    actual, book, ctx = paper(tmp_path / "actual", AT)
    legacy, old_book, old_ctx = paper(tmp_path / "legacy", None)
    old_ctx.rp._apply_flash = master_flash.__get__(old_ctx.rp)
    for eng in (actual, legacy):
        eng._apply_event(POOL, event(ts=AT - 1, block=2))
    assert actual.fingerprint() == legacy.fingerprint()
    assert actual.swap_log == legacy.swap_log
    assert asdict(book) == asdict(old_book)
    assert ctx.rp._virtual == old_ctx.rp._virtual
    for eng in (actual, legacy):
        eng._apply_event(POOL, event(ts=AT, block=3, paid0=E18, paid1=E18))
    assert book.fees_usd > old_book.fees_usd == 0
    assert actual.fingerprint() != legacy.fingerprint()
    assert actual.swap_log == legacy.swap_log


def test_no_timestamp_never_enables_and_new_contexts_inherit_since(tmp_path):
    eng, _, ctx = paper(tmp_path, AT)
    new = eng._pool_ctx(POOL, ctx.meta, eng.source.initial_snapshot(POOL))
    assert new.rp.flash_fees_since == AT
    new.rp.add_virtual("v", -100, 100, 1000)
    assert new.rp.apply(event(ts=None)).virtual_fees == {}
    assert new.rp.remove_virtual("v") == (0, 0)
