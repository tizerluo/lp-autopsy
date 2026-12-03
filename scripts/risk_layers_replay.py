"""Offline P1-R1 evidence on an already copied state directory, using PaperRunner.build_engine.

Never point --state-dir at production: PaperRunner opens its store for writing. Use SQLite's read-only backup
API to create a snapshot first. Run this same script with PYTHONPATH pointing at git-archived baseline src
for an independent comparison. All output is written under --output; no polling or owner requests are sent.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import socket

from lpbot.ops import runner as runner_module
from lpbot.ops.lifetime import lifetime


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state-dir", type=Path, required=True, help="disposable COPY of the production state")
    ap.add_argument("--cfg-dir", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--canonical-state-dir", type=Path, help="canonical path for comparable status release commands")
    ap.add_argument("--before-owner", help="stop immediately before this journal owner id is applied")
    args = ap.parse_args()
    workspace = Path(__file__).resolve().parents[1]
    if not args.state_dir.resolve().is_relative_to(workspace / "tmp"):
        ap.error("state-dir must be a disposable snapshot under this worktree's tmp/")
    args.output.mkdir(parents=True, exist_ok=True)

    def offline(*a, **kw):
        raise RuntimeError("offline replay: network access forbidden")

    socket.socket.connect = offline
    state = json.loads((args.state_dir / "runner_state.json").read_text())
    wall = state["engine_now"]
    journal_prefix = None
    if args.before_owner is not None:
        journal = [json.loads(r) for r in (args.state_dir / "journal.jsonl").read_text().splitlines() if r.strip()]
        index = next(i for i, r in enumerate(journal) if r.get("kind") == "owner" and r["id"] == args.before_owner)
        wall = journal[index]["t"]
        journal_prefix = journal[:index]
    marks, peak, max_dd = [], None, None

    class TracedEngine(runner_module.PaperEngine):
        def _on_kill(self, t):
            nonlocal peak, max_dd
            eq = self._slot_equity("main", self.risk_scale, "primary", t)
            if eq is not None:
                peak = eq if peak is None else max(peak, eq)
                dd = 1 - eq / peak if peak > 0 else 0
                row = {"ts": t, "equity_usd": eq, "peak_usd": peak, "drawdown": dd,
                       "drawdown_usd": peak - eq, "active": self.active_pool("main")}
                if max_dd is None or dd > max_dd["drawdown"]:
                    max_dd = row
            super()._on_kill(t)
            marks.append({"ts": t, "main_equity_usd": eq, "main_peak_usd": peak,
                          "main_drawdown": None if eq is None or not peak else 1 - eq / peak,
                          "halted": self.ks.halted, "main_held": self.ks.is_held("main"),
                          "active": dict(self._active), "open": {
                              s.name: (self._book(s.name, self._active[s.name], "primary", self.risk_scale).state
                                       if self._book(s.name, self._active[s.name], "primary", self.risk_scale) else None)
                              for s in self.slots}})

    runner_module.PaperEngine = TracedEngine
    run = runner_module.PaperRunner(args.state_dir, cfg_dir=args.cfg_dir, clock=lambda: wall, rpc_factory=offline)
    if journal_prefix is not None:
        run._journal = lambda: journal_prefix
    alerts = []

    def alert(kind, **data):
        row = {"ts": wall, "iso": runner_module._iso(wall), "kind": kind, **data}
        alerts.append(row)
        run.alerts_tail.append(row)
        return row

    run._alert = alert
    try:
        eng = run.build_engine(until=wall)
        run.engine = eng
        alerts.clear()
        run.alerts_tail.clear()
        # Deterministically regenerate engine alerts; startup config-hash metadata is deliberately excluded.
        run.state["kill_alerted"] = run.state["switch_alerted"] = 0
        run._engine_alerts()
        actual_dir = run.dir
        if args.canonical_state_dir is not None:
            run.dir = args.canonical_state_dir
        status = run.status()
        run.dir = actual_dir
        artifacts = {"fingerprint": repr(eng.fingerprint()), "kill": [asdict(e) for e in eng.kill_log],
                     "decisions": eng.decisions, "ledger": [asdict(e) for e in eng.ledger.entries],
                     "active": eng.slot_active_history, "alerts": alerts, "status": status,
                     "live_target": run.live_target(), "lifetime": lifetime(eng), "marks": marks}
        hashes = {}
        for name, value in artifacts.items():
            data = (value if name == "fingerprint" else json.dumps(value, default=str, ensure_ascii=False,
                                                                     separators=(",", ":"))) + "\n"
            encoded = data.encode()
            (args.output / f"{name}.json").write_bytes(encoded)
            hashes[name] = hashlib.sha256(encoded).hexdigest()
        summary = {"engine_now": eng.now, "events": eng.n_events, "kill": len(eng.kill_log),
                   "decisions": len(eng.decisions), "ledger": len(eng.ledger.entries),
                   "trigger_counts": dict(Counter(e.trigger for e in eng.kill_log)), "max_main_drawdown": max_dd,
                   "new_events": [asdict(e) for e in eng.kill_log if e.trigger in
                                  ("live_slot_drawdown_exit", "portfolio_drawdown_alert")], "sha256": hashes}
        (args.output / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
        print(json.dumps(summary, default=str), flush=True)
    finally:
        run.close()


if __name__ == "__main__":
    main()
