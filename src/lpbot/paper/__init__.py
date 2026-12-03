"""WP6 — paper engine, ledger, slot switching, weekly report, PA2 reconciliation (architecture spec §3.2, §6).

Public API:
  PaperEngine(cfg_dir, source, scales={"k1000": 1000, "dust": {slot: usd}}, arms=[...], check_every=None)
       .run_until(ts) ; .positions ; .ledger ; .equity_series(book_key) ; .window / .slot_window / .portfolio_window
       .slot_active_history ; .kill_log ; .decisions ; .swap_series ; .range_schedule ; .fingerprint() ; .persist(store)
       (keyword extras: mark_every, kill_every, sigma_fallback, apply_static_caps, start_ts)
  Sources (sources.py): EventSource protocol; FixtureSource(run_path) ; StoreSource(store, snapshot_provider, chains_cfg, metas)
  Ledger / Book / BookKey / Mark (ledger.py): virtual position book per (slot, pool, arm, scale)
  switch_decision(active_nets, backup_nets, gates_ok) -> pool | None          (weekly rule, pure)
  weekly_report(engine, week_start_ts) -> dict ; render_markdown(report) -> str  units: % of window-start equity (%/week)
  reconcile_pa2(engine, book_keys, week) -> dict(pass, ratio, abs_diff, engine_net, reference_net, per_book, ...)
  simulate_schedule(...)  independent pro-rata reference (derived from fixtures/m1/possim_m1_frozen.py)

Deviations from the original one-line contract (additive): weekly_report takes the engine (not a bare ledger);
reconcile_pa2 takes (engine, book_keys, week) and returns the numbers of both algorithms, not only a verdict.
"""
from lpbot.paper.engine import DEFAULT_ARMS, PaperEngine, m1_sigma_fallback, switch_decision  # noqa: F401
from lpbot.paper.ledger import Book, BookKey, Ledger, LedgerEntry, Mark, PoolCtx, window_stats  # noqa: F401
from lpbot.paper.reference import pa2_verdict, reconcile_book, reconcile_pa2, simulate_schedule  # noqa: F401
from lpbot.paper.sources import EventSource, FixtureSource, StoreSource  # noqa: F401
from lpbot.paper.weekly import pa1, pa2, render_markdown, week_start_of, weekly_report  # noqa: F401
