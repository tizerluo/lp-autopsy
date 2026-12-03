"""WP3 tests: store, pollers (idempotency, gaps, reorgs), block_ts, USD pricing. Offline, fixture-driven."""
from __future__ import annotations

import copy
import random

import pytest
from eth_abi import decode, encode

from lpbot import config, fixtures_io
from lpbot.chain import abi
from lpbot.chain.rpc import Rpc, RpcError
from lpbot.feeds import EventPoller, PricingError, StatePoller, Store, UsdPricer, hourly_log_prices
from lpbot.types import BurnEvent, MintEvent, PoolState, SwapEvent

BSC_BUSY = "0x47bc06722295ac316a569eef87ac32faa455f441"      # QQQB/WBNB, 10 logs
BSC_FXION = "0x8768c8969e177575e37435b8295afa2dfb231c86"     # USDT/FXIon
RH_BUSY = "0x69bfaf19c9f377bb306a89aed9f6b07e2c1a8d9a"       # WETH/USDG, 129 logs
RH_STOCK = "0xc3c9f0171490ef0f4536fe493f3b0ebb5ee0cb5e"      # WETH/SPCX, 52 logs


# ----------------------------------------------------------------------------- fake chain
class FakeRpc:
    """Serves recorded logs/checkpoints for ONE chain with a settable head (read-only, offline)."""

    def __init__(self, run, chain: str, pools: list[str]):
        self.chain = chain
        self.logs = {p: copy.deepcopy(fixtures_io.raw_logs(run, chain, p)) for p in pools}
        self.cps = {p: fixtures_io.checkpoints(run, chain, p) for p in pools}
        self.head_value = 0
        self.cp_index = 0
        self.log_calls = 0

    def head(self) -> int:
        return self.head_value

    def get_logs(self, frm: int, to: int, address, topics=None, **_):
        self.log_calls += 1
        addrs = [address] if isinstance(address, str) else address
        return [copy.deepcopy(lg) for a in addrs for lg in self.logs[a.lower()]
                if frm <= int(lg["blockNumber"], 16) <= to]

    def eth_call(self, to: str, data: str, block="latest") -> str:
        assert to == abi.MULTICALL3 and data.startswith(abi.SEL["aggregate3"])
        (calls,) = decode(["(address,bool,bytes)[]"], bytes.fromhex(data[10:]))
        out = []
        for target, _allow, cd in calls:
            sel = "0x" + cd[:4].hex()
            target = target.lower()
            if target == abi.MULTICALL3:
                cp = next(iter(self.cps.values()))[self.cp_index]
                v = cp.block if sel == abi.SEL["getBlockNumber"] else cp.ts
                out.append((True, encode(["uint256"], [v])))
                continue
            st = self.cps[target][self.cp_index]
            if sel == abi.SEL["slot0"]:
                ret = encode(["uint160", "int24", "uint16", "uint16", "uint16", "uint256", "bool"],
                             [st.sqrt_price_x96, st.tick, 0, 0, 0, st.fee_protocol, True])
            elif sel == abi.SEL["liquidity"]:
                ret = encode(["uint256"], [st.liquidity])
            elif sel == abi.SEL["feeGrowthGlobal0X128"]:
                ret = encode(["uint256"], [st.fee_growth_global0_x128])
            elif sel == abi.SEL["feeGrowthGlobal1X128"]:
                ret = encode(["uint256"], [st.fee_growth_global1_x128])
            else:
                raise AssertionError(sel)
            out.append((True, ret))
        return "0x" + encode(["(bool,bytes)[]"], [out]).hex()

    def reorg(self, pool: str, from_block: int, drop_one: bool = True) -> None:
        """New block hashes from `from_block` on; mutate content of the last log; optionally drop another log."""
        logs = self.logs[pool]
        tail = [lg for lg in logs if int(lg["blockNumber"], 16) >= from_block]
        assert len(tail) >= 3
        for lg in tail:
            lg["blockHash"] = "0x" + format(int(lg["blockHash"], 16) ^ 0xABCDEF, "064x")
        last = tail[-1]
        last["transactionHash"] = "0x" + format(int(last["transactionHash"], 16) ^ 0xFF, "064x")
        if drop_one:
            logs.remove(tail[0])


def _run_all(store, poller, rpc, heads):
    total = 0
    for h in heads:
        rpc.head_value = h
        total += poller.step()
    return total


def _blocks(rpc, pool):
    return sorted({int(lg["blockNumber"], 16) for lg in rpc.logs[pool]})


@pytest.fixture(scope="module")
def run(smoke_run):
    return smoke_run


@pytest.fixture(scope="module")
def chains_cfg():
    return config.load("chains")


# ----------------------------------------------------------------------------- ingestion
@pytest.mark.parametrize("chain,pool", [("bsc", BSC_BUSY), ("robinhood", RH_BUSY)])
def test_idempotent_and_gap_free_irregular_head(run, chain, pool):
    rpc = FakeRpc(run, chain, [pool])
    bl = _blocks(rpc, pool)
    first, last = bl[0], bl[-1]
    store = Store(":memory:")
    poller = EventPoller(rpc, store, chain, [pool], reorg_depth=8, initial_lookback=last - first + 1000, max_span=37)
    rng = random.Random(7)
    heads, h = [], first - 5
    while h < last + 20:
        h += rng.choice([1, 1, 2, 7, 40, 3, 150])
        heads.append(min(h, last + 20))
    new = _run_all(store, poller, rpc, heads)
    all_logs = rpc.logs[pool]
    assert store.count_logs(chain, pool) == len(all_logs) == new
    assert {(int(lg["blockNumber"], 16), int(lg["logIndex"], 16)) for lg in all_logs} == \
           {(b, i) for b, i, _ in store.log_keys(chain, pool, 0)}
    assert store.cursor(chain, pool) == last + 20
    # idempotency: same head again, and overlapping re-scan from a fresh poller with a deeper window
    assert poller.step() == 0 and poller.step() == 0
    p2 = EventPoller(rpc, store, chain, [pool], reorg_depth=10_000)
    assert p2.step() == 0
    assert store.insert_logs(chain, pool, all_logs) == 0
    assert poller.reorgs == []


def test_first_run_starts_at_head_minus_lookback(run):
    rpc = FakeRpc(run, "robinhood", [RH_BUSY])
    last = _blocks(rpc, RH_BUSY)[-1]
    rpc.head_value = last
    store = Store(":memory:")
    assert EventPoller(rpc, store, "robinhood", [RH_BUSY], initial_lookback=0).step() == \
        len([lg for lg in rpc.logs[RH_BUSY] if int(lg["blockNumber"], 16) == last])


@pytest.mark.parametrize("chain,pool", [("bsc", BSC_BUSY), ("robinhood", RH_BUSY), ("robinhood", RH_STOCK)])
def test_reorg_replaces_tail_only_new_version_remains(run, chain, pool):
    rpc = FakeRpc(run, chain, [pool])
    bl = _blocks(rpc, pool)
    last = bl[-1]
    store = Store(":memory:")
    poller = EventPoller(rpc, store, chain, [pool], reorg_depth=100_000, initial_lookback=10 ** 6)
    rpc.head_value = last
    poller.step()
    old = {(b, i): h for b, i, h in store.log_keys(chain, pool, 0)}
    from_block = bl[-3]                        # reorg touches the last 3 distinct log blocks
    rpc.reorg(pool, from_block)
    rpc.head_value = last + 3
    poller.step()
    assert poller.reorgs and poller.reorgs[-1][1] == from_block
    stored = {(b, i): h for b, i, h in store.log_keys(chain, pool, 0)}
    truth = {(int(lg["blockNumber"], 16), int(lg["logIndex"], 16)): lg["blockHash"].lower() for lg in rpc.logs[pool]}
    assert stored == truth                     # nothing stale, nothing missing
    assert any(old.get(k) != v for k, v in stored.items() if k[0] >= from_block)
    assert all(old[k] == v for k, v in stored.items() if k[0] < from_block)
    raw = {(int(lg["blockNumber"], 16), int(lg["logIndex"], 16)): lg for lg in store.raw_logs(chain, pool)}
    assert all(raw[k]["transactionHash"] == lg["transactionHash"] for k, lg in
               {(int(x["blockNumber"], 16), int(x["logIndex"], 16)): x for x in rpc.logs[pool]}.items())
    # stable afterwards
    assert poller.step() == 0


def test_reorg_head_goes_backwards_removes_future_logs(run):
    rpc = FakeRpc(run, "robinhood", [RH_BUSY])
    bl = _blocks(rpc, RH_BUSY)
    store = Store(":memory:")
    poller = EventPoller(rpc, store, "robinhood", [RH_BUSY], reorg_depth=64, initial_lookback=10 ** 6)
    rpc.head_value = bl[-1]
    poller.step()
    cut = bl[-2]
    rpc.logs[RH_BUSY] = [lg for lg in rpc.logs[RH_BUSY] if int(lg["blockNumber"], 16) < cut]
    rpc.head_value = cut
    poller.step()
    assert max(b for b, _, _ in store.log_keys("robinhood", RH_BUSY, 0)) < cut
    assert store.count_logs("robinhood", RH_BUSY) == len(rpc.logs[RH_BUSY])


def test_failed_fetch_leaves_cursor_unchanged(run):
    rpc = FakeRpc(run, "bsc", [BSC_BUSY])
    store = Store(":memory:")
    poller = EventPoller(rpc, store, "bsc", [BSC_BUSY], initial_lookback=10 ** 6)
    rpc.head_value = _blocks(rpc, BSC_BUSY)[-1]
    rpc.get_logs = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        poller.step()
    assert store.cursor("bsc", BSC_BUSY) is None and store.count_logs("bsc", BSC_BUSY) == 0


# ----------------------------------------------------------------------------- states / timestamps
def test_state_roundtrip_bigints(run):
    store = Store(":memory:")
    cps = fixtures_io.checkpoints(run, "bsc", BSC_FXION)
    for c in cps:
        store.insert_state("bsc", BSC_FXION, c)
        store.insert_state("bsc", BSC_FXION, c)          # idempotent
    got = store.states("bsc", BSC_FXION)
    assert got == cps and any(c.fee_growth_global0_x128 > 2 ** 64 for c in cps)
    assert all(isinstance(g.sqrt_price_x96, int) and isinstance(g.liquidity, int) for g in got)
    mid = cps[3].ts
    assert store.states("bsc", BSC_FXION, mid, mid) == [cps[3]]
    assert store.states("bsc", BSC_FXION, cps[1].ts, cps[-2].ts) == cps[1:-1]
    assert store.state_at("bsc", BSC_FXION, mid + 1) == cps[3]
    assert store.state_at("bsc", BSC_FXION, cps[0].ts - 1) is None
    assert store.state_at("bsc", BSC_FXION, cps[0].ts - 1, fallback_after=True) == cps[0]


def test_state_poller_via_multicall_fake(run):
    pools = [BSC_FXION, BSC_BUSY]
    rpc = FakeRpc(run, "bsc", pools)
    store = Store(":memory:")
    sp = StatePoller(rpc, store, "bsc", pools)
    for i in (0, 2, 5):
        rpc.cp_index = i
        res = sp.step()
        assert res == [rpc.cps[p][i] for p in pools]
    for p in pools:
        assert store.states("bsc", p) == [rpc.cps[p][i] for i in (0, 2, 5)]


def test_cursor_roundtrip_and_file_db(tmp_path):
    s = Store(tmp_path / "x.db")
    assert s.cursor("bsc", "0xAB") is None
    s.set_cursor("bsc", "0xAB", 5)
    s.set_cursor("bsc", "0xab", 9)
    assert s.cursor("bsc", "0xab") == 9
    assert s.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    for t in ("decisions", "positions", "ledger", "kill_log", "weekly"):
        s.db.execute(f"SELECT * FROM {t}")


def test_block_ts_exact_and_holdout_interpolation(run):
    cps = fixtures_io.checkpoints(run, "bsc", BSC_FXION)
    pairs = sorted({(c.block, c.ts) for c in cps})
    assert len(pairs) >= 6
    for hold in range(1, len(pairs) - 1):
        store = Store(":memory:")
        for b, t in pairs:
            if (b, t) != pairs[hold]:
                store.insert_state("bsc", BSC_FXION, PoolState(b, t, 1, 0, 1, 0, 0, 0))
        b, t = pairs[hold]
        assert isinstance(store.block_ts("bsc", b), int)
        assert abs(store.block_ts("bsc", b) - t) <= 2
    store = Store(":memory:")
    for b, t in pairs:
        store.insert_state("bsc", BSC_FXION, PoolState(b, t, 1, 0, 1, 0, 0, 0))
    assert all(store.block_ts("bsc", b) == t for b, t in pairs)
    # extrapolation uses the typical block time (sane: BSC well under 2 s/block)
    b_last, t_last = pairs[-1]
    assert 0 < store.block_ts("bsc", b_last + 1000) - t_last < 1500
    assert 0 < pairs[0][1] - store.block_ts("bsc", pairs[0][0] - 1000) < 1500
    mid = (pairs[2][0] + pairs[3][0]) // 2
    assert abs(store.block_at_ts("bsc", store.block_ts("bsc", mid)) - mid) <= 1
    with pytest.raises(LookupError):
        Store(":memory:").block_ts("bsc", 1)


def test_block_ts_vs_recorded_log_timestamps(run):
    """Cross-check interpolation against blockTimestamp present in some recorded raw logs (hold all those blocks out)."""
    cps = fixtures_io.checkpoints(run, "bsc", BSC_FXION)
    store = Store(":memory:")
    pairs = sorted({(c.block, c.ts) for c in cps})
    for b, t in pairs:
        store.insert_state("bsc", BSC_FXION, PoolState(b, t, 1, 0, 1, 0, 0, 0))
    checked = 0
    for p in (BSC_BUSY, BSC_FXION, "0x36696169c63e42cd08ce11f5deebbcebae652050"):
        for lg in fixtures_io.raw_logs(run, "bsc", p):
            if lg.get("blockTimestamp"):
                assert abs(store.block_ts("bsc", int(lg["blockNumber"], 16)) - int(lg["blockTimestamp"], 16)) <= 2
                checked += 1
    assert checked >= 5


def test_events_typed_with_ts(run):
    chain, pool = "robinhood", RH_BUSY
    store = Store(":memory:")
    store.insert_logs(chain, pool, fixtures_io.raw_logs(run, chain, pool))
    evs0 = store.events(chain, pool)
    assert evs0 and all(e.ts is None for e in evs0)
    for c in fixtures_io.checkpoints(run, chain, pool):
        store.insert_state(chain, pool, c)
    evs = store.events(chain, pool)
    ref = fixtures_io.events(run, chain, pool)
    assert len(evs) == len(ref) > 0
    assert all(isinstance(e, (SwapEvent, MintEvent, BurnEvent)) for e in evs)
    assert all(isinstance(e.ts, int) for e in evs)
    assert [(e.block, e.log_index) for e in evs] == sorted((e.block, e.log_index) for e in evs)
    from dataclasses import replace
    assert [replace(e, ts=None) for e in evs] == ref
    ts = [e.ts for e in evs]
    assert ts == sorted(ts)
    blk = evs[len(evs) // 2].block
    assert all(e.block == blk for e in store.events(chain, pool, blk, blk))
    swaps = store.events(chain, pool, kinds=("swap",))
    assert swaps and all(isinstance(e, SwapEvent) for e in swaps)


# ----------------------------------------------------------------------------- pricing
@pytest.fixture(scope="module")
def priced(run, chains_cfg):
    ms = fixtures_io.metas(run)
    store = Store(":memory:")
    for key, m in ms.items():
        for c in fixtures_io.checkpoints(run, m.chain, m.address):
            store.insert_state(m.chain, m.address, c)
    ts = {ch: max(c.ts for m in ms.values() if m.chain == ch
                  for c in fixtures_io.checkpoints(run, m.chain, m.address)) for ch in ("bsc", "robinhood")}
    return UsdPricer(store, chains_cfg, ms), ts, ms


def test_usd_native_and_stables(priced, chains_cfg):
    pr, ts, _ = priced
    assert pr.usd("bsc", chains_cfg["bsc"]["stables"][0], ts["bsc"]) == 1.0
    assert pr.usd("robinhood", chains_cfg["robinhood"]["stables"][0].upper().replace("0X", "0x"), ts["robinhood"]) == 1.0
    wbnb = pr.usd("bsc", chains_cfg["bsc"]["wrapped_native"], ts["bsc"])
    weth = pr.usd("robinhood", chains_cfg["robinhood"]["wrapped_native"], ts["robinhood"])
    assert 200 < wbnb < 3000, wbnb
    assert 1000 < weth < 10000, weth
    # time-awareness: earlier ts uses an earlier state (prices exist and stay close within minutes)
    assert abs(pr.usd("bsc", chains_cfg["bsc"]["wrapped_native"], ts["bsc"] - 120) / wbnb - 1) < 0.05


def test_usd_other_tokens(priced):
    pr, ts, ms = priced
    fx = [m.token1.address for m in ms.values() if m.token1.symbol == "FXIon"][0]
    p = pr.usd("bsc", fx, ts["bsc"])
    assert 30 < p < 40, p
    # FXIon also trades vs WBNB: the WBNB path must agree with the stable path within a few %
    other = ms[f"bsc:{'0x02eda8dbc97a0c9adfbbfab589430d76a7c7f5b6'}"]
    wbnb = pr.usd("bsc", other.token1.address, ts["bsc"])
    via_wbnb = pr.pool_price("bsc", other.address, ts["bsc"], fx) * wbnb
    assert abs(via_wbnb / p - 1) < 0.1
    # robinhood: stable-paired (GOOGL/USDG, 6-dec stable) and native-paired (CASHCAT/WETH)
    googl = [m.token0.address for m in ms.values() if m.token0.symbol == "GOOGL"][0]
    assert 50 < pr.usd("robinhood", googl, ts["robinhood"]) < 2000
    cashcat = [m.token0.address for m in ms.values() if m.token0.symbol == "CASHCAT"][0]
    assert pr.usd("robinhood", cashcat, ts["robinhood"]) > 0
    spcx = [m.token1.address for m in ms.values() if m.token1.symbol == "SPCX"][0]
    assert pr.usd("robinhood", spcx, ts["robinhood"]) > 0


def test_usd_no_path_raises(priced):
    pr, ts, _ = priced
    with pytest.raises(PricingError, match="no price path"):
        pr.usd("bsc", "0x" + "12" * 20, ts["bsc"])
    empty = UsdPricer(Store(":memory:"), pr.cfg, pr.metas)
    with pytest.raises(PricingError):
        empty.usd("bsc", pr.cfg["bsc"]["wrapped_native"], 1)


# ----------------------------------------------------------------------------- hourly prices
def _swap_log(block, li, sqrt_price, pool="0xpool"):
    data = encode(["int256", "int256", "uint160", "uint128", "int24"], [1, -1, sqrt_price, 1000, 0])
    return {"address": pool, "topics": [abi.T_SWAP_UNI, "0x" + "0" * 64, "0x" + "0" * 64], "data": "0x" + data.hex(),
            "blockNumber": hex(block), "logIndex": hex(li), "transactionHash": "0x" + "ab" * 32,
            "blockHash": "0x" + format(block, "064x"), "removed": False}


def test_hourly_log_prices_last_swap_and_forward_fill():
    import math
    chain, pool = "bsc", "0xpool"
    base = 1_790_000_400 // 3600 * 3600
    store = Store(":memory:")
    # 1 block/s, block 1000 at `base`
    for b in (1000, 1000 + 8 * 3600):
        store.insert_state(chain, pool, PoolState(b, base + (b - 1000), 2 ** 96, 0, 1, 0, 0, 0))
    q = lambda price: int(math.sqrt(price) * 2 ** 96)
    # hour 0: two swaps (last wins); hour 1: none; hour 2: one swap; hour 3..: none
    store.insert_logs(chain, pool, [_swap_log(1100, 0, q(1.5)), _swap_log(1200, 3, q(2.0)),
                                    _swap_log(1000 + 2 * 3600 + 5, 0, q(3.0))])
    out = hourly_log_prices(store, chain, pool, base, base + 4 * 3600 + 10)
    assert [h for h, _ in out] == [base + k * 3600 for k in range(5)]
    got = [math.exp(v) for _, v in out]
    assert got == pytest.approx([2.0, 2.0, 3.0, 3.0, 3.0], rel=1e-6)
    # earlier t0: hours before any observation are omitted; carry-in used when window starts later
    out2 = hourly_log_prices(store, chain, pool, base + 3600, base + 3 * 3600)
    assert [round(math.exp(v), 6) for _, v in out2] == pytest.approx([2.0, 3.0, 3.0], rel=1e-6)
    out3 = hourly_log_prices(store, chain, pool, base - 2 * 3600, base)
    assert out3[0][0] >= base - 2 * 3600 and out3[-1][0] == base and math.exp(out3[-1][1]) == pytest.approx(2.0, rel=1e-6)


def test_hourly_log_prices_on_fixture(run):
    chain, pool = "bsc", BSC_BUSY
    store = Store(":memory:")
    store.insert_logs(chain, pool, fixtures_io.raw_logs(run, chain, pool))
    for c in fixtures_io.checkpoints(run, chain, pool):
        store.insert_state(chain, pool, c)
    cps = store.states(chain, pool)
    swaps = store.events(chain, pool, kinds=("swap",))
    t0, t1 = cps[0].ts, cps[-1].ts + 2 * 3600
    out = hourly_log_prices(store, chain, pool, t0, t1)
    assert len(out) == t1 // 3600 - t0 // 3600 + 1
    assert out[-1][1] == out[-2][1]                              # forward fill
    from lpbot.feeds import log_price
    assert out[0][1] == pytest.approx(log_price(cps[-1].sqrt_price_x96 if cps[-1].ts // 3600 == t0 // 3600 else
                                                swaps[-1].sqrt_price_x96), abs=1e-9)


# ----------------------------------------------------------------------------- online (skipped by default)
@pytest.mark.online
def test_online_pollers_read_only_bsc():
    chain, pool = "bsc", "0x36696169c63e42cd08ce11f5deebbcebae652050"
    rpc = Rpc(chain, use_hyperrpc=False)
    store = Store(":memory:")
    st = StatePoller(rpc, store, chain, [pool]).step()
    ep = EventPoller(rpc, store, chain, [pool], initial_lookback=200, max_span=100)
    try:
        n = ep.step()
    except RpcError as e:     # measured 2026-10-15: bsc-dataseed rejects every address-filtered eth_getLogs
        assert "limit exceeded" in str(e)
        import dataclasses
        rpc.cfg = dataclasses.replace(rpc.cfg, public_rpc="https://bsc-rpc.publicnode.com")   # public, read-only
        n = ep.step()
    assert n >= 0 and store.cursor(chain, pool) is not None
    assert len(st) == 1 and st[0].sqrt_price_x96 > 0
    assert ep.step() >= 0
    assert store.block_ts(chain, st[0].block) == st[0].ts
