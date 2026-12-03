"""P1-T5: mixed rollout preserves the disabled slot's legacy money path."""
from dataclasses import asdict
from copy import deepcopy
import hashlib
import json

import pytest
import yaml

from lpbot.paper import PaperEngine
from lpbot.ops.runner import PaperRunner
from lpbot.types import KillLevel
from test_c100_mint_exit_cap import iso
from test_wp6_paper import DAY, PA, PB, PC, T0, SynthSource, _synth_cfg, _synth_pool

PD = "bsc:0x" + "d" * 40
SLOTS = ("main", "satellite", "stock")


def scenario(tmp_path, management):
    """Existing crash / kill-switch / reentry scenario, with a rotating paper satellite added."""
    cfg = _synth_cfg(tmp_path)
    targets = yaml.safe_load((cfg / "targets.yaml").read_text())
    targets["slots"]["main"]["cap_share"] = .45
    targets["slots"]["stock"]["cap_share"] = .25
    targets["slots"]["satellite"] = {"cap_share": .3, "class": "meme", "active": PD, "backups": []}
    targets["dust_allocation_usd"] = {slot: 50 for slot in SLOTS}
    (cfg / "targets.yaml").write_text(yaml.safe_dump(targets))
    strategy = yaml.safe_load((cfg / "strategy.yaml").read_text())
    strategy["management"] = management
    (cfg / "strategy.yaml").write_text(yaml.safe_dump(strategy))
    source = SynthSource(steps=12 * 48)
    source.p[PD] = _synth_pool(PD, "0x" + "d4" * 20, 4, 12 * 48, None, pingpong=True)
    return PaperEngine(cfg, source, arms=["primary", "k2"], kill_every=3600,
                       sigma_fallback={pool: .007 for pool in source.pools()})


def json_bytes(value):
    # Fingerprints use tuple dictionary keys; encode those deterministically without losing any values.
    def normalize(item):
        if isinstance(item, dict):
            return {str(k): normalize(v) for k, v in item.items()}
        if isinstance(item, (tuple, list)):
            return [normalize(v) for v in item]
        return item
    return json.dumps(normalize(value), sort_keys=True, separators=(",", ":")).encode()


def live_target(eng):
    runner = object.__new__(PaperRunner)
    runner.engine, runner.clock = eng, lambda: T0 + 12 * DAY
    return runner.live_target()


def main_view(eng):
    return {
        "decisions": [d for d in eng.decisions if d["key"][0] == "main"],
        "ledger": [asdict(e) for e in eng.ledger.entries if e.key.slot == "main"],
        "marks": [(tuple(key), [asdict(m) for m in b.marks]) for key, b in eng.ledger.books.items() if key.slot == "main"],
        "kill": [asdict(e) for e in eng.kill_log if e.slot is None or e.slot in eng.members["main"]],
        "active": [h for h in eng.slot_active_history if h["slot"] == "main"],
        "live_target": live_target(eng),
    }


def test_main_disabled_matches_master_json_with_other_slots_managed(tmp_path):
    baseline = scenario(tmp_path / "off", {"since": None})
    mixed = scenario(tmp_path / "mixed", {"since": iso(T0), "slots": {"main": {"enabled": False}},
                       "remint": {"payback_max_h": None}, "usd_stop": {"enabled": True},
                       "slot_ledger_line": {"enabled": True}, "exit_asset": "usdt"})
    for hour in range(11 * 24 + 1):
        for eng in (baseline, mixed):
            eng.run_until(T0 + hour * 3600)
        assert json_bytes(live_target(mixed)) == json_bytes(live_target(baseline))
    reference = json_bytes(main_view(baseline))
    assert json_bytes(main_view(mixed)) == reference
    # Captured independently with src/config from master 53698cb (macOS arm64 & Linux x86_64 libm float parity).
    assert hashlib.sha256(reference).hexdigest() in {
        "2eaf604a3ed7b2da0dd99155456b02a2e3fcdbfae5b5631b80815987563b6e46",  # macOS arm64
        "41fdbef0ad7da52d319ecf537a4a6c35238583f05d5b8f322321d942239b7cb0",  # Linux x86_64
    }
    assert any(e.key.slot == "main" and e.kind == "reenter" for e in baseline.ledger.entries)
    assert any(h["slot"] == "main" and h["reason"] == "kill_exit" for h in baseline.slot_active_history)
    assert not baseline.ks.halted and not mixed.ks.halted
    manager = mixed._management
    assert set(manager.lines) == set(manager.next_check) == set(manager.last_check) == {"satellite", "stock"}
    assert {key.slot for key in manager.trails} == {"satellite", "stock"}
    assert {key.slot for key in manager.episodes} == {"satellite", "stock"}
    assert all(key.slot != "main" for key in manager._decision_state)
    assert {row["slot"] for row in mixed.management_stats.samples} == {"satellite", "stock"}
    assert all(row["slot"] != "main" for row in mixed.management_stats.samples)
    assert all(b.key.slot != "main" for books in manager.by_pool.values() for b in books)
    assert all(not row.get("trigger", "").startswith("management") for row in main_view(mixed)["decisions"])
    # Owner status also supports slots with no management line state.
    runner = object.__new__(PaperRunner)
    runner.engine, runner.dir = mixed, tmp_path
    assert runner._owner_status()["held_slots"] == {}


@pytest.mark.parametrize("since", [None, iso(T0)])
def test_all_slots_disabled_matches_master_full_json_fingerprint(tmp_path, since):
    baseline = scenario(tmp_path / "off", {"since": None})
    disabled = scenario(tmp_path / "disabled", {"since": since, "slots": {s: {"enabled": False} for s in SLOTS},
                           "usd_stop": {"enabled": True}, "slot_ledger_line": {"enabled": True}, "exit_asset": "usdt"})
    for eng in (baseline, disabled):
        eng.run_until(T0 + 11 * DAY)
    reference = json_bytes(baseline.fingerprint())
    assert json_bytes(disabled.fingerprint()) == reference
    assert hashlib.sha256(reference).hexdigest() in {
        "1f160abf04b0a84442fd876523bf0107bbeda226af9fc75c768152ff1f507bf1",  # macOS arm64
        "3807b57d5d0bb875e5397a4a87f335a9583821f038691bfaa32465447dd2001d",  # Linux x86_64
    }
    assert disabled._management is None and "management" not in disabled._timers
    assert disabled.management_stats.total == 0


def test_default_enabled_and_explicit_true_keep_existing_managed_fingerprint(tmp_path):
    default = scenario(tmp_path / "default", {"since": iso(T0)})
    explicit = scenario(tmp_path / "explicit", {"since": iso(T0), "slots": {s: {"enabled": True} for s in SLOTS}})
    for eng in (default, explicit):
        eng.run_until(T0 + DAY)
    reference = json_bytes(default.fingerprint())
    assert json_bytes(explicit.fingerprint()) == reference
    assert hashlib.sha256(reference).hexdigest() in {
        "ee046eeda6e497d04e52f77a49c5609f016884ad10fa02de80dacc2d8e4587df",  # macOS arm64
        "33a15cdc32fa0752756537fdc03330c978a801e8cb56d30b19d5cb25615b22c7",  # Linux x86_64
    }


@pytest.mark.parametrize("since", [None, iso(T0)])
@pytest.mark.parametrize("overrides,match", [
    ({"maim": {"enabled": False}}, "unknown slot.*maim"),
    *[({"main": {"enabled": value}}, r"management.slots.main.enabled must be a bool")
      for value in (None, 0, 1, "false", [], {})],
])
def test_slot_switch_rejects_typos_and_non_bool_even_before_activation(tmp_path, since, overrides, match):
    with pytest.raises(ValueError, match=match):
        scenario(tmp_path, {"since": since, "slots": overrides})


@pytest.mark.parametrize("kind", ["c100_open", "c100_idle", "c101"])
@pytest.mark.parametrize("enforced", [False, True])
@pytest.mark.parametrize("delayed", [False,True])
def test_disabled_main_keeps_original_c100_c101_counterexamples(tmp_path, kind, enforced, delayed):
    from dataclasses import replace
    from test_c100_mint_exit_cap import AT, POOL, act, engine
    from test_c101_quote_coverage import astra

    def build(path, mixed):
        if kind == "c101":
            seed, book, ctx = astra(path, AT if enforced else None)
        else:
            seed, book, ctx = engine(path, state=kind.removeprefix("c100_"), since=AT if enforced else None)
        source = seed.source
        metas = {POOL: source.pool, PD: replace(source.pool, address=PD.split(":")[1])}
        source.pools = lambda: list(metas)
        source.meta = lambda key: metas[key]
        seed.targets_cfg["slots"]["stock"] = {"cap_share": .1, "class": "stock", "active": PD, "backups": []}
        seed.strategy_cfg["management"] = {"since": iso(T0) if mixed else None,
                                             "slots": {"main": {"enabled":True,"since":iso(T0+100*DAY)} if delayed else {"enabled": False}}}
        for name, data in (("targets", seed.targets_cfg), ("strategy", seed.strategy_cfg), ("risk", seed.risk_cfg)):
            (seed.cfg_dir / f"{name}.yaml").write_text(yaml.safe_dump(data))
        eng = PaperEngine(seed.cfg_dir, source, scales={"k1000": {"main": 1000, "stock": 100}},
                          arms=["primary"], sigma_fallback={POOL: .01, PD: .01}, apply_static_caps=False)
        eng.ledger.slippage_cap_bps = seed.ledger.slippage_cap_bps
        # Preserve the exact old counterexample position / uncovered bitmap, with callbacks bound to the new engine.
        copied_book, virtual = deepcopy((book, ctx.rp._virtual))
        eng.ledger.books[book.key] = copied_book
        eng.ctx[POOL].rp._virtual = virtual
        eng.ledger.entries = deepcopy(seed.ledger.entries)
        eng.ctx[POOL].rp.ticks = deepcopy(ctx.rp.ticks)
        return eng, eng.ledger.books[book.key], eng.ctx[POOL]

    off, old_book, old_ctx = build(tmp_path / "off", False)
    mixed, book, ctx = build(tmp_path / "mixed", True)
    old_result = act(off, old_book, old_ctx)
    result = act(mixed, book, ctx)
    assert json_bytes(result) == json_bytes(old_result)
    assert json_bytes(main_view(mixed)) == json_bytes(main_view(off))
    assert asdict(book) == asdict(old_book)
    assert list(mixed.quote_coverage_misses) == list(off.quote_coverage_misses)
    if kind == "c101":
        assert result["outcome"] == ("refused: cap" if enforced else "open")
        assert mixed.quote_coverage_misses
    else:
        expected = "reenter" if kind == "c100_idle" else ("remint" if enforced else "refused: cap")
        assert result["outcome"] == expected
    assert mixed._management is not None and mixed.management_stats.total == 0
    assert not mixed._management.episodes and not mixed._management.trails


@pytest.mark.parametrize("route", ["owner", "kill_exit", "rotate", "weekly"])
def test_disabled_slot_has_no_management_hold_on_any_switch_route(tmp_path, monkeypatch, route):
    from lpbot.paper import engine as module
    from lpbot.paper.engine import ROTATION_DEFAULTS
    baseline = scenario(tmp_path / "off", {"since": None})
    mixed = scenario(tmp_path / "mixed", {"since": iso(T0), "slots": {"main": {"enabled": False}}})
    for eng in (baseline, mixed):
        eng.run_until(T0)
        # A stale logical hold must not turn into a new management gate for a disabled slot.
        eng.ks.trigger_exit("main", T0, "test_hold", 0, 1, hold=True, cooldown=False)
        assert eng._eligible("main", PB, T0 + 1)
        if route == "kill_exit":
            eng._switch_after_kill(eng.slot_by_name["main"], T0 + 1)
        elif route == "rotate":
            eng.rotation = {"main": {**ROTATION_DEFAULTS, "enabled": True, "cost_scale": "k1000"}}
            monkeypatch.setattr(module, "rotation_decision", lambda *args: (PB, "rotate", {}))
            eng._on_rotate(T0 + 1)
        elif route == "weekly":
            monkeypatch.setattr(module, "switch_decision", lambda *args: PB)
            eng._on_week(T0 + 1)
        else:
            eng.switch_slot("main", PB, T0 + 1, "owner")
        assert eng.active_pool("main") == PB
    assert json_bytes(main_view(mixed)) == json_bytes(main_view(baseline))
    assert all(row.get("slot") != "main" for row in mixed.management_stats.samples)


def test_disabled_main_keeps_shared_portfolio_halt_and_physical_exit(tmp_path):
    eng = scenario(tmp_path, {"since": iso(T0), "slots": {"main": {"enabled": False}}})
    eng.run_until(T0)
    # Shared accounting includes all active slots, even the disabled one; a global halt still exits every book.
    expected = sum(eng._slot_equity(slot, eng.risk_scale, "primary", T0) for slot in SLOTS)
    eng.ks._peak = expected * 2
    eng._timers["kill"] = T0 + 1
    eng.run_until(T0 + 1)
    assert eng.ks.halted and eng._port_eq[-1][1] == pytest.approx(expected)
    assert all(b.state == "idle" for b in eng.ledger.books.values())
    assert all(eng.ks.level(pool, eng.now) == KillLevel.HALT_ALL for pool in eng.slot_pools)
    exits = [e for e in eng.ledger.entries if e.kind == "exit"]
    assert {e.key.slot for e in exits} == set(SLOTS)
    assert all(e.data["trigger"] == "portfolio_drawdown_halt" for e in exits)
    assert all(row.get("slot") != "main" for row in eng.management_stats.samples)
