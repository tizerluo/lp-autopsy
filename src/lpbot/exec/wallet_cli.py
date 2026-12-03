"""Operator CLI for the dust wallet and the send path (design spec). Run: uv run python -m lpbot.exec.wallet_cli ...

  wallet-create --record PATH --name NAME [--backend keychain|encfile] [--secrets-dir DIR]
  wallet-show   --record PATH                 public address + native / quote-token balances on both chains (read-only)
  wallet-check  --record PATH                 loads the key into memory and verifies it derives the recorded address
  send-status   --state DIR                   pause state, today's spend vs caps, last audit records
  send-revoke   --state DIR --note TEXT --chain C --armed [signer options]   settle sends, revoke approvals; stay paused
  send-resume   --state DIR --note TEXT       revoke pending approvals before resuming (sender options if needed)
  roundtrip     --state DIR --chain C --pool-a ADDR --pool-b ADDR --usd X --armed [--rpc-url URL]
                [--signer local --record PATH | --signer onchainos --onchainos-address 0x...]

Nothing here prints or stores key material; the record file holds only the public address and the backend name.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from lpbot import config


def _rpc(chain: str, url: str | None):
    from lpbot.chain.rpc import Rpc
    from lpbot.exec.sender import UrlRpc
    return UrlRpc(chain, url) if url else Rpc(chain, use_hyperrpc=False)


def cmd_create(a) -> int:
    from lpbot.exec.keystore import create_wallet
    rec = create_wallet(Path(a.record), a.name, a.backend, Path(a.secrets_dir) if a.secrets_dir else None)
    print(json.dumps({"address": rec.address, "backend": rec.backend, "name": rec.name, "record": a.record}))
    return 0


def cmd_show(a) -> int:
    from lpbot.chain import abi
    from lpbot.exec.keystore import WalletRecord
    rec = WalletRecord.load(Path(a.record))
    out = {"address": rec.address, "backend": rec.backend, "name": rec.name, "created": rec.created, "chains": {}}
    for ch, c in config.load("chains").items():
        try:
            rpc = _rpc(ch, None)
            bal = {"native_wei": int(rpc.call("eth_getBalance", [rec.address, "latest"]), 16)}
            for t in [c["wrapped_native"], *c.get("stables", [])]:
                bal[t] = abi.dec_uint(rpc.eth_call(t, abi.enc_call("balanceOf", ["address"], [rec.address])))
            out["chains"][ch] = bal
        except Exception as e:  # noqa: BLE001 - read-only report
            out["chains"][ch] = {"error": str(e)[:200]}
    print(json.dumps(out, indent=1))
    return 0


def cmd_check(a) -> int:
    from lpbot.exec.keystore import WalletRecord, load_key
    from lpbot.exec.txsign import address_of
    rec = WalletRecord.load(Path(a.record))
    ok = address_of(load_key(rec)).lower() == rec.address.lower()
    print(json.dumps({"address": rec.address, "key_loads_and_matches": ok}))
    return 0 if ok else 1


def cmd_status(a) -> int:
    from lpbot.exec.sender import SendGuard
    g = SendGuard(Path(a.state))
    print(json.dumps({"paused": g.paused(), "spent_today_usd": round(g.spent_today(), 4),
                      "gross_spent_today_usd": round(g.gross_spent_today(), 4),
                      "returned_today_usd": round(g.returned_today(), 4),
                      "caps": {"per_tx_usd": g.caps.per_tx_usd, "per_day_usd": g.caps.per_day_usd},
                      "last": g.records()[-10:]}, indent=1, default=str))
    return 0


def _settled_tx(value: str) -> tuple[str, str]:
    bid, sep, tx_hash = value.partition("=")
    if not sep or not bid.strip() or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
        raise argparse.ArgumentTypeError("use --settled-tx BROADCAST_ID=0x<64 hex characters>")
    return bid.strip(), tx_hash.lower()


def _settled_transactions(a) -> dict[str, str] | None:
    settled = {}
    for bid, tx_hash in a.settled_tx:
        if bid in settled and settled[bid] != tx_hash:
            raise SystemExit("--settled-tx requires one consistent transaction hash per broadcast id")
        settled[bid] = tx_hash
    return settled or None


def _needs_recovery_sender(guard) -> bool:
    """A bare legacy pause can resume offline; any possible approval/send footprint must be checked on chain."""
    if (guard.pending_residuals() or guard.residual_unknown() or guard.in_flight()
            or (guard.dir / "inflight.json").exists()):
        return True
    events = {"allowance_scope", "approval", "residual_pending", "residual", "residual_cleared", "residual_recovered"}
    return any(r.get("event") in events or r.get("event") == "broadcast"
               for r in guard.records())


def _recovery_sender(a, guard):
    """Use the real Sender; recovery needs only the native coin's reference pool for its gas valuation."""
    from lpbot.chain import snapshot
    from lpbot.exec.keystore import WalletRecord, load_key
    from lpbot.exec.pricing import OnchainUsd
    from lpbot.exec.sender import ImpersonatedBroadcaster, OnchainosBroadcaster, Sender
    from lpbot.exec.txsign import CHAIN_IDS
    if not a.note.strip():
        raise SystemExit("--note must describe the operator's investigation")
    if not a.chain or not a.armed:
        raise SystemExit("residual recovery requires --chain, --armed and signer options")
    if a.signer == "onchainos" and not a.onchainos_address:
        raise SystemExit("--onchainos-address is required with --signer onchainos")
    if a.signer == "impersonate" and not (a.rpc_url and a.onchainos_address):
        raise SystemExit("--signer impersonate needs --rpc-url (local anvil) and --onchainos-address")
    if a.signer == "local" and not a.record:
        raise SystemExit("--record is required with --signer local")
    chains = config.load("chains")
    if a.chain not in chains:
        raise SystemExit("unsupported recovery chain")
    rpc = _rpc(a.chain, a.rpc_url)
    ref = chains[a.chain].get("usd_ref_pool")
    metas = [snapshot.pool_meta(rpc, chains[a.chain]["dex"], ref)] if ref else []
    usd = OnchainUsd(rpc, chains, metas)
    if a.signer == "onchainos":
        signer = OnchainosBroadcaster(a.onchainos_address, str(CHAIN_IDS[a.chain]))
    elif a.signer == "impersonate":
        signer = ImpersonatedBroadcaster(a.onchainos_address)
    else:
        signer = load_key(WalletRecord.load(Path(a.record)))
    return Sender(rpc, a.chain, signer, guard, usd, armed=a.armed)


def _recovery_result(action: str, guard, txs) -> None:
    inflight = (guard.dir / "inflight.json").exists()
    print(json.dumps({"action": action, "revoked_transactions": len(txs), "paused": bool(guard.paused()),
                      "inflight_present": inflight, "position_reconciliation_required": inflight,
                      "notice": "inflight.json is retained; reconcile the position and live book manually"
                      if inflight else "residual allowance recovery completed"}))


def cmd_revoke(a) -> int:
    from lpbot.exec.sender import SendGuard
    guard = SendGuard(Path(a.state))
    settled = _settled_transactions(a)
    sender = _recovery_sender(a, guard)
    if (guard.dir / "inflight.json").exists():
        sender.mark_residual_pending("follower_inflight_unknown")
    txs = sender.revoke_pending(a.note, settled=settled)
    _recovery_result("revoked", guard, txs)
    return 0


def cmd_resume(a) -> int:
    from lpbot.exec.sender import SendGuard
    guard = SendGuard(Path(a.state))
    settled = _settled_transactions(a)
    if not _needs_recovery_sender(guard) and not settled:
        guard.resume(a.note)
        print("resumed")
        return 0
    sender = _recovery_sender(a, guard)
    if (guard.dir / "inflight.json").exists():
        sender.mark_residual_pending("follower_inflight_unknown")
    txs = sender.resume(a.note, settled=settled)
    _recovery_result("resumed", guard, txs)
    return 0


def cmd_roundtrip(a) -> int:
    from lpbot.chain import snapshot
    from lpbot.exec.keystore import WalletRecord, load_key
    from lpbot.exec.pricing import OnchainUsd
    from lpbot.exec.roundtrip import RoundTrip
    from lpbot.exec.sender import Caps, ImpersonatedBroadcaster, OnchainosBroadcaster, Sender, SendGuard
    from lpbot.exec.txsign import CHAIN_IDS
    chains = config.load("chains")
    rpc = _rpc(a.chain, a.rpc_url)
    dex = chains[a.chain]["dex"]
    ma, mb = (snapshot.pool_meta(rpc, dex, p.lower()) for p in (a.pool_a, a.pool_b))
    ref = chains[a.chain].get("usd_ref_pool")
    metas = [ma, mb] + ([snapshot.pool_meta(rpc, dex, ref)] if ref else [])
    usd = OnchainUsd(rpc, chains, metas)
    guard = SendGuard(Path(a.state), Caps(per_tx_usd=a.per_tx_usd, per_day_usd=a.per_day_usd))
    if a.signer == "onchainos":            # External CLI Wallet: the CLI signs; lpbot's guard runs first
        if not a.onchainos_address:
            raise SystemExit("--onchainos-address is required with --signer onchainos")
        signer = OnchainosBroadcaster(a.onchainos_address, str(CHAIN_IDS[a.chain]))
    elif a.signer == "impersonate":        # rehearsal on a local anvil fork as the funded wallet
        if not (a.rpc_url and a.onchainos_address):
            raise SystemExit("--signer impersonate needs --rpc-url (local anvil) and --onchainos-address")
        signer = ImpersonatedBroadcaster(a.onchainos_address)
    else:
        signer = load_key(WalletRecord.load(Path(a.record)))
    sender = Sender(rpc, a.chain, signer, guard, usd, armed=a.armed)
    res = RoundTrip(sender, rpc, chains, usd, width_pct=a.width_pct, slippage_bps=a.slippage_bps).run(ma, mb, a.usd)
    print(json.dumps({"tx_hashes": res["tx_hashes"], "gas_usd": res["gas_usd"],
                      "a": {"token_id": res["a"].token_id, **res["a"].notes},
                      "b": {"token_id": res["b"].token_id, **res["b"].notes}}, indent=1, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="lpbot.exec.wallet_cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("wallet-create")
    c.add_argument("--record", required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--backend", choices=["keychain", "encfile"],
                   default="keychain" if sys.platform == "darwin" else "encfile")
    c.add_argument("--secrets-dir")
    for n in ("wallet-show", "wallet-check"):
        sub.add_parser(n).add_argument("--record", required=True)
    sub.add_parser("send-status").add_argument("--state", required=True)
    for name in ("send-revoke", "send-resume"):
        r = sub.add_parser(name)
        r.add_argument("--state", required=True)
        r.add_argument("--note", required=True)
        r.add_argument("--chain")
        r.add_argument("--signer", choices=["local", "onchainos", "impersonate"], default="local")
        r.add_argument("--record")
        r.add_argument("--onchainos-address")
        r.add_argument("--rpc-url")
        r.add_argument("--armed", action="store_true")
        r.add_argument("--settled-tx", type=_settled_tx, action="append", default=[],
                       help="confirmed replacement hash for a hashless broadcast: BROADCAST_ID=TX_HASH")
    t = sub.add_parser("roundtrip")
    for k in ("--state", "--chain", "--pool-a", "--pool-b"):
        t.add_argument(k, required=True)
    t.add_argument("--record", help="lpbot keystore wallet record (--signer local)")
    t.add_argument("--signer", choices=["local", "onchainos", "impersonate"], default="local")
    t.add_argument("--onchainos-address", help="External CLI Wallet EVM address (--signer onchainos)")
    t.add_argument("--usd", type=float, required=True)
    t.add_argument("--armed", action="store_true")
    t.add_argument("--rpc-url")
    t.add_argument("--width-pct", type=float, default=0.05)
    t.add_argument("--slippage-bps", type=int, default=50)
    t.add_argument("--per-tx-usd", type=float, default=100.0)
    t.add_argument("--per-day-usd", type=float, default=200.0)
    a = p.parse_args(argv)
    fn = {"wallet-create": cmd_create, "wallet-show": cmd_show, "wallet-check": cmd_check, "send-status": cmd_status,
          "send-revoke": cmd_revoke, "send-resume": cmd_resume, "roundtrip": cmd_roundtrip}[a.cmd]
    return fn(a)


if __name__ == "__main__":
    sys.exit(main())
