"""Tests for the pure-stdlib JSON-RPC 2.0 stdio MCP server (`lpbot.mcp_server`)."""
from __future__ import annotations

import io
import json

from lpbot import mcp_server as M
from lpbot.v4.hooks import DYNAMIC_FEE_FLAG, V4_HOOK_BITS


def test_mcp_initialize_ping_and_tools_list():
    init = M.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["protocolVersion"] == M.PROTOCOL_VERSION
    assert init["result"]["serverInfo"]["name"] == "lpbot"

    assert M.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert M.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {"jsonrpc": "2.0", "id": 2, "result": {}}

    listed = M.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {"lpbot_status", "lpbot_list_candidates", "lpbot_audit_v4_hook", "lpbot_report", "lpbot_owner_action"}


def test_mcp_audit_v4_hook_accepts_clean_and_rejects_return_delta_and_zero_fee():
    # Clean Uniswap v4 hookless pool with 0.05% fee
    r1 = M.handle_request({
        "jsonrpc": "2.0", "id": 10, "method": "tools/call",
        "params": {"name": "lpbot_audit_v4_hook",
                   "arguments": {"protocol": "uni_v4", "hooks": "0x" + "0" * 40, "fee": 500}},
    })
    assert r1["result"]["isError"] is False
    body1 = json.loads(r1["result"]["content"][0]["text"])
    assert body1["safe"] is True and body1["reason"] == "ok" and body1["enabled_flags"] == []

    # Dangerous Uniswap v4 hook with before_swap_returns_delta bit set
    bad_hook = "0x" + f"{V4_HOOK_BITS['before_swap_returns_delta']:040x}"
    r2 = M.handle_request({
        "jsonrpc": "2.0", "id": 11, "method": "tools/call",
        "params": {"name": "lpbot_audit_v4_hook",
                   "arguments": {"protocol": "uni_v4", "hooks": bad_hook, "fee": 3000}},
    })
    body2 = json.loads(r2["result"]["content"][0]["text"])
    assert body2["safe"] is False and body2["reason"] == "hook_return_delta"
    assert "before_swap_returns_delta" in body2["enabled_flags"]

    # Zero-fee trap
    r3 = M.handle_request({
        "jsonrpc": "2.0", "id": 12, "method": "tools/call",
        "params": {"name": "lpbot_audit_v4_hook",
                   "arguments": {"protocol": "uni_v4", "hooks": "0x" + "0" * 40, "fee": 0}},
    })
    body3 = json.loads(r3["result"]["content"][0]["text"])
    assert body3["safe"] is False and body3["reason"] == "zero_fee"

    # PancakeSwap Infinity CL dynamic fee with safe before_swap hook + tickSpacing=10
    params_val = (10 << 16) | (1 << 6)  # tickSpacing=10, before_swap=True, no return_delta
    params_hex = "0x" + f"{params_val:064x}"
    r4 = M.handle_request({
        "jsonrpc": "2.0", "id": 13, "method": "tools/call",
        "params": {"name": "lpbot_audit_v4_hook",
                   "arguments": {"protocol": "pcs_infinity_cl", "hooks": "0x" + "aa" * 20,
                                 "fee": DYNAMIC_FEE_FLAG, "parameters": params_hex}},
    })
    body4 = json.loads(r4["result"]["content"][0]["text"])
    assert body4["safe"] is True and body4["reason"] == "ok_dynamic" and body4["tick_spacing"] == 10


def test_mcp_status_candidates_and_owner_safety(tmp_path):
    (tmp_path / "status.json").write_text(json.dumps({"engine": {"ts": 12345}, "slots": {}}))
    r = M.handle_request({
        "jsonrpc": "2.0", "id": 20, "method": "tools/call",
        "params": {"name": "lpbot_status", "arguments": {"state_dir": str(tmp_path)}},
    })
    body = json.loads(r["result"]["content"][0]["text"])
    assert body["paper"]["engine"]["ts"] == 12345

    # Candidates reader
    udir = tmp_path / "universe"
    udir.mkdir()
    (udir / "latest.json").write_text(json.dumps({
        "ts": 999,
        "chains": {"bsc": {"top_measured": [{"pool": "0xabc", "eff_apr": 0.42}]}},
    }))
    rc = M.handle_request({
        "jsonrpc": "2.0", "id": 21, "method": "tools/call",
        "params": {"name": "lpbot_list_candidates", "arguments": {"universe_dir": str(udir), "chain": "bsc"}},
    })
    cbody = json.loads(rc["result"]["content"][0]["text"])
    assert cbody["found"] is True and cbody["count"] == 1 and cbody["candidates"][0]["pool"] == "0xabc"

    # Unknown tool & disallowed owner action are cleanly rejected
    unk = M.handle_request({
        "jsonrpc": "2.0", "id": 22, "method": "tools/call",
        "params": {"name": "lpbot_arm_live_wallet", "arguments": {}},
    })
    assert "error" in unk and unk["error"]["code"] == -32602

    bad_owner = M.handle_request({
        "jsonrpc": "2.0", "id": 23, "method": "tools/call",
        "params": {"name": "lpbot_owner_action",
                   "arguments": {"state_dir": str(tmp_path), "action": "arm_live", "note": "nope"}},
    })
    assert bad_owner["result"]["isError"] is True


def test_mcp_stdio_loop_roundtrip():
    inp = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
    )
    out = io.StringIO()
    assert M.serve_stdio(inp, out) == 0
    lines = [json.loads(x) for x in out.getvalue().splitlines() if x.strip()]
    assert [x["id"] for x in lines] == [1, 2]
