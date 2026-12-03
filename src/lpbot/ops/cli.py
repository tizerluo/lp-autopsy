"""`python -m lpbot.ops.cli {init,run,once,status,report,owner}` — paper-mode operator CLI."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from lpbot import config
from lpbot.ops.runner import PaperRunner

DEFAULT_STATE_DIR = config.ROOT.parent / "m4" / "paper_state"


def _runner(a) -> PaperRunner:
    return PaperRunner(Path(a.state_dir), cfg_dir=a.cfg_dir, use_hyperrpc=a.hyperrpc, notify=getattr(a, "notify", False))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lpbot.ops.cli", description="lpbot paper-mode runner (no signing, no sending)")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--cfg-dir", default=None)
    ap.add_argument("--hyperrpc", action="store_true", help="use HyperRPC (paid, Keychain) instead of public RPC only")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="snapshot every pool (resumable) and create the store")
    r = sub.add_parser("run", help="poll + paper-trade until SIGINT/SIGTERM or --hours")
    r.add_argument("--hours", type=float, default=None)
    r.add_argument("--notify", action="store_true", help="macOS notification on alerts")
    sub.add_parser("once", help="init if needed, then one step")
    s = sub.add_parser("status", help="print status.md (or status.json)")
    s.add_argument("--json", action="store_true")
    p = sub.add_parser("report", help="rebuild the engine offline and render the weekly report")
    p.add_argument("--ts", type=int, default=None, help="any unix ts inside the wanted week (default: current engine week)")
    p.add_argument("--write", action="store_true", help="also write weekly/<week>.md|json")
    observe = sub.add_parser("observe", help="independent observation process; never joins the main runner")
    observation_actions = observe.add_subparsers(dest="observe_action", required=True)
    observation_run = observation_actions.add_parser("run")
    observation_run.add_argument("--hours", type=float, default=None)
    observation_actions.add_parser("once")
    observation_status = observation_actions.add_parser("status")
    observation_status.add_argument("--json", action="store_true")
    observation_report = observation_actions.add_parser("report")
    observation_report.add_argument("--ts", type=int, default=None)
    owner = sub.add_parser("owner", help="queue a persistent paper owner action (no RPC; picked up at the next step)")
    actions = owner.add_subparsers(dest="owner_action", required=True)
    for name in ("resume-slot", "resume-pool", "reset-halt"):
        command = actions.add_parser(name)
        if name != "reset-halt":
            command.add_argument("target", help="logical slot name or chain:pool address")
        command.add_argument("--note", required=True, help="owner's reason for the operation")
        command.add_argument("--request-id", default=None, help="reuse this id to retry without applying twice")
    a = ap.parse_args(argv)
    if a.cmd == "observe":
        from lpbot.observe.process import ObservationProcess
        directory = Path(a.state_dir) if a.state_dir else config.ROOT.parent / "m4/observe_state"
        process = ObservationProcess(directory, cfg_dir=a.cfg_dir, use_hyperrpc=a.hyperrpc)
        if not process.enabled:
            return 0
        try:
            if a.observe_action == "run":
                process.run(hours=a.hours)
            elif a.observe_action == "once":
                print(json.dumps(process.step(), ensure_ascii=False, default=str))
            elif a.observe_action == "status":
                path = directory / ("status.json" if a.json else "status.md")
                if not path.exists():
                    print("no observation status yet", file=sys.stderr)
                    return 1
                print(path.read_text())
            else:
                print(json.dumps(process.report(a.ts), ensure_ascii=False, default=str))
        finally:
            process.close()
        return 0
    a.state_dir = a.state_dir or str(DEFAULT_STATE_DIR)
    if a.cmd == "owner":
        from lpbot.ops.owner import request_action
        try:
            result = request_action(a.state_dir, a.owner_action.replace("-", "_"), getattr(a, "target", None),
                                    a.note, request_id=a.request_id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(result, indent=1, ensure_ascii=False))
        return 0 if result["outcome"] != "rejected" else 1
    run = _runner(a)
    if a.cmd == "init":
        print(json.dumps(run.init(), indent=1))
    elif a.cmd == "run":
        run.run(hours=a.hours)
    elif a.cmd == "once":
        run.ensure_init()
        print(json.dumps(run.step(), indent=1, default=str))
        run.close()
    elif a.cmd == "status":
        f = Path(a.state_dir) / ("status.json" if a.json else "status.md")
        if not f.exists():
            print(f"no {f.name} yet in {a.state_dir}", file=sys.stderr)
            return 1
        print(f.read_text())
    elif a.cmd == "report":
        from lpbot.paper import render_markdown, weekly_report, week_start_of
        run._open()
        eng = run.build_engine()
        ts = eng.now if a.ts is None else a.ts
        print(render_markdown(weekly_report(eng, week_start_of(ts))))
        if a.write:
            print(f"written: {run.write_weekly(engine=eng, ts=ts)}", file=sys.stderr)
        run.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
