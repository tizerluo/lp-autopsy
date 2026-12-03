"""Design decision 2026-10-19: the daily cap counts NET new capital deployed. Capital a strategy
exit / switch / remint hands back to the wallet (ERC20 transfers into the wallet in the receipts of our own mined txs)
is booked as `returned` and offsets the same UTC day's spend, so an exit + reopen of the same $90 costs its friction
once; genuinely new capital is still limited by per_day_usd, the per-tx cap stays on each tx's gross spend.
Offline: the fake chain of test_exec_send."""
from __future__ import annotations

import json

import pytest
from coincurve import PrivateKey

from lpbot.chain import abi
from lpbot.exec import encode
from lpbot.exec.sender import Caps, CapExceeded, SendFailed, SendGuard, Sender, plan_stages, receipt_returns
from lpbot.types import Call, TxPlan

from test_exec_send import E18, NPM, ROUTER, USDT, WBNB, Bcast, FakeChain, _mint_plan, usd

DAY0 = 1_792_368_000                    # 2026-10-19T00:00:00Z


def _pad(a: str) -> str:
    return "0x" + "0" * 24 + a[2:].lower()


def _xfer(token, frm, to, amount):
    return {"address": token, "topics": [abi.T_ERC20_TRANSFER, _pad(frm), _pad(to)], "data": hex(amount)}


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class LogBcast(Bcast):
    """Bcast whose mined receipts carry the ERC20 transfers `logs_of(call, wallet)` says the call produced, each tx in
    its own block, its transfers applied to the fake chain's balances (unless the chain is told they are fake)."""

    def __init__(self, key, fake, logs_of):
        super().__init__(key, fake)
        self.logs_of = logs_of

    def broadcast(self, rpc, chain_id, call, gas, gas_price, pre_audit):
        h = super().broadcast(rpc, chain_id, call, gas, gas_price, pre_audit)
        self.fake.mine(h, self.logs_of(call, self.address.lower()))
        return h


class LogChain(FakeChain):
    """Receipts with logs and a block per tx; balanceOf(who) at a block = the sum of the balance effects of the txs
    mined at or before it (the effects default to the logged transfers; `fake_effects` makes a tx log transfers that
    move nothing, `pruned` makes every historical balance read fail like a pruned node)."""

    def __init__(self):
        super().__init__()
        self.logs: dict[str, list] = {}
        self.block_of: dict[str, int] = {}
        self.index_of: dict[str, int] = {}
        self.effects: dict[str, list] = {}
        self.fake_effects = False
        self.pruned = False
        self.clock = None                       # block timestamps: the clock when mined, unless `ts` is given
        self.block_ts: dict[int, int] = {}
        self.headers_down = False

    def mine(self, h, logs, block=None, effects=None, ts=None):
        self.logs[h] = logs
        self.block_of[h] = block if block is not None else 1000 + len(self.block_of)
        self.index_of[h] = sum(b == self.block_of[h] for tx, b in self.block_of.items() if tx != h)
        self.effects[h] = [] if self.fake_effects else (logs if effects is None else effects)
        if ts is not None or self.clock is not None:
            self.block_ts[self.block_of[h]] = int(ts if ts is not None else self.clock())

    def _bal(self, token, who, block):
        tot = 0
        for h, b in self.block_of.items():
            if b > block:
                continue
            for lg in self.effects.get(h, []):
                t = lg["topics"]
                if lg["address"].lower() != token or len(t) != 3:
                    continue
                v = int(lg.get("data") or "0x0", 16)
                tot += v * (("0x" + t[2][-40:]) == who) - v * (("0x" + t[1][-40:]) == who)
        return tot

    def eth_call(self, to, data, block="latest", *, from_=None, value=0, overrides=None):
        if data[:10] == "0x70a08231":                                     # balanceOf(who), including latest
            if self.pruned and block != "latest":
                from lpbot.chain.rpc import RpcError
                raise RpcError("eth_call: {'code': -32000, 'message': 'missing trie node'}")
            n = (max(self.block_of.values(), default=0) if block == "latest" else
                 int(block["blockHash"], 16) if isinstance(block, dict) else
                 int(block, 16) if isinstance(block, str) else block)
            return "0x" + hex(self._bal(to.lower(), "0x" + data[-40:].lower(), n))[2:].rjust(64, "0")
        if encode.kind_of(data) in ("decrease", "collect"):                 # the position: 0.075 WBNB + 45 USDT
            return "0x" + hex(75 * E18 // 1000)[2:].rjust(64, "0") + hex(45 * E18)[2:].rjust(64, "0")
        return super().eth_call(to, data, block, from_=from_, value=value, overrides=overrides)

    def call(self, method, params):
        if method == "eth_getBlockByNumber":
            from lpbot.chain.rpc import RpcError
            n = int(params[0], 16)
            if self.headers_down or n not in self.block_ts:
                raise RpcError("eth_getBlockByNumber: header not found")
            return {"number": params[0], "timestamp": hex(self.block_ts[n]),
                    "hash": f"0x{n:064x}", "parentHash": f"0x{n - 1:064x}"}
        if method == "eth_getTransactionReceipt" and params[0] in self.logs and not self.no_receipt:
            return {"status": hex(self.receipt_status), "blockNumber": hex(self.block_of[params[0]]),
                    "blockHash": f"0x{self.block_of[params[0]]:064x}", "transactionIndex": hex(self.index_of[params[0]]),
                    "gasUsed": hex(150_000), "effectiveGasPrice": hex(self.gas_price), "logs": self.logs[params[0]],
                    **self.transactions.get(params[0], {})}
        r = super().call(method, params)
        if method == "eth_getTransactionReceipt" and r is not None:
            r = {**r, "logs": self.logs.get(params[0], [])}
        return r


POOL = "0x" + "77" * 20


def _logs_of(call, wallet):
    """exit multicall -> the position comes back: $45 USDT + 0.075 WBNB ($45); swap -> its output (99.8 %)."""
    d = encode.decode_calldata(call.data)
    if d.kind == "multicall":
        return [_xfer(USDT, POOL, wallet, 45 * E18), _xfer(WBNB, POOL, wallet, 75 * E18 // 1000),
                {"address": NPM, "topics": [abi.T_ERC20_TRANSFER, _pad(wallet), _pad("0x" + "00" * 20),
                                            "0x" + "0" * 63 + "7"], "data": "0x"}]      # NFT burn: 4 topics
    if d.kind == "swap":
        a = d.args
        if a["token_in"].lower() == WBNB:
            return [_xfer(USDT, POOL, wallet, a["amount_in"] * 600 * 998 // 1000)]
        return [_xfer(WBNB, POOL, wallet, a["amount_in"] * 998 // 1000 // 600)]
    if d.kind == "collect":                                                  # the position: 0.075 WBNB + 45 USDT
        return [_xfer(WBNB, POOL, wallet, 75 * E18 // 1000), _xfer(USDT, POOL, wallet, 45 * E18)]
    return []


def _sender(tmp_path, clock, caps=None):
    fake = LogChain()
    fake.clock = clock
    key = PrivateKey(bytes.fromhex("42" * 32))
    g = SendGuard(tmp_path / "exec", caps or Caps(), clock=clock)
    return Sender(fake, "bsc", LogBcast(key, fake, _logs_of), g, usd, armed=True, sleep=lambda s: None), fake, g


def _exit_plan(wallet):
    inner = [encode.enc_decrease(7, 10 ** 12, 0, 0, 2 ** 40), encode.enc_collect(7, wallet), encode.enc_burn(7)]
    return TxPlan("bsc", (Call(NPM, encode.enc_npm_multicall(inner)),), "exit test", {"wallet": wallet})


def _swap_plan(wallet, t_in, t_out, amount):
    calls = (Call(t_in, encode.enc_approve(ROUTER, amount)),
             Call(ROUTER, encode.enc_exact_input_single(t_in, t_out, 500, wallet, amount, 0)))
    return TxPlan("bsc", calls, "swap test", {"wallet": wallet,
                                              "approvals": [{"token": t_in, "spender": ROUTER, "amount": amount}]})


# ----------------------------------------------------------------------------- receipt parsing
def test_receipt_returns_counts_only_erc20_transfers_into_the_wallet():
    w, other = "0x" + "aa" * 20, "0x" + "bb" * 20
    unk = "0x" + "cc" * 20
    rc = {"logs": [_xfer(USDT, POOL, w, 10 * E18),                       # in: $10
                   _xfer(WBNB, POOL, w, E18 // 100),                     # in: $6
                   _xfer(USDT, w, POOL, 50 * E18),                       # out of the wallet: not a return
                   _xfer(USDT, POOL, other, 99 * E18),                   # someone else
                   _xfer(USDT, w, w, 5 * E18),                           # self transfer
                   _xfer(unk, POOL, w, 10 ** 30),                        # unpriceable -> 0, listed
                   {"address": NPM, "topics": [abi.T_ERC20_TRANSFER, _pad(POOL), _pad(w), "0x" + "0" * 63 + "1"],
                    "data": "0x"},                                       # ERC721 (4 topics)
                   {"address": USDT, "topics": ["0x" + "11" * 32, _pad(POOL), _pad(w)], "data": hex(E18)}]}
    tot, tr, unpriced = receipt_returns(rc, w.upper().replace("0X", "0x"), usd, "bsc")
    assert tot == pytest.approx(16.0) and len(tr) == 2 and unpriced == [unk]
    assert receipt_returns({"logs": []}, w, usd, "bsc")[0] == 0 and receipt_returns({}, w, usd, "bsc")[0] == 0


# ----------------------------------------------------------------------------- guard arithmetic
def test_daily_counter_is_gross_spend_minus_same_day_returns(tmp_path):
    clk = Clock(DAY0 + 3600)
    g = SendGuard(tmp_path, clock=clk)
    g.audit({"event": "broadcast", "spend_usd": 45.0, "tx_hash": "0x1"})
    for h, iso in (("0x0", "2026-10-19T00:50:00Z"), ("0x9", "2026-10-18T12:00:00Z"), ("0x8", "2026-10-19T00:51:00Z")):
        _legacy_tx(g, h, iso, spend=0.0, mined=False)                        # the txs the returns belong to
    g.audit({"event": "returned", "tx_hash": "0x0", "day": "2026-10-19", "returned_usd": 90.0})
    g.audit({"event": "returned", "tx_hash": "0x0", "day": "2026-10-19", "returned_usd": 90.0})    # same tx: once
    g.audit({"event": "returned", "tx_hash": "0x9", "day": "2026-10-18", "returned_usd": 500.0})   # another day
    g.audit({"event": "returned", "tx_hash": "0x8", "day": "2026-10-19", "returned_usd": -5.0})    # never negative
    assert g.gross_spent_today() == 45.0 and g.returned_today() == 90.0 and g.spent_today() == -45.0
    clk.t = DAY0 + 86400 + 60                                                # next UTC day: all of it rolls off
    assert g.spent_today() == 0.0


# ----------------------------------------------------------------------------- the E11 scenario end to end
def test_exit_then_same_day_reopen_of_the_same_capital_fits_the_cap(tmp_path):
    """E11: an exit ($90 back, the risky half sold) then the reopen (swap half, mint $90) on the same UTC day. Gross
    accounting reserved 45 + 2 x 90 > 200 and refused the reopen; net accounting charges the cycle its friction."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    s.execute(_exit_plan(s.wallet))                                          # $90 back: 45 USDT + 0.075 WBNB
    s.execute(_swap_plan(s.wallet, WBNB, USDT, 75 * E18 // 1000))            # sell the WBNB half: $45 in, $44.91 out
    assert g.gross_spent_today() > 45 and g.gross_spent_today() + 2 * 90 > 200    # the old check refused here
    gas = sum(r["gas_usd_max"] for r in g.records() if r["event"] == "broadcast")
    assert g.returned_today() == pytest.approx(90 + 44.91)
    assert s.spent_today() == pytest.approx(45 + gas - 90 - 44.91)           # net: -$90 + friction (slip + gas)
    assert s.spent_today() + 2 * 90 <= 200                                   # the follower's open check now passes
    s.execute(_swap_plan(s.wallet, USDT, WBNB, 45 * E18))                    # reopen: swap to ratio ...
    s.execute(_mint_plan(s.wallet, 45 * E18, 75 * E18 // 1000))              # ... and mint $90
    friction = s.spent_today()
    gas_all = sum(r["gas_usd_max"] for r in g.records() if r["event"] == "broadcast")
    assert friction == pytest.approx(gas_all + 2 * 0.09)                     # the whole cycle: gas + slippage, once
    returned = [r for r in g.records() if r["event"] == "returned"]
    assert {r["tx_hash"] for r in returned} == {r["tx_hash"] for r in g.records() if r["event"] == "mined"}


def test_new_capital_is_still_limited_after_returns(tmp_path):
    """The returned $90 can be re-deployed; on top of it only per_day_usd of genuinely new capital fits."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    s.execute(_exit_plan(s.wallet))                                          # -$90
    for _ in range(3):                                                       # 3 x $90 = $90 recycled + $180 new
        s.execute(_mint_plan(s.wallet, 45 * E18, 75 * E18 // 1000))
    n = len(fake.sent)
    with pytest.raises(CapExceeded, match="daily"):
        s.execute(_mint_plan(s.wallet, 45 * E18, 75 * E18 // 1000))          # would be $90 + $270 new
    assert len(fake.sent) == n
    assert 175 < s.spent_today() <= 200


def test_per_tx_cap_still_applies_to_the_gross_spend_after_returns(tmp_path):
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    s.execute(_exit_plan(s.wallet))
    n = len(fake.sent)
    with pytest.raises(CapExceeded, match="plan step 2: tx spend"):
        s.execute(_mint_plan(s.wallet, 60 * E18, E18 // 12))                 # a $110 mint: returns do not lift it
    assert len(fake.sent) == n


def test_returns_count_on_the_day_they_were_mined_not_the_next(tmp_path):
    clk = Clock(DAY0 - 600)                                                  # 10-18 23:50Z
    s, fake, g = _sender(tmp_path, clk)
    s.execute(_exit_plan(s.wallet))
    assert s.spent_today() < -89
    clk.t = DAY0 + 60                                                        # 10-19 00:01Z
    assert s.spent_today() == 0.0


# ----------------------------------------------------------------------------- backfill (the real E11 exit)
def test_reconcile_books_todays_mined_txs_without_a_returned_record(tmp_path):
    """Txs mined before this accounting existed (the 00:50Z E11 exit) or a crash between receipt and booking: the
    next spent_today / execute reads their receipts once and books them under the day they were mined."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    w = s.wallet
    for i, (h, lg) in enumerate({"0xa": [_xfer(USDT, POOL, w, 45 * E18), _xfer(WBNB, POOL, w, 75 * E18 // 1000)],
                                 "0xb": [_xfer(USDT, POOL, w, 44 * E18)], "0xc": [_xfer(USDT, POOL, w, 1000 * E18)],
                                 "0xd": [_xfer(USDT, POOL, w, 1000 * E18)]}.items()):
        fake.mine(h, lg, block=500 + i)
    old = [{"event": "broadcast", "spend_usd": 0.01, "tx_hash": "0xa", "iso": "2026-10-19T00:50:00Z"},
           {"event": "mined", "tx_hash": "0xa", "status": 1, "iso": "2026-10-19T00:50:03Z"},
           {"event": "broadcast", "spend_usd": 45.0, "tx_hash": "0xb", "iso": "2026-10-19T00:50:25Z"},
           {"event": "mined", "tx_hash": "0xb", "status": 1, "iso": "2026-10-19T00:50:27Z"},
           {"event": "mined", "tx_hash": "0xc", "status": 0, "iso": "2026-10-19T00:51:00Z"},     # reverted
           {"event": "mined", "tx_hash": "0xd", "status": 1, "iso": "2026-10-18T23:00:00Z"}]     # yesterday
    with open(g.audit_path, "a") as f:
        for r in old:
            f.write(json.dumps({"ts": 0, **r}) + "\n")
    assert g.spent_today() == pytest.approx(45.01)                           # the guard alone: not booked yet
    assert s.reconcile_returns() == 2 and s.reconcile_returns() == 0         # once per tx
    assert g.spent_today() == pytest.approx(45.01 - 90 - 44)
    assert s.spent_today() + 2 * 90 <= 200
    booked = {r["tx_hash"]: r for r in g.records() if r["event"] == "returned"}
    assert set(booked) == {"0xa", "0xb"} and booked["0xa"]["day"] == "2026-10-19"


def test_reconcile_skips_a_receipt_that_is_missing_or_reverted_now(tmp_path):
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    with open(g.audit_path, "a") as f:
        f.write(json.dumps({"ts": 0, "event": "mined", "tx_hash": "0xe", "status": 1,
                            "iso": "2026-10-19T00:50:03Z"}) + "\n")
    fake.no_receipt = True
    assert s.reconcile_returns() == 0 and s.spent_today() == 0.0


# ----------------------------------------------------------------------------- C41 review A: verified receipt
def test_logged_transfers_that_move_no_balance_are_not_credited(tmp_path):
    """A token (or any contract posing as one) emits Transfer(pool -> wallet) without the wallet's balance moving: the
    log alone must not lift the daily cap."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    fake.fake_effects = True
    s.execute(_exit_plan(s.wallet))
    r = next(x for x in g.records() if x["event"] == "returned")
    assert r["logged_usd"] == pytest.approx(90.0) and r["returned_usd"] == 0.0
    assert {x["token"] for x in r["short"]} == {USDT, WBNB} and r["unverified"] == []
    assert s.spent_today() > 0 and g.returned_today() == 0.0


def test_unreadable_balance_history_credits_nothing(tmp_path):
    """Pruned state at the tx's block (the public BSC RPC: 'missing trie node' a few hours later): fail closed."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    fake.pruned = True
    s.execute(_exit_plan(s.wallet))
    r = next(x for x in g.records() if x["event"] == "returned")
    assert r["returned_usd"] == 0.0 and set(r["unverified"]) == {USDT, WBNB} and r["logged_usd"] == pytest.approx(90)


def _legacy_tx(g, h, iso, spend=0.01, mined=True, mined_iso=None):
    """A tx as the pre-bid follower logged it: broadcast (no hash yet), sent (the hash), mined - same desc."""
    desc = f"legacy {h}"
    recs = [{"event": "broadcast", "desc": desc, "kind": "swap", "spend_usd": spend, "tx_hash": None, "iso": iso},
            {"event": "sent", "tx_hash": h, "desc": desc, "iso": iso}]
    if mined:
        recs.append({"event": "mined", "tx_hash": h, "status": 1, "iso": mined_iso or iso})
    with open(g.audit_path, "a") as f:
        for r in recs:
            f.write(json.dumps({"ts": 0, **r}) + "\n")


def _old_tx(g, h, iso):
    _legacy_tx(g, h, iso, spend=0.0)


def test_credit_is_capped_at_the_real_balance_rise(tmp_path):
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    w, other = s.wallet, "0x" + "ee" * 20
    # fee-on-transfer style: 50 USDT logged in, only 40 arrived
    fake.mine("0x1", [_xfer(USDT, POOL, w, 50 * E18)], block=700, effects=[_xfer(USDT, POOL, w, 40 * E18)])
    # 50 in and 20 out of the same token in one tx: balance +30 - credited 30, never more than the balance rise (the
    # out-log may be as fake as the in-log; C41 review A round 3)
    fake.mine("0x2", [_xfer(USDT, POOL, w, 50 * E18), _xfer(USDT, w, POOL, 20 * E18)], block=710)
    # an outside deposit of 100 in the same block never inflates the credit beyond what the receipt logged
    fake.mine("0x3", [_xfer(USDT, POOL, w, 45 * E18)], block=720,
              effects=[_xfer(USDT, POOL, w, 45 * E18), _xfer(USDT, other, w, 100 * E18)])
    for h in ("0x1", "0x2", "0x3"):
        _old_tx(g, h, "2026-10-19T00:50:00Z")
    assert s.reconcile_returns() == 3
    got = {r["tx_hash"]: r for r in g.records() if r["event"] == "returned"}
    assert got["0x1"]["returned_usd"] == pytest.approx(40.0) and got["0x1"]["short"][0]["verified"] == str(40 * E18)
    assert got["0x2"]["returned_usd"] == pytest.approx(30.0) and got["0x2"]["short"][0]["verified"] == str(30 * E18)
    assert got["0x3"]["returned_usd"] == pytest.approx(45.0)


def test_e11_backfill_on_a_pruned_node_fails_closed(tmp_path):
    """The real E11 exit (00:50Z) read hours later from a pruned node: nothing is credited, so the same-day reopen
    stays refused (the pre-C41 behaviour) instead of trusting the logs."""
    clk = Clock(DAY0 + 3 * 3600)
    s, fake, g = _sender(tmp_path, clk)
    w = s.wallet
    fake.mine("0xa", [_xfer(USDT, POOL, w, 90 * E18)], block=500)
    with open(g.audit_path, "a") as f:
        f.write(json.dumps({"ts": 0, "event": "broadcast", "spend_usd": 40.63, "tx_hash": "0xb",
                            "iso": "2026-10-19T00:50:25Z"}) + "\n")
    _old_tx(g, "0xa", "2026-10-19T00:50:03Z")
    fake.pruned = True
    assert s.reconcile_returns() == 1
    assert s.spent_today() == pytest.approx(40.63) and s.spent_today() + 2 * 90 > 200


# ----------------------------------------------------------------------------- C41 review B: one day per tx
DAY1 = DAY0 + 86400                     # 2026-10-20T00:00:00Z


class MidnightBcast(LogBcast):
    """The swap leaves on one UTC day and its block (and receipt) land on the next (its approve mines before)."""

    def __init__(self, key, fake, logs_of, clock, block_ts, seen_at):
        super().__init__(key, fake, logs_of)
        self.clk, self.block_ts, self.seen_at = clock, block_ts, seen_at

    def broadcast(self, rpc, chain_id, call, gas, gas_price, pre_audit):
        h = super(LogBcast, self).broadcast(rpc, chain_id, call, gas, gas_price, pre_audit)
        swap = encode.decode_calldata(call.data).kind == "swap"
        self.fake.mine(h, self.logs_of(call, self.address.lower()), ts=self.block_ts if swap else None)
        if swap:
            self.clk.t = self.seen_at
        return h


def test_a_swap_mined_after_midnight_books_spend_and_returns_on_its_block_day(tmp_path):
    """Broadcast 10-19 23:59:58Z, block 10-20 00:00:01Z. Before: the $45 spend on 10-19 (broadcast day), the $44.91
    back on 10-20 (receipt day) - 10-20 started at -$44.91, i.e. $44.91 of extra new capital that day. Now both legs
    book on the block's day."""
    clk = Clock(DAY1 - 2)
    s, fake, g = _sender(tmp_path, clk)
    s.signer = MidnightBcast(s.signer.key, fake, _logs_of, clk, DAY1 + 1, DAY1 + 3)
    s.execute(_swap_plan(s.wallet, WBNB, USDT, 75 * E18 // 1000))
    bc = {r["bid"]: r for r in g.records() if r["event"] == "broadcast"}
    mined = {r["bid"]: r for r in g.records() if r["event"] == "mined"}
    sw = next(b for b, r in bc.items() if r["kind"] == "swap")
    assert set(bc) == set(mined) and bc[sw]["iso"].startswith("2026-10-19")          # sent on 10-19 ...
    assert mined[sw]["day"] == "2026-10-20" and mined[sw]["day_src"] == "block"      # ... confirmed on 10-20
    ret = next(r for r in g.records() if r["event"] == "returned" and r["tx_hash"] == mined[sw]["tx_hash"])
    assert ret["day"] == "2026-10-20"
    later = sum(r["spend_usd"] for b, r in bc.items() if mined[b]["day"] == "2026-10-20")   # the swap (+ resets)
    assert later > 45 and s.spent_today() == pytest.approx(later - 44.91)    # 10-20: the swap's friction, not -44.91
    clk.t = DAY1 - 1                                                         # 10-19: only the approve's gas
    assert g.returned_today() == 0.0 and g.gross_spent_today() == pytest.approx(
        sum(r["spend_usd"] for b, r in bc.items() if mined[b]["day"] == "2026-10-19")) and g.gross_spent_today() < 1


def test_an_unconfirmed_broadcast_is_reserved_on_today_until_its_block_is_known(tmp_path):
    """Receipt timeout (paused): the spend counts on every day it stays unresolved, with no credit. Once the chain
    has the receipt, the `mined` record is written late and the spend moves to its block's day."""
    clk = Clock(DAY0 + 23 * 3600)
    s, fake, g = _sender(tmp_path, clk, Caps(receipt_timeout_s=0))
    fake.no_receipt = True
    swap = TxPlan("bsc", _swap_plan(s.wallet, WBNB, USDT, 75 * E18 // 1000).calls[1:], "swap only", {"wallet": s.wallet})
    with pytest.raises(SendFailed, match="no receipt"):
        s.execute(swap)
    assert g.paused() and len(g.in_flight()) == 1
    spend = g.in_flight()[0]["spend_usd"]
    assert 45 < spend and s.spent_today() == pytest.approx(spend)           # 10-19: reserved, nothing credited
    clk.t = DAY1 + 600
    assert s.spent_today() == pytest.approx(spend)                          # 10-20: still reserved
    fake.no_receipt = False                                                 # the block (10-19 23:00Z) is now known
    assert s.spent_today() == 0.0 and g.in_flight() == []                   # it belongs to 10-19
    late = next(r for r in g.records() if r["event"] == "mined")
    assert late["late"] is True and late["day"] == "2026-10-19" and late["bid"]
    clk.t = DAY0 + 23 * 3600 + 60
    assert s.spent_today() == pytest.approx(spend - 44.91)                  # 10-19: spend and its verified return


def test_unreadable_header_books_both_legs_on_the_receipt_day(tmp_path):
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    fake.headers_down = True
    s.execute(_swap_plan(s.wallet, WBNB, USDT, 75 * E18 // 1000))
    m = next(r for r in g.records() if r["event"] == "mined")
    r = next(r for r in g.records() if r["event"] == "returned")
    assert m["day_src"] == "receipt_clock" and m["block_ts"] is None and m["day"] == r["day"] == "2026-10-19"
    unverified = next(r for r in g.records() if r["event"] == "returned" and USDT in r["unverified"])
    assert unverified["returned_usd"] == 0 and unverified["logged_usd"] == pytest.approx(44.91)
    assert s.spent_today() == pytest.approx(g.gross_spent_today())
    fake.headers_down = False
    assert s.reconcile_returns() == 0  # header availability does not bypass the persisted retry interval
    clk.t += 599
    assert s.reconcile_returns() == 0 and g.returned_today() == 0
    clk.t += 2
    assert s.reconcile_returns() == 1
    verified = [r for r in g.records() if r["event"] == "returned" and r["tx_hash"] == unverified["tx_hash"]][-1]
    assert verified["recheck"] == 1 and verified["unverified"] == []
    assert verified["returned_usd"] == pytest.approx(44.91) and verified["day"] == m["day"]
    assert g.returned_today() == pytest.approx(44.91)
    assert 0 < s.spent_today() < 1


# ----------------------------------------------------------------------------- C41 review C: stage by stage
def _remint_plan(wallet, dec_min=(74 * E18 // 1000, 445 * E18 // 10), swap_min=224 * E18 // 10):
    """decrease + collect + burn + swap half the WBNB + mint, as txbuild.build_rebalance lays it out (WBNB/USDT)."""
    sw, u = 375 * E18 // 10000, 67 * E18
    calls = (Call(NPM, encode.enc_decrease(7, 10 ** 12, dec_min[0], dec_min[1], 2 ** 40)),
             Call(NPM, encode.enc_collect(7, wallet)), Call(NPM, encode.enc_burn(7)),
             Call(WBNB, encode.enc_approve(ROUTER, sw)),
             Call(ROUTER, encode.enc_exact_input_single(WBNB, USDT, 500, wallet, sw, swap_min)),
             Call(WBNB, encode.enc_approve(NPM, sw)), Call(USDT, encode.enc_approve(NPM, u)),
             Call(NPM, encode.enc_mint(WBNB, USDT, 500, -100, 100, sw, u, 0, 0, wallet, 2 ** 40)))
    return TxPlan("bsc", calls, "remint test", {
        "wallet": wallet, "decrease": {"amount0_min": dec_min[0], "amount1_min": dec_min[1], "token0": WBNB,
                                       "token1": USDT},
        "approvals": [{"token": WBNB, "spender": ROUTER, "amount": sw}, {"token": WBNB, "spender": NPM, "amount": sw},
                      {"token": USDT, "spender": NPM, "amount": u}]})


def _kinds_sent(g):
    return [r["kind"] for r in g.records() if r["event"] == "broadcast" and "kind" in r]


def test_plan_stages_cut_after_every_call_that_returns_principal():
    w = "0x" + "aa" * 20
    assert plan_stages(_remint_plan(w)) == [(0, 2), (2, 5), (5, 8)]
    assert plan_stages(_mint_plan(w, E18, E18)) == [(0, 3)]
    assert plan_stages(_exit_plan(w)) == [(0, 1)]                           # multicall holding the collect
    assert plan_stages(_swap_plan(w, WBNB, USDT, E18)) == [(0, 2)]


def test_a_remint_redeploys_its_own_exit_proceeds_after_they_are_verified(tmp_path):
    """$120 of new capital already out today. The remint's swap ($22.5) + mint ($89.5) gross $112: the whole-plan
    gross precheck refused it ($232 > $200) although the position's own $90 comes back in the plan's first stage."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    g.audit({"event": "broadcast", "spend_usd": 120.0, "tx_hash": "0xopen"})
    s.execute(_remint_plan(s.wallet))
    assert _kinds_sent(g)[:8] == ["decrease", "collect", "burn", "approve", "swap", "approve", "approve", "mint"]
    gas = sum(r.get("gas_usd_max", 0) for r in g.records() if r["event"] == "broadcast")
    assert g.returned_today() == pytest.approx(90 + 22.455)
    assert s.spent_today() == pytest.approx(120 + 22.5 + 89.5 + gas - 90 - 22.455)
    assert not any(r.get("event") == "refused" for r in g.records())


def test_unverified_exit_proceeds_stop_the_redeploy_before_it_is_sent(tmp_path):
    """The chain guarantees the decrease minimums, so the plan may start; but the collect's credit is only what the
    balance check verifies. Pruned state -> credit 0 -> the mint stage is refused before its first tx."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    g.audit({"event": "broadcast", "spend_usd": 120.0, "tx_hash": "0xopen"})
    fake.pruned = True
    with pytest.raises(CapExceeded, match="verified returns of calls 0-4"):
        s.execute(_remint_plan(s.wallet))
    assert "mint" not in _kinds_sent(g) and _kinds_sent(g)[:5] == ["decrease", "collect", "burn", "approve", "swap"]
    assert any(r.get("stage") == "plan_stage_caps" for r in g.records())


def test_a_plan_that_cannot_fit_even_with_its_guaranteed_returns_never_starts(tmp_path):
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    g.audit({"event": "broadcast", "spend_usd": 150.0, "tx_hash": "0xopen"})
    n = len(fake.sent)
    with pytest.raises(CapExceeded, match=r"calls 5-7.*guaranteed returns"):
        s.execute(_remint_plan(s.wallet, dec_min=(0, 0)))                    # no minimums declared: credit 0
    assert len(fake.sent) == n and _kinds_sent(g) == []


def test_per_tx_gross_cap_is_unchanged_inside_a_staged_plan(tmp_path):
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    p = _remint_plan(s.wallet)
    big = Call(NPM, encode.enc_mint(WBNB, USDT, 500, -100, 100, 375 * E18 // 10000, 90 * E18, 0, 0, s.wallet, 2 ** 40))
    p = TxPlan("bsc", p.calls[:7] + (big,), p.description, p.expected)        # a $112.5 mint after the exit
    with pytest.raises(CapExceeded, match="plan step 7: tx spend"):
        s.execute(p)
    assert len(fake.sent) == 0


# ----------------------------------------------------------------------------- review round 3: A and B
def test_fake_in_and_out_logs_of_the_same_token_credit_nothing(tmp_path):
    """C41 review A round 3: a tx logs 600 USDT in AND 600 USDT out of the wallet, neither real: the balance does not
    move. The old credit min(in, delta + out) = min(600, 0 + 600) took the fake out-log at face value and credited
    $600; the credit is never more than the pure balance rise."""
    clk = Clock(DAY0 + 3000)
    s, fake, g = _sender(tmp_path, clk)
    w = s.wallet
    fake.mine("0xf", [_xfer(USDT, POOL, w, 600 * E18), _xfer(USDT, w, POOL, 600 * E18)], block=730, effects=[])
    _old_tx(g, "0xf", "2026-10-19T00:50:00Z")
    assert s.reconcile_returns() == 1
    r = next(x for x in g.records() if x["event"] == "returned")
    assert r["returned_usd"] == 0.0 and r["logged_usd"] == pytest.approx(600.0)
    assert s.spent_today() == pytest.approx(0.0)


def test_a_legacy_tx_across_midnight_books_its_returns_on_its_spend_day(tmp_path):
    """C41 review B round 3 (the reviewer's repro): a pre-bid exit broadcast 10-19 23:59:50Z, mined 10-20 00:00:02Z,
    $89.82 back. The legacy records carry no block day; booking the return on the receipt day started 10-20 at
    -$89.82 and let $270 of mints through. A legacy tx books entirely on its spend (broadcast) day - also a `returned`
    record an older version already wrote under the receipt day."""
    clk = Clock(DAY1 + 60)
    s, fake, g = _sender(tmp_path, clk)
    w = s.wallet
    fake.mine("0xe", [_xfer(USDT, POOL, w, 8982 * E18 // 100)], block=740)
    _legacy_tx(g, "0xe", "2026-10-19T23:59:50Z", spend=0.01, mined_iso="2026-10-20T00:00:02Z")
    assert s.reconcile_returns() == 0                                        # not a 10-20 tx: nothing to book today
    g.audit({"event": "returned", "tx_hash": "0xe", "day": "2026-10-20", "returned_usd": 89.82})   # older booking
    assert g.returned_today() == 0.0 and s.spent_today() == pytest.approx(0.0)
    s.execute(_mint_plan(w, 45 * E18, 75 * E18 // 1000))
    s.execute(_mint_plan(w, 45 * E18, 75 * E18 // 1000))
    n = len(fake.sent)
    with pytest.raises(CapExceeded, match="daily"):
        s.execute(_mint_plan(w, 45 * E18, 75 * E18 // 1000))                 # $270 of new capital on 10-20
    assert len(fake.sent) == n
    clk.t = DAY0 + 3600 * 23                                                 # seen from 10-19: it is that day's
    assert SendGuard.booking_days(g.records())["0xe"] == "2026-10-19"


def test_legacy_booking_day_is_the_broadcast_before_its_sent_record():
    recs = [{"event": "broadcast", "desc": "x [0]", "iso": "2026-10-19T23:59:59Z", "tx_hash": None},
            {"event": "sent", "desc": "x [0]", "tx_hash": "0x1", "iso": "2026-10-20T00:00:01Z"},
            {"event": "mined", "tx_hash": "0x1", "iso": "2026-10-20T00:00:03Z", "status": 1},
            {"event": "sent", "desc": "y", "tx_hash": "0x2", "iso": "2026-10-20T00:05:00Z"},       # no broadcast record
            {"event": "broadcast", "tx_hash": "0x3", "iso": "2026-10-18T10:00:00Z"},              # hash up front
            {"event": "mined", "tx_hash": "0x4", "iso": "2026-10-20T01:00:00Z", "status": 1}]     # nothing on record
    d = SendGuard.booking_days(recs)
    assert d == {"0x1": "2026-10-19", "0x2": "2026-10-20", "0x3": "2026-10-18"}


# ----------------------------------------------------------------------------- C48: archive state for late verification
class ArchiveChain(LogChain):
    """The node prunes (like bsc-dataseed); the archive endpoint (Blast) still has the state, unless `archive_down`."""

    def __init__(self):
        super().__init__()
        self.archive_down = False
        self.archive_calls = 0

    def eth_call_archive(self, to, data, block):
        from lpbot.chain.rpc import RpcError
        self.archive_calls += 1
        if self.archive_down:
            raise RpcError("archive eth_call: unavailable")
        n = int(block["blockHash"], 16) if isinstance(block, dict) else block
        return "0x" + hex(self._bal(to.lower(), "0x" + data[-40:].lower(), n))[2:].rjust(64, "0")


def _archive_sender(tmp_path, clock):
    fake = ArchiveChain()
    fake.clock = clock
    key = PrivateKey(bytes.fromhex("42" * 32))
    g = SendGuard(tmp_path / "exec", Caps(), clock=clock)
    return Sender(fake, "bsc", LogBcast(key, fake, _logs_of), g, usd, armed=True, sleep=lambda s: None), fake, g


def _e11_today(g, fake, w):
    """The real E11 shape: exit multicall ($90.17 back) + swap ($40.50 back), $40.63 gross, broadcast 00:50Z."""
    fake.mine("0xa", [_xfer(USDT, POOL, w, 4920 * E18 // 100), _xfer(WBNB, POOL, w, 6825 * E18 // 100000)], block=500)
    fake.mine("0xb", [_xfer(USDT, POOL, w, 4050 * E18 // 100)], block=510, effects=[
        _xfer(USDT, POOL, w, 4050 * E18 // 100), _xfer(WBNB, w, POOL, 6825 * E18 // 100000)])
    _legacy_tx(g, "0xa", "2026-10-19T00:50:00Z", spend=0.0)
    _legacy_tx(g, "0xb", "2026-10-19T00:50:25Z", spend=40.63)


def test_pruned_node_falls_back_to_the_archive_endpoint(tmp_path):
    clk = Clock(DAY0 + 7 * 3600)
    s, fake, g = _archive_sender(tmp_path, clk)
    fake.pruned = True
    _e11_today(g, fake, s.wallet)
    assert s.reconcile_returns() == 2
    got = {r["tx_hash"]: r for r in g.records() if r["event"] == "returned"}
    assert got["0xa"]["unverified"] == [] and set(got["0xa"]["archive"]) == {USDT, WBNB}
    # Scheme C: the WBNB from the exit has already been sold; its latest balance is zero, so no late credit for it.
    assert got["0xa"]["returned_usd"] == pytest.approx(49.2) and got["0xb"]["returned_usd"] == pytest.approx(40.5)
    assert s.spent_today() == pytest.approx(40.63 - 89.7) and s.spent_today() + 2 * 90 <= 200


def test_an_unverified_booking_is_rechecked_and_superseded(tmp_path):
    """The live ledger of 10-19: the E11 returns were booked at $0 (unverified, no archive yet). A re-check reads the
    archive and its record supersedes the $0 one; the credit is still capped at the real balance rise."""
    clk = Clock(DAY0 + 7 * 3600)
    s, fake, g = _archive_sender(tmp_path, clk)
    fake.pruned, fake.archive_down = True, True
    _e11_today(g, fake, s.wallet)
    assert s.reconcile_returns() == 2 and g.returned_today() == 0.0          # fail closed, as deployed
    assert s.spent_today() + 2 * 90 > 200
    fake.archive_down = False
    assert s.reconcile_returns() == 0                                        # spaced: not within 10 min
    clk.t += 601
    assert s.reconcile_returns() == 2
    assert g.returned_today() == pytest.approx(89.7) and s.spent_today() + 2 * 90 <= 200
    assert s.reconcile_returns() == 0                                        # verified now: never re-checked again
    rec = [r for r in g.records() if r["event"] == "returned" and r["tx_hash"] == "0xa"]
    assert [r.get("recheck", 0) for r in rec] == [0, 1] and rec[-1]["archive"]


def test_rechecks_are_bounded_and_never_exceed_the_balance_rise(tmp_path):
    clk = Clock(DAY0 + 7 * 3600)
    s, fake, g = _archive_sender(tmp_path, clk)
    fake.pruned, fake.archive_down = True, True
    w = s.wallet
    fake.mine("0xf", [_xfer(USDT, POOL, w, 600 * E18), _xfer(USDT, w, POOL, 600 * E18)], block=730, effects=[])
    _legacy_tx(g, "0xf", "2026-10-19T00:50:00Z", spend=0.0)
    for _ in range(6):
        s.reconcile_returns()
        clk.t += 601
    rec = [r for r in g.records() if r["event"] == "returned"]
    assert len(rec) == 1 + Sender.RECHECKS                                    # first booking + 3 re-checks, then stop
    fake.archive_down = False
    clk.t += 601
    assert s.reconcile_returns() == 0
    _legacy_tx(g, "0xg", "2026-10-19T01:00:00Z", spend=0.0)
    fake.mine("0xg", [_xfer(USDT, POOL, w, 600 * E18), _xfer(USDT, w, POOL, 600 * E18)], block=740, effects=[])
    assert s.reconcile_returns() == 1
    r = [x for x in g.records() if x["event"] == "returned" and x["tx_hash"] == "0xg"][-1]
    assert r["returned_usd"] == 0.0 and r["unverified"] == [] and r["archive"] == [USDT]     # fake logs: still $0
