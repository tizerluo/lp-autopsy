"""Evidence must preserve all economic state and use actual event intervals."""
from copy import deepcopy
import importlib.util
from pathlib import Path


spec = importlib.util.spec_from_file_location("payback_replay", Path(__file__).parents[1] / "scripts" / "payback_replay.py")
payback = importlib.util.module_from_spec(spec)
spec.loader.exec_module(payback)


def test_full_fingerprint_keeps_all_arms_and_retention_and_risk():
    fp = {"books": {("main", "pool", arm, scale): {"money": 2 ** 150 + 1}
                    for arm in payback.ALL_ARMS for scale in ("dust", "k1000")},
          "ledger": [(1, ("main", "pool", "k10", "dust"), "exit", {})],
          "management": {"trails": {("main", "pool", "primary", "dust"):
                          {"segments": [(1, 2, "out")], "fees": [(1, .1)]}}, "lines": {"main": {"held": True}}},
          "wide_trails": {"k10": 123}, "owner": {"halted": True}}
    assert payback.all_fingerprint(fp) == fp
    changed = deepcopy(fp)
    changed["management"]["trails"][("main", "pool", "primary", "dust")]["fees"] = []
    assert payback.first_mismatch(payback.plain(fp), payback.plain(changed)) is not None


def test_status_projection_removes_only_new_scale_fields():
    status = {"slots": {"main": {"position": {"tick_lower": 1}, "in_range": True,
        "last_decision": {"old": True}, "scales": {"dust": {"net": 99, "position": None,
        "in_range": False, "last_decision": {"new": True}}}}}, "wide_shadow": {"k10": "keep"}}
    before = deepcopy(status)
    projected = payback.status_old_fields(status)
    assert projected["slots"]["main"]["scales"]["dust"] == {"net": 99}
    assert projected["slots"]["main"]["position"] == {"tick_lower": 1}
    assert projected["slots"]["main"]["in_range"] is True
    assert projected["slots"]["main"]["last_decision"] == {"old": True}
    assert projected["wide_shadow"] == status["wide_shadow"]
    assert status == before


def test_exact_oor_episodes_clip_and_remint_even_unchanged_range():
    intervals = payback.OutOfRangeIntervals(100, 1000)
    intervals.observe("dust", 100, "position1", True)
    intervals.observe("dust", 123, "position1", True)
    intervals.observe("dust", 167, "position1", False)
    intervals.observe("dust", 201, "position1", True)
    intervals.observe("dust", 242, "position2", True)
    intervals.observe("dust", 300, None, False)
    intervals.observe("dust", 990, "position3", True)
    summary = intervals.finish()
    assert summary["dust"] == {"total_s": 67 + 41 + 58 + 10, "max_s": 67}
    assert summary["k1000"] == {"total_s": 0, "max_s": 0}
    assert [(r["start"], r["end"]) for r in intervals.intervals] == [(100, 167), (201, 242), (242, 300), (990, 1000)]


def test_same_target_id_paper_change_is_evidence(tmp_path):
    old, new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    row = {"target": {"id": "same", "paper": {"equity": 90.1, "fees": .001}}}
    old.write_bytes(payback.encoded(row))
    row["target"]["paper"]["fees"] = .002
    new.write_bytes(payback.encoded(row))
    assert payback.compare_file(old, new)["path"] == "$.target.paper.fees"


def test_engine_fork_isolates_money_risk_and_virtual_positions(tmp_path):
    from test_wide_shadow import engine
    from test_c100_mint_exit_cap import T0
    original = engine(tmp_path)
    original.run_until(T0 + 3600)
    copied = payback.clone_engine(original)
    before = payback.encoded(original.fingerprint())
    assert copied.source is original.source
    assert copied.ledger.by_pos_id is not original.ledger.by_pos_id
    key = next(iter(copied.ledger.books))
    assert copied.ledger.by_pos_id[copied.ledger.books[key].pos_id] is copied.ledger.books[key]
    copied.ledger.books[key].gas += .05
    copied.ks._peak += 1
    copied._management.config['main']['remint']['payback_max_h'] = 48
    assert payback.encoded(original.fingerprint()) == before
    assert copied._management.config is not original._management.config


def test_forked_tail_matches_independent_whole_simulation(tmp_path):
    from test_wide_shadow import engine
    from test_c100_mint_exit_cap import T0
    split = engine(tmp_path / 'split')
    whole = engine(tmp_path / 'whole')
    split.run_until(T0 + 713)
    forked = payback.clone_engine(split)
    forked.run_until(T0 + 3501)
    whole.run_until(T0 + 3501)
    assert payback.encoded(forked.fingerprint()) == payback.encoded(whole.fingerprint())


def test_historical_override_preserves_original_global_slot_lifecycle(tmp_path):
    """An explicit since must not reset an old global slot's warm-up history."""
    from test_p1_management import managed_engine
    from test_c100_mint_exit_cap import T0, iso
    # The small fixture has one slot named main. It stands for the unchanged
    # global satellite; the helper accepts its actual production slot name.
    original = managed_engine(tmp_path / 'original', rules={'since': iso(T0 + 1800)})
    shifted = managed_engine(tmp_path / 'shifted', rules={'since': iso(T0),
        'slots': {'main': {'since': iso(T0 + 1800)}}})
    assert shifted._management.deferred == {'main'}
    payback.preserve_global_lifecycle(shifted, 'main')
    for ts in (T0, T0 + 713, T0 + 1800, T0 + 2100):
        original.run_until(ts)
        shifted.run_until(ts)
        old, new = original.fingerprint(), shifted.fingerprint()
        # The globally moved research timestamp is intentional metadata; all
        # unchanged slot money, episodes, trails, timers and actions must match.
        for fp in (old, new):
            fp.get('management', {}).pop('since', None)
        assert payback.encoded(old) == payback.encoded(new)
        assert original._management.adopted == shifted._management.adopted == set()
        assert payback.encoded(original._management.episodes) == payback.encoded(shifted._management.episodes)


def test_historical_first_funding_includes_recorded_initial_costs(tmp_path):
    from test_p1_management import managed_engine
    from test_c100_mint_exit_cap import T0
    original = managed_engine(tmp_path, scales={'k1000': 1000, 'dust': 90})
    original.run_until(T0)
    window = payback.ResearchWindow(T0, T0 + 1)
    window.start_at(original)
    original.run_until(T0 + 1)
    result = window.finish(original)
    for scale, funding in window.funding.items():
        initial = funding['recorded_mark']
        assert result[scale]['costs'] == initial.costs > 0
        assert result[scale]['total'] == initial.equity - funding['principal_usd'] < 0
        assert result[scale]['net'] == initial.equity - initial.hodl
    assert set(window.funding) == {'dust', 'k1000'}


def test_oos_post_timer_start_excludes_preexisting_initial_funding(tmp_path):
    from test_p1_management import managed_engine
    from test_c100_mint_exit_cap import T0
    original = managed_engine(tmp_path, scales={'k1000': 1000, 'dust': 90})
    original.run_until(T0 + 713)
    window = payback.ResearchWindow(T0 + 713, T0 + 714)
    window.start_at(original)
    original.run_until(T0 + 714)
    result = window.finish(original)
    assert window.funding == {}
    assert all(row['costs'] == 0 and row['total'] == 0 for row in result.values())


def test_demo_comparison_keeps_same_id_paper_change_and_unmatched_boundary(tmp_path):
    old, new = tmp_path / 'old.jsonl', tmp_path / 'new.jsonl'
    common = {'ts': 100, 'boundary': 'timer', 'timer': 'management',
              'target': {'id': 'same', 'engine_now': 100, 'wall': 100, 'paper': {'equity': 90.1}}}
    old.write_bytes(payback.encoded(common))
    changed = deepcopy(common)
    changed['target']['paper']['equity'] = 90.2
    missing = {'ts': 101, 'boundary': 'timer', 'timer': 'kill', 'target': {'id': None}}
    new.write_bytes(payback.encoded(changed) + payback.encoded(missing))
    emitted = []
    result = payback.target_differences(old, new, 100, emitted.append)
    assert result['counts'] == {'matched_boundaries': 1, 'different_targets': 1,
        'different_paper_marks': 1, 'candidate_unmatched_boundaries': 1}
    assert result['first_differences']['paper']['first_difference']['path'] == '$.paper.equity'
    assert result['first_differences']['paper']['baseline']['paper']['equity'] == 90.1
    assert 'id' not in result['first_differences']
    assert len(emitted) == 2


def test_demo_outer_audit_captures_real_ks_early_block(tmp_path, monkeypatch):
    from collections import Counter
    from test_p1_management import managed_engine
    from test_c100_mint_exit_cap import T0
    engine = managed_engine(tmp_path, scales={'k1000': 1000, 'dust': 90})
    monkeypatch.setattr(engine.ks, 'entry_restricted', lambda *args: True)
    emitted = []
    class Sink:
        def append(self, name, row):
            emitted.append((name, deepcopy(row)))
    counts = Counter()
    original = type(engine)._decide_and_act
    monkeypatch.setattr(type(engine), '_decide_and_act',
        payback.demo_outer_hook(original, {}, Sink(), T0, counts))
    engine.run_until(T0)
    points = [row for name, row in emitted if name == 'main-checkpoints']
    assert points and {row['key'][3] for row in points} == {'dust', 'k1000'}
    assert all(row['action'] == 'blocked' and row['source'] == 'engine_direct' and
               row['payback'] is None and row['is_active'] for row in points)
    assert counts['outer_checks'] == counts['direct_receipts'] == len(points)
    assert counts['missing_receipts'] == counts['management_receipts'] == 0


def test_real_owner_tail_barrier_duplicates_rejections_and_seeded_ids(tmp_path, monkeypatch):
    import pytest
    from lpbot.ops import runner as module
    from lpbot.ops.owner import append_journal, write_json
    from test_p1_owner_ops import runner_case, queue
    from test_c100_mint_exit_cap import T0, POOL
    run = runner_case(tmp_path, line=True)
    try:
        run._open()
        append_journal(run._journal_path(), {'t': T0, 'pool': POOL, 'fields': {'paused': False}})
        write_json(run.dir / 'owner_requests' / 'initial_barrier.json',
                   {'version': 1, 'start_ts': T0, 'status': 'pending', 'prefix': None})
        queue(run, 'reset_halt', None, request_id='prefix-owner')
        run.clock.t = T0
        run.step()
        run.clock.t = T0 + 300
        run.step()
        assert run.engine.ks.is_held('main')
        fork = T0 + 300
        prefix_rows = run._journal()
        first = next(row for row in prefix_rows if row.get('kind') == 'owner')
        assert first['initial_journal_prefix'] == 1
        queue(run, 'resume_slot', 'main', request_id='tail-applied')
        queue(run, 'resume_slot', 'unknown', request_id='tail-rejected')
        run.clock.t = T0 + 600
        run.step()
        run._commit_owner({**first, 't': T0 + 600})
        journal = run._journal()
        assert {row['outcome'] for row in journal if row.get('id', '').startswith('tail-')} == {'applied', 'rejected'}
        end = T0 + 900
        whole = run.build_engine(until=end)
        original_journal = run._journal
        monkeypatch.setattr(run, '_journal', lambda: prefix_rows)
        prefix = run.build_engine(until=fork)
        monkeypatch.setattr(run, '_journal', original_journal)
        copied = payback.clone_engine(prefix)
        assert copied._owner_initial_prefix == whole._owner_initial_prefix == 1
        applied = []
        original_apply = module.owner_ops.apply_owner
        def tracked_apply(engine, row):
            applied.append(row['id'])
            return original_apply(engine, row)
        monkeypatch.setattr(module.owner_ops, 'apply_owner', tracked_apply)
        payback.replay_tail(run, copied, journal, fork, end, module)
        assert applied == ['tail-applied']
        assert payback.encoded(copied.fingerprint()) == payback.encoded(whole.fingerprint())
        assert copied._owner_request_ids == {'prefix-owner', 'tail-applied', 'tail-rejected'}
        assert prefix._owner_request_ids == {'prefix-owner'}
        seeded = payback.clone_engine(prefix)
        seeded._owner_request_ids.add('unrelated-seed')
        payback.replay_tail(run, seeded, journal, fork, end, module)
        expected = deepcopy(whole.fingerprint())
        expected['owner']['request_ids'] = sorted([*expected['owner']['request_ids'], 'unrelated-seed'])
        assert payback.encoded(seeded.fingerprint()) == payback.encoded(expected)
        missing = payback.clone_engine(prefix)
        missing._owner_request_ids.clear()
        with pytest.raises(AssertionError, match='lost committed'):
            payback.replay_tail(run, missing, journal, fork, end, module)
        conflict = [*journal, {**first, 't': T0 + 700, 'note': 'different request payload'}]
        with pytest.raises(ValueError, match='conflicting owner'):
            payback.replay_tail(run, payback.clone_engine(prefix), conflict, fork, end, module)
    finally:
        run.close()


def test_actual_main_switch_cost_reconciles_to_slot_window(tmp_path):
    import pytest
    from test_p1_management import managed_engine, move
    from test_c100_mint_exit_cap import T0, iso
    engine = managed_engine(tmp_path, backups=1, scales={'k1000': 1000, 'dust': 90},
                            rules={'since': iso(T0 + 1)})
    start, switch_ts, end = T0 + 3600, T0 + 3900, T0 + 7200
    engine.run_until(start)
    window = payback.ResearchWindow(start, end)
    window.start_at(engine)
    engine.run_until(switch_ts)
    old = engine._active['main']
    target = next(pool for pool in engine.members['main'] if pool != old)
    move(engine, 30, switch_ts, pool=old)
    window.account_switch(engine, switch_ts, lambda: engine.switch_slot('main', target, switch_ts, 'research-test'))
    assert engine._active['main'] == target
    engine.run_until(end - 1)
    move(engine, -40, end - 1, pool=target)
    engine.run_until(end)
    actual = window.finish(engine)
    for scale in ('dust', 'k1000'):
        switch_cost = sum(cost for ts, cost in engine.switch_costs[('main', 'primary', scale)] if start < ts <= end)
        assert switch_cost > 0
        expected = engine.slot_window('main', 'primary', scale, start, end)
        assert abs(expected['hodl']) > .01
        for field in ('net', 'total', 'fees', 'costs', 'hodl'):
            assert actual[scale][field] == pytest.approx(expected[field], rel=1e-13, abs=1e-12)
        assert actual[scale]['costs'] == pytest.approx(switch_cost)


def test_pending_source_start_captures_funding_and_first_tenure_switch(tmp_path):
    import pytest
    from test_p1_management import managed_engine, move
    from test_c100_mint_exit_cap import T0
    engine = managed_engine(tmp_path, backups=1, scales={'k1000': 1000, 'dust': 90})
    window = payback.ResearchWindow(T0, T0 + 7200)
    assert engine.now == T0 and all(book.state == 'pending' for book in engine.ledger.books.values())
    window.prepare_prefix_start(engine)
    assert window.begin is None
    # This is the real initial-timer phase taken by TracedEngine.run_until.
    engine.run_until(T0)
    window.prepare_prefix_start(engine)
    assert set(window.begin) == set(window.funding) == {'dust', 'k1000'}
    initial = deepcopy(window.totals)
    assert all(value['costs'] > 0 and value['total'] < 0 for value in initial.values())
    switch_ts = T0 + 3900
    engine.run_until(switch_ts)
    old = engine._active['main']
    for scale in ('dust', 'k1000'):
        book = engine._book('main', old, 'primary', scale)
        engine.ledger.accrue(book, 10 ** 18, 0, *engine.u_pair(old, switch_ts))
    move(engine, 30, switch_ts, pool=old)
    target = next(pool for pool in engine.members['main'] if pool != old)
    window.account_switch(engine, switch_ts, lambda: engine.switch_slot('main', target, switch_ts, 'initial-tenure-test'))
    engine.run_until(T0 + 7200)
    actual = window.finish(engine)
    for scale in ('dust', 'k1000'):
        expected = engine.slot_window('main', 'primary', scale, T0, T0 + 7200)
        assert actual[scale]['fees'] > 0
        for field in ('net', 'total', 'fees', 'costs', 'hodl'):
            assert actual[scale][field] == pytest.approx(expected[field] + initial[scale][field], abs=1e-10)


def test_whole_window_money_gate_rejects_missing_funding_and_first_tenure(tmp_path):
    from test_p1_management import managed_engine
    from test_c100_mint_exit_cap import T0
    engine = managed_engine(tmp_path, scales={'k1000': 1000, 'dust': 90})
    window = payback.ResearchWindow(T0, T0 + 300)
    window.prepare_prefix_start(engine)
    assert window.begin is None
    engine.run_until(T0)
    window.prepare_prefix_start(engine)
    engine.run_until(T0 + 300)
    correct = window.finish(engine)
    evidence = payback.reconcile_research_money(engine, window, correct)
    assert evidence['pass'] and evidence['max_abs_difference_usd'] <= 1e-9
    old_bug = deepcopy(correct)
    for row in old_bug.values():
        for field in ('net', 'total', 'fees', 'costs', 'hodl'):
            row[field] = 0.
    bad = payback.reconcile_research_money(engine, window, old_bug)
    assert not bad['pass'] and bad['max_abs_difference_usd'] > .05
