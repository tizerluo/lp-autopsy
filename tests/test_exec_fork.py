"""End-to-end send path on a LOCAL anvil fork of BSC (no real money, nothing leaves this machine):
a throwaway encrypted-file wallet is funded on the fork, then the full $10 round trip (open A -> collect -> exit A ->
open B on a different pool) runs through Sender: per-tx preflight, exact approvals, caps, audit, zero residual.

Opt-in (network + anvil): LPBOT_FORK_TESTS=1 [LPBOT_FORK_BSC=<rpc url>] [LPBOT_FORK_BLOCK=<n>] uv run pytest tests/test_exec_fork.py -s
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time

import pytest

from lpbot import config
from lpbot.chain import snapshot, storage_slots
from lpbot.exec import keystore as KS
from lpbot.exec.preflight import _find_balance_layout
from lpbot.exec.pricing import OnchainUsd
from lpbot.exec.roundtrip import RoundTrip, allowance, balance, position
from lpbot.exec.sender import Caps, CapExceeded, SendGuard, Sender, UrlRpc

pytestmark = pytest.mark.skipif(os.environ.get("LPBOT_FORK_TESTS") != "1" or not shutil.which("anvil"),
                                reason="opt-in: LPBOT_FORK_TESTS=1 and anvil installed")

POOL_A = "0x36696169c63e42cd08ce11f5deebbcebae652050"     # USDT/WBNB 0.05 % (PCS v3, the chain's USD ref pool)
POOL_B = "0x172fcd41e0913e95784454622d1c3724f546f849"     # USDT/WBNB 0.01 % (PCS v3)
USDT = "0x55d398326f99059ff775485246999027b3197955"
WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"


def _port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def fork():
    port = _port()
    url = os.environ.get("LPBOT_FORK_BSC", "https://bsc-rpc.publicnode.com")
    pin = os.environ.get("LPBOT_FORK_BLOCK")      # optional archive block pin for fork replay
    proc = subprocess.Popen(["anvil", "--fork-url", url, "--port", str(port), "--accounts", "1", "--silent",
                             *(["--fork-block-number", pin] if pin else [])],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rpc = UrlRpc("bsc", f"http://127.0.0.1:{port}")
    for _ in range(60):
        try:
            rpc.call("eth_chainId", [])
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    yield rpc
    proc.terminate()
    proc.wait(10)


def _fund(rpc, wallet: str, usdt: int, bnb_wei: int) -> None:
    rpc.call("anvil_setBalance", [wallet, hex(bnb_wei)])
    lay = _find_balance_layout(rpc, USDT)
    slot = storage_slots.balance_slot(lay, wallet)
    rpc.call("anvil_setStorageAt", [USDT, hex(slot), "0x" + hex(usdt)[2:].rjust(64, "0")])


def test_fork_round_trip_rotation_end_to_end(fork, tmp_path):
    rpc = fork
    chains = config.load("chains")
    rec = KS.create_wallet(tmp_path / "state" / "wallet.json", "lpbot-forktest", "encfile", tmp_path / "secrets")
    _fund(rpc, rec.address, 50 * 10 ** 18, 10 ** 17)
    assert balance(rpc, USDT, rec.address) == 50 * 10 ** 18
    ma, mb = (snapshot.pool_meta(rpc, "pcs_v3", p) for p in (POOL_A, POOL_B))
    usd = OnchainUsd(rpc, chains, [ma, mb])
    assert 100 < usd("bsc", WBNB) * 1e18 < 10_000
    guard = SendGuard(tmp_path / "exec", Caps())
    sender = Sender(rpc, "bsc", KS.load_key(rec), guard, usd, armed=True, poll_s=0.2)
    rt = RoundTrip(sender, rpc, chains, usd, width_pct=0.02, slippage_bps=50)
    res = rt.run(ma, mb, 10.0)

    recs = guard.records()
    bc = [r for r in recs if r["event"] == "broadcast"]
    mined = [r for r in recs if r["event"] == "mined"]
    assert bc and len(bc) == len(mined) and all(r["status"] == 1 for r in mined)
    assert {r["tx_hash"] for r in bc} == {r["tx_hash"] for r in mined} == set(res["tx_hashes"]) | {
        r["tx_hash"] for r in mined if r["tx_hash"] not in res["tx_hashes"]}
    kinds = [r["kind"] for r in bc]
    assert {"swap", "mint", "collect", "decrease", "burn", "approve"} <= set(kinds)
    assert not guard.paused()
    # zero residual allowance (owner hard rule) to both spenders, both tokens
    for t in (USDT, WBNB):
        for sp in (chains["bsc"]["npm"], chains["bsc"]["router"]):
            assert allowance(rpc, t, rec.address, sp) == 0
    # A was rotated out (burned), B holds the money
    with pytest.raises(Exception):
        position(rpc, chains, ma, res["a"].token_id)
    pb = position(rpc, chains, mb, res["b"].token_id)
    assert pb.liquidity > 0 and res["b"].token_id != res["a"].token_id
    # caps were respected and the ledger matches the audit
    assert 10 < guard.spent_today() < guard.caps.per_day_usd
    assert all(r["spend_usd"] <= guard.caps.per_tx_usd for r in bc)
    gas_units = sum(r["gas_used"] for r in mined)
    assert 0 < gas_units < 3_000_000
    # anvil prices gas at 1 gwei; value the same gas units at the LIVE BSC gas price for the paper comparison
    from lpbot.chain.rpc import Rpc
    live_gp = int(Rpc("bsc", use_hyperrpc=False).call("eth_gasPrice", []), 16)
    live_usd = gas_units * live_gp * usd("bsc", WBNB)
    by_kind: dict = {}
    for b, m in zip(bc, mined):
        by_kind.setdefault(b["kind"], []).append(m["gas_used"])
    print("\nround trip: %d txs, %d gas units; at live %.3f gwei = $%.4f (anvil 1 gwei: $%.4f); cap ledger $%.2f"
          % (len(bc), gas_units, live_gp / 1e9, live_usd, res["gas_usd"], guard.spent_today()))
    print("gas by kind:", {k: (len(v), sum(v)) for k, v in by_kind.items()})
    print("tx hashes (fork):", res["tx_hashes"])

    # an over-cap open is refused before anything is sent
    n = len(bc)
    _fund(rpc, rec.address, 500 * 10 ** 18, 10 ** 17)
    with pytest.raises(CapExceeded):
        rt.open(ma, 150.0)
    assert len([r for r in guard.records() if r["event"] == "broadcast"]) == n


LIVE_WALLET = os.environ.get("LPBOT_FORK_WALLET", "")            # set LPBOT_FORK_WALLET for opt-in wallet fork replays
FXW = "0x02eda8dbc97a0c9adfbbfab589430d76a7c7f5b6"               # FXIon/WBNB 0.25 % (main after E11)
FXU = "0x8768c8969e177575e37435b8295afa2dfb231c86"               # FXIon/USDT 0.25 %


def test_fork_cross_quote_open_from_the_real_wallet(fork, tmp_path):
    if not LIVE_WALLET:
        pytest.skip("set LPBOT_FORK_WALLET to run wallet fork replay")
    """C43 rehearsal: the follower's open into FXIon/WBNB from the post-E11 slot (89.70 USDT of the wallet's 89.87),
    sent as the real wallet via anvil impersonation (FXIon's compliance module sees the real holder). Temporary audit and
    live state; nothing leaves this machine."""
    import json as _json
    from lpbot.exec.roundtrip import price, range_around
    from lpbot.exec.sender import ImpersonatedBroadcaster
    from lpbot.live.follower import LiveFollower
    rpc = fork
    chains = config.load("chains")
    mw, mu, ref = (snapshot.pool_meta(rpc, "pcs_v3", p) for p in (FXW, FXU, POOL_A))
    usd = OnchainUsd(rpc, chains, [mw, mu, ref])
    usdt0 = 89_871_208_644_749_810_000
    _fund(rpc, LIVE_WALLET, usdt0, 2 * 10 ** 16)
    fx = mw.token0.address.lower() if mw.token1.address.lower() == WBNB else mw.token1.address.lower()
    slot_usdt = 89_700_911_106_427_284_462
    live, paper = tmp_path / "live", tmp_path / "paper"
    live.mkdir()
    paper.mkdir()
    (live / "live_book.json").write_text(_json.dumps({
        "budget_usd": 90.0, "chain": "bsc", "quote": USDT, "gas_usd": 0.0622, "n_actions": 2,
        "loose": {USDT: slot_usdt, fx: 10_300_317_649_820_244},
        "basket": {fx: 1_273_690_278_350_935_298, USDT: 46_524_910_446_425_488_627}, "value_open": 89.8914,
        "paper_open": None, "opened_ts": 1792286069}))
    _, tick = price(rpc, mw)
    lo, hi = (-30700, -30350) if -30700 <= tick < -30350 else range_around(mw, tick, 0.02)
    now = time.time()
    (paper / "live_target.json").write_text(_json.dumps({
        "id": "fork:open", "ts": now, "wall": now, "kind": "open", "pool": f"bsc:{FXW}", "active": f"bsc:{FXW}",
        "tick_lower": lo, "tick_upper": hi, "flat": False, "halted": False}))
    guard = SendGuard(tmp_path / "exec", Caps())
    sender = Sender(rpc, "bsc", ImpersonatedBroadcaster(LIVE_WALLET), guard, usd, armed=True, poll_s=0.2)
    f = LiveFollower(paper, live, rpc, chains, usd, {f"bsc:{FXW}": mw, f"bsc:{FXU}": mu}, 90.0, sender,
                     wallet=LIVE_WALLET, funding_pools=(ref,))
    wbnb0 = balance(rpc, WBNB, LIVE_WALLET)
    out = f.step(armed=True)
    assert out.get("executed"), out
    recs = guard.records()
    bc = [r for r in recs if r["event"] == "broadcast"]
    mined = [r for r in recs if r["event"] == "mined"]
    assert bc and len(bc) == len(mined) and all(r["status"] == 1 for r in mined) and not guard.paused()
    assert [r["kind"] for r in bc if r["kind"] in ("swap", "mint")] == ["swap", "swap", "mint"]
    assert all(r["spend_usd"] <= guard.caps.per_tx_usd for r in bc)
    # the slot's USDT went in up to the budget less the FXIon dust it already held (C43 review 2); the wallet's surplus
    # and its own WBNB dust stayed
    spent_usdt = usdt0 - balance(rpc, USDT, LIVE_WALLET)
    assert 0 < slot_usdt - spent_usdt < 10 ** 18                               # < $1 of the slot's USDT left loose
    assert balance(rpc, WBNB, LIVE_WALLET) - wbnb0 < 10 ** 14                   # < ~$0.06 of WBNB left over
    for t in (USDT, WBNB, fx):
        for sp in (chains["bsc"]["npm"], chains["bsc"]["router"]):
            assert allowance(rpc, t, LIVE_WALLET, sp) == 0                      # zero residual
    rec = f.current()
    pos = position(rpc, chains, mw, rec["token_id"])
    assert pos.liquidity > 0 and (pos.tick_lower, pos.tick_upper) == (lo, hi)
    # cap ledger: gross ~ conversion + ratio swap + mint, returns offset the two swaps: net ~ $90 + friction
    assert guard.gross_spent_today() > 150 and 89 < guard.spent_today() < 92
    f.report()
    ev = _json.loads((live / "live_status.json").read_text())["eval"]
    bk = f.book()
    assert bk["loose"][USDT] == slot_usdt - spent_usdt and 88.5 < ev["equity"] < 90.0   # no double count of the USDT
    from lpbot.chain.rpc import Rpc
    gas_units = sum(r["gas_used"] for r in mined)
    live_gp = int(Rpc("bsc", use_hyperrpc=False).call("eth_gasPrice", []), 16)
    gas_fork, gas_live = bk["gas_usd"] - 0.0622, gas_units * live_gp * usd("bsc", WBNB)
    print("\ncross-quote open on the fork: %d txs, %d gas units; gross $%.2f net $%.2f; equity $%.2f (before $89.99); "
          "gas $%.4f at anvil 1 gwei, $%.4f at live %.3f gwei -> equity at live gas $%.2f; ticks %s; kinds %s"
          % (len(bc), gas_units, guard.gross_spent_today(), guard.spent_today(), ev["equity"], gas_fork, gas_live,
             live_gp / 1e9, ev["equity"] + gas_fork - gas_live, (lo, hi), [r["kind"] for r in bc]))


def test_fork_resume_mints_through_a_price_move_between_build_and_mint(fork, tmp_path):
    """Fork rehearsal: the follower resumes from a partial slot (loose WBNB + FXIon booked by _book_partial) and the
    pool price moves between the mint's build and its send (sqrtP x1.0000764 during NPM approvals). Per-leg minimums at
    the build price revert with 'Price slippage check'; band minimums must mint cleanly. Uses anvil impersonation; the
    price move is written into slot0 inside one tick spacing so active liquidity stays valid."""
    import json as _json
    from lpbot.exec.roundtrip import price, range_around
    from lpbot.exec.sender import ImpersonatedBroadcaster
    from lpbot.live.follower import LiveFollower
    from lpbot.v3math.tickmath import get_tick_at_sqrt_ratio
    rpc = fork
    chains = config.load("chains")
    npm = chains["bsc"]["npm"].lower()
    mw, mu, ref = (snapshot.pool_meta(rpc, "pcs_v3", p) for p in (FXW, FXU, POOL_A))
    usd = OnchainUsd(rpc, chains, [mw, mu, ref])
    fx = mw.token0.address.lower()
    assert mw.token1.address.lower() == WBNB
    held = {t: balance(rpc, t, LIVE_WALLET) for t in (USDT, WBNB, fx)}
    if held[fx] < 10 ** 18 or held[WBNB] < 10 ** 16:
        pytest.skip(f"the wallet no longer holds the 10-19 leftovers: {held}")
    loose = {USDT: min(held[USDT], 52_181_561_321_810_926), fx: min(held[fx], 1_642_964_080_295_354_677),
             WBNB: min(held[WBNB], 46_694_081_176_801_548)}
    live, paper = tmp_path / "live", tmp_path / "paper"
    live.mkdir()
    paper.mkdir()
    (live / "live_book.json").write_text(_json.dumps({
        "budget_usd": 90.0, "chain": "bsc", "quote": USDT, "gas_usd": 0.0893, "n_actions": 3, "loose": loose,
        "basket": {fx: 1_273_690_278_350_935_298, USDT: 46_524_910_446_425_488_627}, "value_open": 89.8914,
        "paper_open": None, "opened_ts": 1792286069}))
    _, tick = price(rpc, mw)
    lo, hi = (-30700, -30350) if -30700 <= tick < -30350 else range_around(mw, tick, 0.02)
    now = time.time()
    (paper / "live_target.json").write_text(_json.dumps({
        "id": "fork:resume", "ts": now, "wall": now, "kind": "open", "pool": f"bsc:{FXW}", "active": f"bsc:{FXW}",
        "tick_lower": lo, "tick_upper": hi, "flat": False, "halted": False}))
    moved = {}

    def bump():
        s0 = int(rpc.call("eth_getStorageAt", [FXW, "0x0", "latest"]), 16)
        sp = s0 & ((1 << 160) - 1)
        t0 = get_tick_at_sqrt_ratio(sp)
        sp2 = sp * 17185282483619559801092153466 // 17183969036504295307161524104
        t2 = get_tick_at_sqrt_ratio(sp2)
        assert t0 // mw.tick_spacing == t2 // mw.tick_spacing, "the move would cross an initialized tick"
        s1 = (s0 >> 184 << 184) | ((t2 & 0xFFFFFF) << 160) | sp2
        rpc.call("anvil_setStorageAt", [FXW, "0x0", "0x" + hex(s1)[2:].rjust(64, "0")])
        assert price(rpc, mw) == (sp2, t2)
        moved.update(sp_build=sp, sp_mint=sp2, ticks=(t0, t2))

    class MovingBroadcaster(ImpersonatedBroadcaster):
        def broadcast(self, rpc_, chain_id, call, gas, gas_price, pre_audit):
            h = super().broadcast(rpc_, chain_id, call, gas, gas_price, pre_audit)
            if not moved and call.data.startswith("0x095ea7b3") and "0x" + call.data[34:74] == npm:
                bump()                     # after the first mint approval: the mint was built, it is sent later
            return h

    guard = SendGuard(tmp_path / "exec", Caps())
    sender = Sender(rpc, "bsc", MovingBroadcaster(LIVE_WALLET), guard, usd, armed=True, poll_s=0.2)
    f = LiveFollower(paper, live, rpc, chains, usd, {f"bsc:{FXW}": mw, f"bsc:{FXU}": mu}, 90.0, sender,
                     wallet=LIVE_WALLET, funding_pools=(ref,))
    out = f.step(armed=True)
    assert moved, "the price move never ran (no mint approval was sent)"
    assert out.get("executed"), out
    recs = guard.records()
    bc = [r for r in recs if r["event"] == "broadcast"]
    mined = [r for r in recs if r["event"] == "mined"]
    assert bc and len(bc) == len(mined) and all(r["status"] == 1 for r in mined) and not guard.paused()
    kinds = [r["kind"] for r in bc]
    assert kinds.count("mint") == 1 and "swap" not in kinds[kinds.index("mint"):]
    conv = [r for r in bc if r["kind"] == "swap" and POOL_A in r.get("desc", "")]
    assert sum(r["spend_usd"] for r in conv) < 1.0  # the bought WBNB is reused: only a top-up of the spare USDT converts
    for t in (USDT, WBNB, fx):
        for sp in (chains["bsc"]["npm"], chains["bsc"]["router"]):
            assert allowance(rpc, t, LIVE_WALLET, sp) == 0                      # zero residual
    rec = f.current()
    pos = position(rpc, chains, mw, rec["token_id"])
    assert pos.liquidity > 0 and (pos.tick_lower, pos.tick_upper) == (lo, hi)
    f.report()
    ev = _json.loads((live / "live_status.json").read_text())["eval"]
    left = {t: balance(rpc, t, LIVE_WALLET) for t in (USDT, WBNB, fx)}
    print("\nresume on the fork: kinds %s; sqrtP build %d -> mint %d (ticks %s); range %s; token %s liq %d; "
          "equity $%.2f; wallet left %s" % (kinds, moved["sp_build"], moved["sp_mint"], moved["ticks"], (lo, hi),
                                            rec["token_id"], pos.liquidity, ev["equity"], left))
    assert 88.0 < ev["equity"] < 90.5           # fork gas is priced at anvil's 1 gwei (~$0.09 / tx), live BSC ~10x less


def test_fork_rebalance_of_the_live_position_sweeps_the_slots_loose_legs(fork, tmp_path):
    """C58 on the fork: the follower rebalances the real live position (token 100002, FXIon/WBNB, opened 10-19 17:20Z)
    with the slot's $1.45 FXIon left loose by that open (the live book as of C57). A/B from one fork snapshot: without
    the sweep (master) the loose FXIon stays and this rebalance adds its own conservative remainder; with it the re-mint
    takes the loose legs. Both runs: every tx mined, zero residual allowances."""
    import json as _json
    from lpbot.exec.roundtrip import price
    from lpbot.exec.sender import ImpersonatedBroadcaster
    from lpbot.live.follower import LiveFollower
    from lpbot.v3math import get_amounts_for_liquidity, get_sqrt_ratio_at_tick
    rpc = fork
    chains = config.load("chains")
    npm = chains["bsc"]["npm"]
    mw, mu, ref = (snapshot.pool_meta(rpc, "pcs_v3", p) for p in (FXW, FXU, POOL_A))
    usd = OnchainUsd(rpc, chains, [mw, mu, ref])
    fx = mw.token0.address.lower()
    owner = rpc.eth_call(npm, "0x6352211e" + hex(100002)[2:].rjust(64, "0"))
    if "0x" + owner[-40:] != LIVE_WALLET:
        pytest.skip("the wallet no longer holds token 100002")
    loose_fx = min(balance(rpc, fx, LIVE_WALLET), 42_806_877_034_175_911)
    _, tick = price(rpc, mw)
    if -30700 <= tick < -30350:
        lo, hi = -30750, -30400                     # in range: a re-range
    else:                                           # left the range (10-19 21:40Z, -30727): the engine re-centres
        lo = (tick - 175) // 50 * 50
        hi = lo + 350
    snap = rpc.call("evm_snapshot", [])
    res = {}
    for arm in ("master", "c58"):
        rpc.call("evm_revert", [snap])
        snap = rpc.call("evm_snapshot", [])
        live, paper = tmp_path / arm / "live", tmp_path / arm / "paper"
        live.mkdir(parents=True)
        paper.mkdir(parents=True)
        (live / "live_book.json").write_text(_json.dumps({
            "budget_usd": 90.0, "chain": "bsc", "quote": USDT, "gas_usd": 0.1199, "n_actions": 4,
            "loose": {USDT: 52_181_561_321_810_926, fx: loose_fx, WBNB: 0},
            "basket": {fx: 1_273_690_278_350_935_298, USDT: 46_524_910_446_425_488_627}, "value_open": 89.8914,
            "paper_open": None, "opened_ts": 1792286069}))
        (live / "live_position.json").write_text(_json.dumps({
            "pool": f"bsc:{FXW}", "token_id": 100002, "tick_lower": -30700, "tick_upper": -30350,
            "target_id": "fork:c57", "ts": 1792430424}))
        now = time.time()
        (paper / "live_target.json").write_text(_json.dumps({
            "id": "fork:rerange", "ts": now, "wall": now, "kind": "remint", "pool": f"bsc:{FXW}",
            "active": f"bsc:{FXW}", "tick_lower": lo, "tick_upper": hi, "flat": False, "halted": False}))
        guard = SendGuard(tmp_path / arm / "exec", Caps())
        sender = Sender(rpc, "bsc", ImpersonatedBroadcaster(LIVE_WALLET), guard, usd, armed=True, poll_s=0.2)
        f = LiveFollower(paper, live, rpc, chains, usd, {f"bsc:{FXW}": mw, f"bsc:{FXU}": mu}, 90.0, sender,
                         wallet=LIVE_WALLET, funding_pools=(ref,))
        if arm == "master":
            f._sweep = lambda meta, pos, sp: (0, 0)
        w0 = {t: balance(rpc, t, LIVE_WALLET) for t in (USDT, WBNB, fx)}
        out = f.step(armed=True)
        assert out.get("executed") and out["action"] == "rebalance", out
        recs = guard.records()
        bc = [r for r in recs if r["event"] == "broadcast"]
        mined = [r for r in recs if r["event"] == "mined"]
        assert bc and len(bc) == len(mined) and all(r["status"] == 1 for r in mined) and not guard.paused()
        for t in (USDT, WBNB, fx):
            for sp_ in (npm, chains["bsc"]["router"]):
                assert allowance(rpc, t, LIVE_WALLET, sp_) == 0                  # zero residual
        rec = f.current()
        pos = position(rpc, chains, mw, rec["token_id"])
        assert pos.liquidity > 0 and (pos.tick_lower, pos.tick_upper) == (lo, hi)
        sp, _ = price(rpc, mw)
        a = get_amounts_for_liquidity(sp, get_sqrt_ratio_at_tick(lo), get_sqrt_ratio_at_tick(hi), pos.liquidity)
        u = {t: usd("bsc", t) for t in (fx, WBNB)}
        w1 = {t: balance(rpc, t, LIVE_WALLET) for t in (USDT, WBNB, fx)}
        bk = f.book()                                # the book's loose legs follow the wallet (review: assert it)
        assert bk["loose"][fx] == loose_fx + w1[fx] - w0[fx] and bk["loose"][WBNB] == w1[WBNB] - w0[WBNB]
        res[arm] = {"pos_usd": a[0] * u[fx] + a[1] * u[WBNB],
                    "loose_usd": (w1[fx] - w0[fx] + loose_fx) * u[fx] + (w1[WBNB] - w0[WBNB]) * u[WBNB],
                    "usdt_moved": w1[USDT] - w0[USDT], "kinds": [r["kind"] for r in bc]}
    rpc.call("evm_revert", [snap])          # C60: leave the live position to the tests after this one
    lu = loose_fx * usd("bsc", fx)          # $1.45 on the C57 wallet; less after other tests on this fork spent some
    print("\nrebalance on the fork (token 100002 -> [%d,%d)), slot loose FXIon $%.2f: %s" % (lo, hi, lu, res))
    assert lu > 0.3, "too little loose FXIon on this fork to tell the arms apart"
    assert res["master"]["usdt_moved"] == res["c58"]["usdt_moved"] == 0          # USDT is not a pool leg
    assert res["master"]["loose_usd"] > lu                                       # it stays, plus this one's remainder
    assert res["c58"]["loose_usd"] < res["master"]["loose_usd"] - 0.8 * lu       # swept into the re-mint
    assert res["c58"]["pos_usd"] > res["master"]["pos_usd"] + 0.8 * lu


def test_fork_rebalance_at_live_pace_reaches_its_mint_before_the_deadline(fork, tmp_path):
    """Archive fork replay (pin LPBOT_FORK_BLOCK=<archive_block> with LPBOT_FORK_WALLET set): chain time advances at
    realistic signing pace (~30 s set-up before first broadcast, ~18 s per mined tx; 161 s from build to mint). With a
    fixed now + 120 s deadline the mint preflight fails with 'Transaction too old'; with the plan-sized deadline the
    8-call re-mint completes with zero residual allowances."""
    import json as _json
    from lpbot.exec.roundtrip import price
    from lpbot.exec.sender import ImpersonatedBroadcaster
    from lpbot.live.follower import LiveFollower
    rpc = fork
    chains = config.load("chains")
    npm = chains["bsc"]["npm"]
    mw, mu, ref = (snapshot.pool_meta(rpc, "pcs_v3", p) for p in (FXW, FXU, POOL_A))
    usd = OnchainUsd(rpc, chains, [mw, mu, ref])
    fx = mw.token0.address.lower()
    pinned = bool(os.environ.get("LPBOT_FORK_BLOCK"))
    try:
        owner = rpc.eth_call(npm, "0x6352211e" + hex(100002)[2:].rjust(64, "0"))
    except Exception as e:  # noqa: BLE001 - burned token on mainnet; any other error is not a skip
        if pinned or "nonexistent token" not in str(e):
            raise
        owner = "0x"
    if "0x" + owner[-40:] != LIVE_WALLET:
        assert not pinned, f"pinned fork: token 100002 owner {owner}"
        pytest.skip("the wallet does not hold test token 100002 (set LPBOT_FORK_BLOCK=<archive_block>)")
    _, tick = price(rpc, mw)
    lo = (tick - 125) // 50 * 50
    hi = lo + 250

    def chain_now() -> float:
        return float(int(rpc.call("eth_getBlockByNumber", ["latest", False])["timestamp"], 16))

    class LivePace(ImpersonatedBroadcaster):
        n = 0

        def _advance(self, s):
            rpc.call("evm_increaseTime", [s])
            rpc.call("evm_mine", [])

        def broadcast(self, rpc_, chain_id, call, gas, gas_price, pre_audit):
            if not self.n:
                self._advance(30)                  # quotes, sweep and the plan's checks before the first broadcast
            self.n += 1
            h = super().broadcast(rpc_, chain_id, call, gas, gas_price, pre_audit)
            self._advance(18)                      # receipt, returns check and the next call's preflight
            return h

    snap = rpc.call("evm_snapshot", [])
    res = {}
    for arm in ("master", "c60"):
        rpc.call("evm_revert", [snap])
        snap = rpc.call("evm_snapshot", [])
        live, paper = tmp_path / arm / "live", tmp_path / arm / "paper"
        live.mkdir(parents=True)
        paper.mkdir(parents=True)
        (live / "live_book.json").write_text(_json.dumps({
            "budget_usd": 90.0, "chain": "bsc", "quote": USDT, "gas_usd": 0.1199, "n_actions": 4,
            "loose": {USDT: 52_181_561_321_810_926, fx: 42_806_877_034_175_911, WBNB: 0},
            "basket": {fx: 1_273_690_278_350_935_298, USDT: 46_524_910_446_425_488_627}, "value_open": 89.8914,
            "paper_open": None, "opened_ts": 1792286069}))
        (live / "live_position.json").write_text(_json.dumps({
            "pool": f"bsc:{FXW}", "token_id": 100002, "tick_lower": -30700, "tick_upper": -30350,
            "target_id": "fork:c57", "ts": 1792430424}))
        now = chain_now()
        (paper / "live_target.json").write_text(_json.dumps({
            "id": "fork:remint", "ts": now, "wall": now, "kind": "remint", "pool": f"bsc:{FXW}",
            "active": f"bsc:{FXW}", "tick_lower": lo, "tick_upper": hi, "flat": False, "halted": False}))
        guard = SendGuard(tmp_path / arm / "exec", Caps())
        sender = Sender(rpc, "bsc", LivePace(LIVE_WALLET), guard, usd, armed=True, poll_s=0.2)
        f = LiveFollower(paper, live, rpc, chains, usd, {f"bsc:{FXW}": mw, f"bsc:{FXU}": mu}, 90.0, sender,
                         wallet=LIVE_WALLET, funding_pools=(ref,), clock=chain_now)
        if arm == "master":
            f._deadline = lambda plan: int(chain_now()) + 120
        out = f.step(armed=True)
        recs = guard.records()
        mined = [r for r in recs if r["event"] == "mined"]
        assert all(r["status"] == 1 for r in mined)
        for t in (USDT, WBNB, fx):
            for sp_ in (npm, chains["bsc"]["router"]):
                assert allowance(rpc, t, LIVE_WALLET, sp_) == 0                  # zero residual either way
        res[arm] = {"executed": bool(out.get("executed")), "error": (out.get("error") or "")[:200],
                    "kinds": [r["kind"] for r in recs if r["event"] == "broadcast"], "paused": bool(guard.paused())}
    print("\nrebalance at live pace on the fork (token 100002 -> [%d,%d)): %s" % (lo, hi, res))
    assert not res["master"]["executed"] and "Transaction too old" in res["master"]["error"] and res["master"]["paused"]
    assert res["master"]["kinds"][:7] == ["decrease", "collect", "burn", "approve", "swap", "approve", "approve"]
    assert res["c60"]["executed"] and not res["c60"]["paused"] and res["c60"]["kinds"].count("mint") == 1


def test_fork_kill_exit_of_the_1021_position_one_tick_after_its_build(fork, tmp_path, monkeypatch):
    """Archive fork replay (set LPBOT_FORK_BLOCK=<archive_block> and LPBOT_FORK_WALLET on an archive RPC): tests a
    kill exit where price moves one tick across the lower range boundary between build and send. A/B from one fork
    snapshot: flat x 0.995 decrease minimums revert at preflight ('Price slippage check', 0 broadcasts); the band exit
    decreases, collects, burns, then sells exact received proceeds with zero residual allowances."""
    import json as _json
    from lpbot.exec.sender import ImpersonatedBroadcaster, SendRefused
    from lpbot.exec.txbuild import build_exit
    from lpbot.live import follower as F
    from lpbot.live.follower import LiveFollower
    rpc = fork
    chains = config.load("chains")
    npm = chains["bsc"]["npm"]
    mw, mu, ref = (snapshot.pool_meta(rpc, "pcs_v3", p) for p in (FXW, FXU, POOL_A))
    usd = OnchainUsd(rpc, chains, [mw, mu, ref])
    fx = mw.token0.address.lower()
    pinned = bool(os.environ.get("LPBOT_FORK_BLOCK"))
    try:
        owner = rpc.eth_call(npm, "0x6352211e" + hex(100003)[2:].rjust(64, "0"))
    except Exception as e:  # noqa: BLE001 - burned token on mainnet
        if pinned or "nonexistent token" not in str(e):
            raise
        owner = "0x"
    if "0x" + owner[-40:] != LIVE_WALLET:
        assert not pinned, f"pinned fork: token 100003 owner {owner}"
        pytest.skip("the wallet does not hold test token 100003 (set LPBOT_FORK_BLOCK=<archive_block>)")
    sp_build = 16902815903797585528081200717              # build-time slot0 sqrtPriceX96 at boundary tick -30899
    monkeypatch.setattr(F, "price", lambda rpc_, meta: (sp_build, -30899))
    snap = rpc.call("evm_snapshot", [])
    res = {}
    for arm in ("flat", "c82"):
        rpc.call("evm_revert", [snap])
        snap = rpc.call("evm_snapshot", [])
        live, paper = tmp_path / arm / "live", tmp_path / arm / "paper"
        live.mkdir(parents=True)
        paper.mkdir(parents=True)
        guard = SendGuard(tmp_path / arm / "exec", Caps())
        sender = Sender(rpc, "bsc", ImpersonatedBroadcaster(LIVE_WALLET), guard, usd, armed=True, poll_s=0.2)
        f = LiveFollower(paper, live, rpc, chains, usd, {f"bsc:{FXW}": mw, f"bsc:{FXU}": mu}, 90.0, sender,
                         wallet=LIVE_WALLET, funding_pools=(ref,))
        w0 = {t: balance(rpc, t, LIVE_WALLET) for t in (WBNB, fx)}
        err = ""
        try:
            if arm == "flat":                                 # the pre-C82 exit: one plan, flat minimums, swap sized
                pos = position(rpc, chains, mw, 100003)      # from them at build
                sender.execute(build_exit(mw, chains, LIVE_WALLET, pos, sp_build, 50, f._deadline("exit"),
                                          quote_out=lambda z, a: F.quoter_out(rpc, chains, mw, z, a)))
            else:
                f.exit(mw, 100003, kill=True)
        except SendRefused as e:
            err = str(e)
        recs = guard.records()
        w1 = {t: balance(rpc, t, LIVE_WALLET) for t in (WBNB, fx)}
        for t in (WBNB, fx):
            for sp_ in (npm, chains["bsc"]["router"]):
                assert allowance(rpc, t, LIVE_WALLET, sp_) == 0
        res[arm] = {"err": err[:160], "kinds": [r["kind"] for r in recs if r["event"] == "broadcast"],
                    "mined_ok": all(r["status"] == 1 for r in recs if r["event"] == "mined"),
                    "d_wbnb": w1[WBNB] - w0[WBNB], "d_fx": w1[fx] - w0[fx], "paused": bool(guard.paused())}
    rpc.call("evm_revert", [snap])
    print("\nkill exit on the fork (token 100003, built at -30899, sent at -30900): %s" % _json.dumps(res))
    assert "Price slippage check" in res["flat"]["err"] and res["flat"]["kinds"] == []
    c = res["c82"]
    assert c["kinds"][:3] == ["decrease", "collect", "burn"] and c["kinds"].count("swap") == 1
    assert c["mined_ok"] and not c["paused"]
    assert c["d_fx"] == 0 and c["d_wbnb"] > 0                 # every FXIon that arrived was sold, none of the wallet's
