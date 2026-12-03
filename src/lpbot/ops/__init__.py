"""WP8 — runner (paper mode), alerts, status/weekly outputs, resume from checkpoint. Paper mode only.

Public API:
  PaperRunner(state_dir, cfg_dir=None, rpc_factory=Rpc, clock=time.time, use_hyperrpc=False, **opts)
      .init() -> timings       snapshot every tracked pool (targets + owner_consent_required + usd_ref + anchors)
      .step() -> dict          poll feeds, advance engine to the safe time, hourly risk refresh, alerts, status, weekly
      .run(hours=None)         loop step(); SIGINT/SIGTERM finish the current step and persist
      .status() / .write_status() / .write_weekly(ts=None) / .build_engine(until=None) (deterministic resume) / .refresh_risk()
  CLI: python -m lpbot.ops.cli --state-dir D {init,run,once,status,report,owner} [--hours H] [--hyperrpc]
      owner {resume-slot SLOT,resume-pool CHAIN:POOL,reset-halt} --note TEXT [--request-id ID]
      queues a local request; the runner commits/replays it at its current engine time, without changing cooldowns.
State dir layout and the resume algorithm are documented in ops/runner.py.
"""
from lpbot.ops.runner import PaperRunner  # noqa: F401
