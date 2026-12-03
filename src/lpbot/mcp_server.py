"""Pure-stdlib JSON-RPC 2.0 stdio MCP server for lpbot (`lpbot mcp`).

Safety boundary (hard invariants):
  - Never reads private keys, keystores, or signing credentials.
  - Never broadcasts on-chain transactions or arms live execution.
  - Exposes strictly read-only inspection, offline hook auditing, offline reporting,
    and paper-only owner queue requests (`resume_slot` / `resume_pool` / `reset_halt`).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from lpbot.v4.hooks import decode_infinity_parameters, decode_v4_hook_flags, is_safe_v4_pool

SERVER_NAME = "lpbot"
SERVER_VERSION = "0.2.0"
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "lpbot_status",
        "description": (
            "Read current paper engine, observation process, and optional live-follower status JSON "
            "from a local state directory (read-only, no RPC)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_dir": {
                    "type": "string",
                    "description": "Path to paper state dir (containing status.json) or state root (paper/live/observe).",
                    "default": "./state",
                },
                "include_live": {
                    "type": "boolean",
                    "description": "Include live_status.json if present.",
                    "default": True,
                },
                "include_observe": {
                    "type": "boolean",
                    "description": "Include observe status.json if present.",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "lpbot_list_candidates",
        "description": (
            "List ranked candidate pools from the latest on-chain universe scan "
            "(v3 & v4/Infinity discovery_history.jsonl / latest.json, read-only)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "universe_dir": {
                    "type": "string",
                    "description": "Directory holding latest.json / discovery_history.jsonl.",
                    "default": "./state/universe",
                },
                "chain": {
                    "type": "string",
                    "description": "Optional chain filter (e.g. 'bsc', 'robinhood').",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "lpbot_audit_v4_hook",
        "description": (
            "Audit a Uniswap v4 or PancakeSwap Infinity CL pool's hook permission bitmap and fee configuration "
            "offline. Flags return-delta hooks that can rewrite swap/liquidity flows and zero-fee traps."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "protocol": {
                    "type": "string",
                    "enum": ["uni_v4", "pcs_infinity_cl"],
                    "description": "Pool protocol ('uni_v4' or 'pcs_infinity_cl').",
                },
                "hooks": {
                    "type": "string",
                    "description": "20-byte hook contract address (0x...).",
                },
                "fee": {
                    "type": "integer",
                    "description": "Pool fee in pips (e.g. 500, 2500, 3000) or 0x800000 (8388608) for dynamic fee.",
                },
                "parameters": {
                    "type": "string",
                    "description": "Required for pcs_infinity_cl: bytes32 hex parameters encoding tickSpacing + hook bitmap.",
                },
                "allow_dynamic_fee": {
                    "type": "boolean",
                    "default": True,
                },
            },
            "required": ["protocol", "hooks", "fee"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lpbot_report",
        "description": (
            "Read the latest weekly report or rebuild an offline weekly report from a paper state directory "
            "(read-only on chain; no RPC or signing)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_dir": {
                    "type": "string",
                    "description": "Paper state directory containing lpbot.sqlite and weekly/.",
                    "default": "./state/paper",
                },
                "rebuild": {
                    "type": "boolean",
                    "description": "If true, rebuild weekly report offline from local SQLite store.",
                    "default": False,
                },
                "ts": {
                    "type": "integer",
                    "description": "Optional unix timestamp inside the target ISO week (used with rebuild=true).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "lpbot_owner_action",
        "description": (
            "Queue a durable paper-engine owner governance action (`resume_slot`, `resume_pool`, `reset_halt`) "
            "with an audit note. Paper-only; never signs transactions or arms live trading."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_dir": {
                    "type": "string",
                    "description": "Paper state directory.",
                },
                "action": {
                    "type": "string",
                    "enum": ["resume_slot", "resume_pool", "reset_halt"],
                },
                "target": {
                    "type": "string",
                    "description": "Logical slot name (for resume_slot) or chain:0xpool (for resume_pool). Omit for reset_halt.",
                },
                "note": {
                    "type": "string",
                    "description": "Human/operator audit reason (1-2000 chars).",
                },
                "request_id": {
                    "type": "string",
                    "description": "Optional idempotency key.",
                },
            },
            "required": ["state_dir", "action", "note"],
            "additionalProperties": False,
        },
    },
]


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _tool_status(args: dict[str, Any]) -> dict[str, Any]:
    root = Path(args.get("state_dir") or "./state")
    out: dict[str, Any] = {"state_dir": str(root)}
    # Accept either a direct paper dir (contains status.json) or a state root (paper/status.json)
    paper_path = root / "status.json" if (root / "status.json").is_file() else root / "paper" / "status.json"
    out["paper"] = _read_json(paper_path)
    if args.get("include_live", True):
        live_path = root / "live_status.json" if (root / "live_status.json").is_file() else root / "live" / "live_status.json"
        out["live"] = _read_json(live_path)
    if args.get("include_observe", True):
        obs_path = root / "observe_status.json" if (root / "observe_status.json").is_file() else root / "observe" / "status.json"
        out["observe"] = _read_json(obs_path)
    return out


def _tool_list_candidates(args: dict[str, Any]) -> dict[str, Any]:
    udir = Path(args.get("universe_dir") or "./state/universe")
    chain_filter = args.get("chain")
    limit = int(args.get("limit") or 20)
    limit = max(1, min(100, limit))
    latest = _read_json(udir / "latest.json")
    if latest is None:
        hist = udir / "discovery_history.jsonl"
        if hist.is_file():
            lines = [ln for ln in hist.read_text(encoding="utf-8").splitlines() if ln.strip()]
            latest = json.loads(lines[-1]) if lines else None
    if latest is None:
        return {"universe_dir": str(udir), "found": False, "candidates": []}

    rows: list[dict[str, Any]] = []
    chains_map = latest.get("chains") if isinstance(latest, dict) else None
    if isinstance(chains_map, dict):
        for ch, payload in chains_map.items():
            if chain_filter and ch != chain_filter:
                continue
            if not isinstance(payload, dict):
                continue
            for item in payload.get("top_measured") or payload.get("top") or payload.get("pools") or []:
                if isinstance(item, dict):
                    rows.append({"chain": ch, **item})
    return {
        "universe_dir": str(udir),
        "found": True,
        "ts": latest.get("ts"),
        "count": len(rows[:limit]),
        "candidates": rows[:limit],
    }


def _tool_audit_v4_hook(args: dict[str, Any]) -> dict[str, Any]:
    protocol = str(args["protocol"])
    hooks = str(args["hooks"])
    fee = args["fee"]
    parameters = args.get("parameters")
    allow_dynamic = bool(args.get("allow_dynamic_fee", True))

    safe, reason = is_safe_v4_pool(protocol, fee, hooks, parameters, allow_dynamic_fee=allow_dynamic)
    result: dict[str, Any] = {
        "protocol": protocol,
        "hooks": hooks,
        "fee": fee,
        "safe": safe,
        "reason": reason,
    }
    try:
        if protocol == "uni_v4":
            flags = decode_v4_hook_flags(hooks)
            result["enabled_flags"] = [k for k, v in flags.items() if v]
            result["flags"] = flags
        elif protocol == "pcs_infinity_cl" and parameters is not None:
            tick_spacing, flags = decode_infinity_parameters(parameters)
            result["tick_spacing"] = tick_spacing
            result["enabled_flags"] = [k for k, v in flags.items() if v]
            result["flags"] = flags
    except ValueError as exc:
        result["decode_error"] = str(exc)
    return result


def _tool_report(args: dict[str, Any]) -> dict[str, Any]:
    sdir = Path(args.get("state_dir") or "./state/paper")
    if args.get("rebuild"):
        from lpbot.ops.runner import PaperRunner
        runner = PaperRunner(sdir)
        data, md = runner.weekly(ts=args.get("ts"), write=False)
        return {"state_dir": str(sdir), "rebuilt": True, "report": data, "markdown": md}
    wdir = sdir / "weekly"
    if not wdir.is_dir():
        return {"state_dir": str(sdir), "found": False}
    jsons = sorted(wdir.glob("*.json"))
    if not jsons:
        return {"state_dir": str(sdir), "found": False}
    latest_json = jsons[-1]
    latest_md = latest_json.with_suffix(".md")
    return {
        "state_dir": str(sdir),
        "found": True,
        "week": latest_json.stem,
        "report": json.loads(latest_json.read_text(encoding="utf-8")),
        "markdown": latest_md.read_text(encoding="utf-8") if latest_md.is_file() else None,
    }


def _tool_owner_action(args: dict[str, Any]) -> dict[str, Any]:
    from lpbot.ops.owner import ACTIONS, request_action
    action = str(args["action"])
    if action not in ACTIONS:
        raise ValueError(f"unsupported owner action: {action!r}; allowed: {sorted(ACTIONS)}")
    state_dir = Path(args["state_dir"])
    target = args.get("target")
    note = str(args["note"])
    req_id = args.get("request_id")
    return request_action(state_dir, action, target, note, request_id=req_id)


_DISPATCH = {
    "lpbot_status": _tool_status,
    "lpbot_list_candidates": _tool_list_candidates,
    "lpbot_audit_v4_hook": _tool_audit_v4_hook,
    "lpbot_report": _tool_report,
    "lpbot_owner_action": _tool_owner_action,
}


def handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 message; return response dict or None for notifications."""
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": req.get("id") if isinstance(req, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications have no id and expect no reply
    if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        fn = _DISPATCH.get(name)
        if fn is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {name!r}"},
            }
        try:
            payload = fn(arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2, default=str)}],
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method!r}"},
    }


def serve_stdio(stdin=None, stdout=None) -> int:
    inp = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    for raw in inp:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = handle_request(msg)
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="lpbot mcp",
        description="Run the pure-stdlib JSON-RPC 2.0 stdio MCP server for lpbot (paper/audit/governance only).",
    )
    ap.parse_args(argv)
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
