"""P2-3: idle checks stay in bounded diagnostics; actions retain their complete receipts."""
from dataclasses import asdict

import pytest

from test_c100_mint_exit_cap import POOL, T0
from test_p1_management import connect_usdt, managed_engine, move, primary


@pytest.mark.parametrize("checks", [10, 2000])
def test_static_decisions_do_not_grow_with_check_count(tmp_path, checks):
    eng = managed_engine(tmp_path, arms=("primary", "strict"), scales={"k1000": 1000, "dust": 50})
    eng.run_until(T0 + checks * 300)
    books = len(eng.ledger.books)
    assert len(eng.decisions) == 2 * books  # open plus first hold state, regardless of how many checks follow
    assert len(eng.ledger.entries) == books
    assert eng.management_stats.counts["checks"] == (checks + 1) * books
    assert eng.management_stats.counts["holds"] == checks * books
    assert len(eng._management._decision_state) == books
    assert len(eng.management_stats.samples) <= 1000


@pytest.mark.parametrize("reason", ["wait", "payback", "cap"])
def test_continuous_same_refusal_has_one_decision_no_ledger_and_exact_counts(tmp_path, monkeypatch, reason):
    eng = managed_engine(tmp_path, arms=("primary", "strict"), rules={"remint": {
        "oor_wait_s": 10 ** 9 if reason == "wait" else 0, "payback_max_h": 24}})
    eng.run_until(T0)
    if reason == "cap":
        monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 0)
    move(eng, 1000, T0 + 1)
    eng.run_until(T0 + 1500 * 300)
    books = len(eng.ledger.books)
    assert len(eng.decisions) == 2 * books
    assert [row["trigger"] for row in eng.decisions if row.get("outcome", "").startswith("refused:")] == [reason] * books
    assert len(eng.ledger.entries) == books and all(entry.kind == "open" for entry in eng.ledger.entries)
    assert eng.management_stats.counts["refused_" + reason] == 1500 * books
    assert eng.management_stats.counts["checks"] == 1501 * books
    assert len(eng.management_stats.samples) == 1000
    assert all(book.n_remint == 0 for book in eng.ledger.books.values())


def test_refusal_reason_changes_and_intervening_hold_are_logged_per_book(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path, rules={"remint": {"oor_wait_s": 600, "payback_max_h": 24}})
    eng.run_until(T0)
    move(eng, 1000, T0 + 1)
    for offset in (300, 600, 900, 1200):
        eng._management.check_slot("main", T0 + offset)
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 0)
    for offset in (1500, 1800):
        eng._management.check_slot("main", T0 + offset)
    monkeypatch.setattr(eng, "_dyn_cap", lambda *args, **kwargs: 1000)
    eng._management.check_slot("main", T0 + 2100)
    move(eng, 0, T0 + 2101)
    for offset in (2400, 2700):
        eng._management.check_slot("main", T0 + offset)
    move(eng, 1000, T0 + 2701)
    eng._management.check_slot("main", T0 + 3000)
    assert [row["trigger"] for row in eng.decisions] == ["management_open", "wait", "payback", "cap", "payback", "management_check", "wait"]
    assert [row["ts"] - T0 for row in eng.decisions] == [0, 300, 900, 1500, 2100, 2400, 3000]
    assert len(eng.ledger.entries) == 1


def test_in_range_price_and_sigma_numbers_do_not_create_new_hold_states(tmp_path):
    eng = managed_engine(tmp_path)
    eng.run_until(T0)
    for index, tick in enumerate((0, 20, -20, 40, -40) * 20, 1):
        move(eng, tick, T0 + index * 300)
        eng._management.check_slot("main", T0 + index * 300)
    assert [row["action"] for row in eng.decisions] == ["open", "hold"]
    assert eng.management_stats.counts["holds"] == 100


@pytest.mark.parametrize("blocked", ["kill", "slot_line"])
def test_held_and_cooldown_checks_are_coalesced_too(tmp_path, blocked):
    eng = managed_engine(tmp_path)
    eng.run_until(T0)
    if blocked == "slot_line":
        eng.ks.trigger_exit("main", T0, "slot_line", 1, 2, hold=True, cooldown=False)
    else:
        eng.ks.trigger_exit(POOL, T0, "usd_stop", 1, 2)
    for index in range(1, 1001):
        eng._management.check_slot("main", T0 + index * 60)
    assert len(eng.decisions) == 2
    assert eng.decisions[-1]["action"] == "blocked" and eng.decisions[-1]["trigger"] == blocked
    assert len(eng.ledger.entries) == 1
    assert eng.management_stats.counts["refused_" + blocked] == 1000


@pytest.mark.parametrize("state", ["pending", "idle"])
def test_repeated_missing_sigma_holds_do_not_use_verbose_legacy_path(tmp_path, state):
    eng = managed_engine(tmp_path)
    if state == "idle":
        eng.run_until(T0)
        eng._exit_pool(POOL, T0 + 1, "test_exit")
    eng.sigma_fallback[POOL] = None
    before = len(eng.decisions), len(eng.ledger.entries)
    for index in range(1, 501):
        eng._management.check_slot("main", T0 + index * 300)
    assert len(eng.decisions) == before[0] + 1 and len(eng.ledger.entries) == before[1]
    assert eng.management_stats.counts["holds"] == 500


def test_failed_entry_attempts_do_not_leave_rejected_ledger_rows(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path)
    book = primary(eng)
    def broken(*args, **kwargs):
        raise ValueError("entry quote unavailable")
    monkeypatch.setattr(eng.ctx[POOL].rp, "quote", broken)
    # Before C100's own since, this reaches open_wallet and gets a real entry refusal.
    for index in range(5):
        eng._management.check_slot("main", T0 + index * 300)
    assert book.state == "pending" and book.n_rejected == 5
    assert len(eng.decisions) == 1 and not eng.ledger.entries
    assert eng.management_stats.counts["refused_execution"] == 5


def test_execution_refusal_logs_changed_cause_but_not_changing_slippage_numbers(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path)
    ctx = eng.ctx[POOL]
    original = ctx.rp.quote
    def broken(*args, **kwargs):
        raise ValueError("entry quote unavailable")
    monkeypatch.setattr(ctx.rp, "quote", broken)
    eng._management.check_slot("main", T0)
    monkeypatch.setattr(ctx.rp, "quote", original)
    for index, cap in enumerate((-1, -2, -3), 1):
        eng.ledger.slippage_cap_bps = cap
        eng._management.check_slot("main", T0 + index * 300)
    assert [row["refusal_cause"] for row in eng.decisions] == ["swap cannot be fully quoted", "slippage"]
    assert not eng.ledger.entries and primary(eng).n_rejected == 4
    assert eng.management_stats.counts["refused_execution"] == 4


def test_repeated_cash_restore_refusals_do_not_leave_ledger_or_spend_cash(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    connector = connect_usdt(eng)
    eng.run_until(T0)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    book = primary(eng)
    before = asdict(book), len(eng.ledger.entries), len(eng.decisions)
    def broken(*args, **kwargs):
        raise ValueError("reverse quote unavailable")
    monkeypatch.setattr(connector.rp, "quote", broken)
    for index in range(1, 1001):
        eng._management.check_slot("main", T0 + index * 300)
    assert asdict(book) == before[0]
    assert len(eng.ledger.entries) == before[1] and len(eng.decisions) == before[2] + 1
    assert eng.management_stats.counts["refused_cash_restore"] == 1000


def test_restore_execution_failure_keeps_unsold_details_without_spending_or_log_growth(tmp_path, monkeypatch):
    eng = managed_engine(tmp_path, rules={"exit_asset": {"main": "usdt"}})
    connector = connect_usdt(eng)
    eng.run_until(T0)
    eng._exit_pool(POOL, T0 + 1, "test_exit")
    book = primary(eng)
    before = asdict(book), len(eng.ledger.entries), len(eng.decisions)
    quote, restore = connector.rp.quote, eng.ledger.restore_quote
    calls, rejected = 0, []
    reason = "reverse USDT conversion cannot be fully quoted"
    expected = {"token": book.cash.token.address, "amount": book.cash.amount, "reason": reason}

    def fail_execution(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls % 2 == 0:
            raise ValueError("synthetic second-quote execution failure")
        return quote(*args, **kwargs)  # The first connector quote (the read-only preflight) succeeds.

    def capture_rejection(*args, **kwargs):
        entry = restore(*args, **kwargs)
        assert entry.kind == "restore_quote_rejected"
        # Also exercise a changed domain cause after two identical refusals.
        if len(rejected) == 2:
            entry.data["unsold"]["reason"] = "synthetic changed reverse-conversion cause"
        rejected.append(entry)
        return entry

    monkeypatch.setattr(connector.rp, "quote", fail_execution)
    monkeypatch.setattr(eng.ledger, "restore_quote", capture_rejection)
    for index in range(1, 4):
        eng._management.check_slot("main", T0 + index * 300)
        assert calls == 2 * index and asdict(book) == before[0]
        assert len(eng.ledger.entries) == before[1]
        assert len(eng.decisions) == before[2] + (1 if index <= 2 else 2)
        payload = {**expected, "reason": reason if index <= 2 else "synthetic changed reverse-conversion cause"}
        decision, sample = eng.decisions[-1], eng.management_stats.samples[-1]
        assert decision["unsold"] == sample["unsold"] == payload
        assert decision["execution_reason"] == sample["execution_reason"] == payload["reason"]
        assert decision["refusal_cause"] == payload["reason"]
        assert sample["decision_logged"] is (index != 2)
        # The popped receipt is no longer authoritative; later mutation must not corrupt the retained evidence.
        rejected[-1].data["unsold"].update(token="changed", amount=0, reason="changed")
        assert decision["unsold"] == sample["unsold"] == payload
    assert eng.management_stats.counts["refused_execution"] == 3


def test_real_remints_exits_and_reentries_are_always_logged_and_reset_coalescing(tmp_path):
    eng = managed_engine(tmp_path, rules={"remint": {"oor_wait_s": 0, "payback_max_h": None}})
    eng.run_until(T0)
    for index in range(1, 4):
        move(eng, index * 1000, T0 + index * 300)
        eng._management.check_slot("main", T0 + index * 300)
    assert [entry.kind for entry in eng.ledger.entries] == ["open", "remint", "remint", "remint"]
    assert len([row for row in eng.decisions if row["action"] == "remint"]) == 3
    for index in range(4, 7):
        eng._exit_pool(POOL, T0 + index * 300 - 1, "test_exit")
        eng._management.check_slot("main", T0 + index * 300)
    assert len([entry for entry in eng.ledger.entries if entry.kind == "exit"]) == 3
    assert len([entry for entry in eng.ledger.entries if entry.kind == "reenter"]) == 3
    assert len([row for row in eng.decisions if row["action"] == "exit"]) == 3
    assert len([row for row in eng.decisions if row.get("outcome") == "reenter"]) == 3


def test_log_coalescing_has_no_effect_on_money_positions_or_risk(tmp_path, monkeypatch):
    concise = managed_engine(tmp_path / "concise", rules={"remint": {"oor_wait_s": 0, "payback_max_h": 24}})
    verbose = managed_engine(tmp_path / "verbose", rules={"remint": {"oor_wait_s": 0, "payback_max_h": 24}})
    class NeverEqual:
        def get(self, key):
            return None
        def __setitem__(self, key, value):
            pass
        def pop(self, key, default=None):
            return default
    monkeypatch.setattr(verbose._management, "_decision_state", NeverEqual())
    for eng in (concise, verbose):
        eng.run_until(T0 + 900)
        move(eng, 1000, T0 + 901)
        eng.run_until(T0 + 300 * 100)
    assert len(concise.decisions) == 3 and len(verbose.decisions) == 101
    assert {key: asdict(book) for key, book in concise.ledger.books.items()} == {key: asdict(book) for key, book in verbose.ledger.books.items()}
    assert concise.kill_log == verbose.kill_log and concise.slot_active_history == verbose.slot_active_history
    assert concise.ledger.entries == verbose.ledger.entries


def test_split_replay_preserves_coalesced_transitions_and_counters(tmp_path):
    whole = managed_engine(tmp_path / "whole", rules={"remint": {"oor_wait_s": 0, "payback_max_h": 24}})
    split = managed_engine(tmp_path / "split", rules={"remint": {"oor_wait_s": 0, "payback_max_h": 24}})
    for eng in (whole, split):
        eng.run_until(T0)
        move(eng, 1000, T0 + 1)
    whole.run_until(T0 + 1000 * 300)
    for index in (1, 55, 99, 1000):
        split.run_until(T0 + index * 300)
    assert whole.fingerprint() == split.fingerprint()
    assert whole._management._decision_state == split._management._decision_state
    assert whole.management_stats == split.management_stats
