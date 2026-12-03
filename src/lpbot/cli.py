"""Unified command-line interface for lpbot (`lpbot <subcommand> ...`)."""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from lpbot import config

_PAPER_CMDS = {"init", "run", "once", "status", "report", "owner", "observe"}


def _cmd_init_config(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="lpbot init-config",
        description="Copy clean example YAML configs from config.example/ into a working directory.",
    )
    ap.add_argument("--out", default="./config", help="destination directory (default: ./config)")
    ap.add_argument("--force", action="store_true", help="overwrite existing files in --out")
    args = ap.parse_args(argv)

    src = config.ROOT / "config.example"
    if not src.is_dir():
        print(f"error: template directory not found: {src}", file=sys.stderr)
        return 1

    dst = Path(args.out)
    dst.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    skipped: list[str] = []
    for item in sorted(src.glob("*.yaml")):
        target = dst / item.name
        if target.exists() and not args.force:
            skipped.append(item.name)
            continue
        shutil.copy2(item, target)
        copied.append(item.name)

    if copied:
        print(f"Created in {dst}: {', '.join(copied)}")
    if skipped:
        print(f"Skipped existing (use --force to overwrite): {', '.join(skipped)}")
    return 0


def _cmd_live(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "usage: lpbot live {follow,verify,forkcheck} [options]\n\n"
            "Subcommands:\n"
            "  follow     Mirror paper main-slot target onto a live wallet (dry-run unless --armed)\n"
            "  verify     Read-only post-trade on-chain verification of live execution\n"
            "  forkcheck  Local Anvil fork rehearsal of open / rebalance / exit\n"
        )
        return 0
    sub, rest = argv[0], argv[1:]
    if sub == "follow":
        from lpbot.live.follower import main as fn
        return int(fn(rest) or 0)
    if sub == "verify":
        from lpbot.live.verify import main as fn
        return int(fn(rest) or 0)
    if sub == "forkcheck":
        from lpbot.live.forkcheck import main as fn
        return int(fn(rest) or 0)
    print(f"error: unknown live subcommand {sub!r}; expected follow|verify|forkcheck", file=sys.stderr)
    return 2


def _usage() -> str:
    return (
        "usage: lpbot <command> [args...]\n\n"
        "Concentrated-liquidity (Uniswap v3/v4 & PancakeSwap v3/Infinity) paper engine,\n"
        "risk-controlled live executor, read-only dashboard, notifier, and MCP server.\n\n"
        "Commands:\n"
        "  init-config   Copy clean example YAML configs into ./config\n"
        "  init          Snapshot pools and initialize paper state store\n"
        "  run           Run continuous paper-trading engine loop\n"
        "  once          Run a single paper-trading step\n"
        "  status        Print current paper engine status\n"
        "  report        Rebuild offline weekly report\n"
        "  owner         Queue persistent owner action (resume-slot / resume-pool / reset-halt)\n"
        "  observe       Run or inspect independent candidate-pool observation process\n"
        "  scan          Run on-chain v3 + v4/Infinity candidate universe scanner\n"
        "  scan-v4       Run isolated Uniswap v4 / PancakeSwap Infinity scanner\n"
        "  live          Live main-slot follower (follow / verify / forkcheck)\n"
        "  wallet        Encrypted hot-wallet & SendGuard recovery CLI\n"
        "  dashboard     Start loopback-only read-only web dashboard (http://127.0.0.1:8790)\n"
        "  export-books  Export book snapshots for the read-only dashboard\n"
        "  notify        Run structured alert classifier & webhook/Telegram/email notifier\n"
        "  mcp           Start JSON-RPC 2.0 stdio MCP server for AI agents\n\n"
        "Run `lpbot <command> --help` for command-specific options.\n"
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(_usage(), end="")
        return 0
    if args[0] in ("-V", "--version"):
        print("lpbot 0.2.0")
        return 0

    cmd, rest = args[0], args[1:]

    if cmd == "init-config":
        return _cmd_init_config(rest)
    if cmd in _PAPER_CMDS:
        from lpbot.ops.cli import main as ops_main
        # ops.cli puts global flags (--state-dir, --cfg-dir, --hyperrpc) before the subcommand;
        # allow `lpbot <cmd> --state-dir ...` transparently as well.
        prefix: list[str] = []
        tail: list[str] = []
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok in ("--state-dir", "--cfg-dir") and i + 1 < len(rest):
                prefix.extend([tok, rest[i + 1]])
                i += 2
            elif tok.startswith(("--state-dir=", "--cfg-dir=")):
                prefix.append(tok)
                i += 1
            elif tok == "--hyperrpc":
                prefix.append(tok)
                i += 1
            else:
                tail.append(tok)
                i += 1
        return int(ops_main([*prefix, cmd, *tail]) or 0)
    if cmd == "scan":
        from lpbot.rotation.onchain_scan import main as scan_main
        return int(scan_main(rest) or 0)
    if cmd == "scan-v4":
        from lpbot.v4.live_scan import main as v4_main
        return int(v4_main(rest) or 0)
    if cmd == "live":
        return _cmd_live(rest)
    if cmd == "wallet":
        from lpbot.exec.wallet_cli import main as wallet_main
        return int(wallet_main(rest) or 0)
    if cmd == "dashboard":
        from lpbot.dashboard.server import main as dash_main
        dash_main(rest)
        return 0
    if cmd == "export-books":
        from lpbot.dashboard_jobs.export_books import main as export_main
        return int(export_main(rest) or 0)
    if cmd == "notify":
        if rest and rest[0] in ("-h", "--help"):
            print(
                "usage: lpbot notify\n\n"
                "Reads alerts.log / live_alerts.log / status.json, writes structured events.jsonl,\n"
                "and dispatches via LPBOT_NOTIFY_URL and/or LPBOT_TELEGRAM_BOT_TOKEN + LPBOT_TELEGRAM_CHAT_ID.\n"
                "Configure via environment variables (see .env.example).\n"
            )
            return 0
        from lpbot.notify.notifier import main as notify_main
        return int(notify_main() or 0)
    if cmd == "mcp":
        from lpbot.mcp_server import main as mcp_main
        return int(mcp_main(rest) or 0)

    print(f"error: unknown command {cmd!r}\n\n{_usage()}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
