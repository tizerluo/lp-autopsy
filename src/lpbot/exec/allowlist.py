"""Plan allowlist (architecture spec 5.3): what a TxPlan may touch, before it is ever preflighted.

Rules, all enforced on decoded calldata:
- every Call.to is the chain's npm / router / quoter_v2, Multicall3, or a whitelisted token;
- call value is 0; only known selectors are accepted (unknown selector on an allowed address is rejected);
- ERC20 `approve`: token must be whitelisted, spender only npm/router, amount EXACT (never unlimited);
- NPM mint / collect and router swap recipients must be the wallet (or an explicit extra recipient such as the cold wallet);
- NPM mint and router swap tokens must be whitelisted; nested multicalls are checked recursively.
"""
from __future__ import annotations

from collections.abc import Iterable

from lpbot import config
from lpbot.chain.abi import MULTICALL3
from lpbot.exec import encode
from lpbot.types import PoolMeta, TxPlan

MAX_EXACT_APPROVAL = 1 << 128      # anything >= this is treated as an "unlimited" approval


def whitelist_tokens(metas: Iterable[PoolMeta]) -> set[str]:
    """Token whitelist = tokens of the given (active + backup) pools."""
    out: set[str] = set()
    for m in metas:
        out.add(m.token0.address.lower())
        out.add(m.token1.address.lower())
    return out


def _roles(chain_cfg: dict) -> dict[str, str]:
    return {k: chain_cfg[k].lower() for k in ("npm", "router", "quoter_v2")}


def check_plan(plan: TxPlan, chains_cfg: dict, targets_cfg: dict, token_whitelist: Iterable[str], *,
               wallet: str | None = None, extra_recipients: Iterable[str] = ()) -> list[str]:
    """Return the list of violations (empty list = plan allowed). `wallet` defaults to plan.expected["wallet"]."""
    reasons: list[str] = []
    cfg = chains_cfg.get(plan.chain)
    if cfg is None:
        return [f"chain {plan.chain!r} not in chains.yaml"]
    roles = _roles(cfg)
    npm, router, quoter = roles["npm"], roles["router"], roles["quoter_v2"]
    tokens = {t.lower() for t in token_whitelist}
    wallet = (wallet or plan.expected.get("wallet") or "").lower()
    if not wallet:
        reasons.append("no wallet given (arg or plan.expected['wallet']): cannot verify recipients")
    recipients = {wallet, *(r.lower() for r in extra_recipients)} - {""}

    pool_ref = plan.expected.get("pool")
    if pool_ref is not None:
        known = {p for s in targets_cfg.get("slots", {}).values() for p in [s["active"], *(s.get("backups") or [])]}
        if str(pool_ref).lower() not in {k.lower() for k in known}:
            reasons.append(f"pool {pool_ref} is not an active/backup pool in targets.yaml")
    if not plan.calls:
        reasons.append("plan has no calls")

    def check_call(i: str, to: str, data: str, value: int, depth: int) -> None:
        to = to.lower()
        if value:
            reasons.append(f"call {i}: non-zero value {value}")
        try:
            d = encode.decode_calldata(data)
        except ValueError as e:
            reasons.append(f"call {i}: {e}")
            return
        k, a = d.kind, d.args
        if to in tokens:
            if k != "approve":
                reasons.append(f"call {i}: only approve() is allowed on token {to}, got {k}")
                return
            if a["spender"] not in (npm, router):
                reasons.append(f"call {i}: approve spender {a['spender']} is not npm/router")
            if a["amount"] >= MAX_EXACT_APPROVAL:
                reasons.append(f"call {i}: unlimited approval ({a['amount']}); amounts must be exact")
            return
        if to == npm:
            if k in ("mint", "collect", "decrease", "burn", "multicall", "positions"):
                pass
            else:
                reasons.append(f"call {i}: selector kind {k} not allowed on npm")
                return
            if k == "mint":
                for f in ("token0", "token1"):
                    if a[f] not in tokens:
                        reasons.append(f"call {i}: mint {f} {a[f]} not whitelisted")
                if a["recipient"] not in recipients:
                    reasons.append(f"call {i}: mint recipient {a['recipient']} is not the wallet")
            elif k == "collect":
                if a["recipient"] not in recipients:
                    reasons.append(f"call {i}: collect recipient {a['recipient']} is not the wallet")
            elif k == "multicall":
                _nested(i, to, a["data"], depth)
        elif to == router:
            if k == "swap":
                for f in ("token_in", "token_out"):
                    if a[f] not in tokens:
                        reasons.append(f"call {i}: swap {f} {a[f]} not whitelisted")
                if a["recipient"] not in recipients:
                    reasons.append(f"call {i}: swap recipient {a['recipient']} is not the wallet")
            elif k in ("multicall", "router_multicall"):
                _nested(i, to, a["data"], depth)
            else:
                reasons.append(f"call {i}: selector kind {k} not allowed on router")
        elif to == quoter:
            if k != "quote":
                reasons.append(f"call {i}: only quoteExactInputSingle allowed on quoter, got {k}")
        elif to == MULTICALL3:
            if k != "aggregate3":
                reasons.append(f"call {i}: only aggregate3 allowed on Multicall3, got {k}")
            else:
                if depth >= 3:
                    reasons.append(f"call {i}: multicall nesting too deep")
                    return
                for j, (t, _f, dd) in enumerate(a["calls"]):
                    check_call(f"{i}.{j}", t, dd, 0, depth + 1)
        else:
            reasons.append(f"call {i}: target {to} not in allowlist (npm/router/quoter/multicall3/whitelisted token)")

    def _nested(i: str, to: str, inner: list[str], depth: int) -> None:
        if depth >= 3:
            reasons.append(f"call {i}: multicall nesting too deep")
            return
        for j, dd in enumerate(inner):
            check_call(f"{i}.{j}", to, dd, 0, depth + 1)

    for n, c in enumerate(plan.calls):
        check_call(str(n), c.to, c.data, c.value, 0)

    # exact-approval cross-check against what the plan says it needs
    want = plan.expected.get("approvals")
    if want is not None:
        have = []
        for c in plan.calls:
            try:
                d = encode.decode_calldata(c.data)
            except ValueError:
                continue
            if d.kind == "approve":
                have.append((c.to.lower(), d.args["spender"], d.args["amount"]))
        if sorted(have) != sorted((w["token"].lower(), w["spender"].lower(), w["amount"]) for w in want):
            reasons.append("approvals in calls differ from plan.expected['approvals'] (not exact)")
    return reasons


def check_plan_default(plan: TxPlan, metas: Iterable[PoolMeta], **kw) -> list[str]:
    """Convenience: load chains.yaml / targets.yaml and use the tokens of `metas` as the whitelist."""
    return check_plan(plan, config.load("chains"), config.load("targets"), whitelist_tokens(metas), **kw)
