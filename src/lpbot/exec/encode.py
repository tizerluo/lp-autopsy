"""Calldata builders and decoders for the NPM (Uniswap v3 / PancakeSwap v3), SwapRouter02 / SmartRouter and ERC20.

Pure functions (no network, no keys). Selectors come from keccak of the signature (lpbot.chain.abi), never hand-copied.
Uniswap v3 and PancakeSwap v3 share these ABIs.
"""
from __future__ import annotations

from dataclasses import dataclass

from eth_abi import decode, encode

from lpbot.chain.abi import MULTICALL3, selector

UINT128_MAX = (1 << 128) - 1
UINT256_MAX = (1 << 256) - 1

# kind -> (signature, flat field names). Struct parameters are flattened into the named fields.
_MINT_T = "(address,address,uint24,int24,int24,uint256,uint256,uint256,uint256,address,uint256)"
_DEC_T = "(uint256,uint128,uint256,uint256,uint256)"
_COL_T = "(uint256,address,uint128,uint128)"
_SWAP_T = "(address,address,uint24,address,uint256,uint256,uint160)"

SPECS: dict[str, tuple[str, list[str], list[str]]] = {
    # kind: (signature, abi types of the top-level args, flat field names)
    "approve": ("approve(address,uint256)", ["address", "uint256"], ["spender", "amount"]),
    "mint": (f"mint({_MINT_T})", [_MINT_T],
             ["token0", "token1", "fee", "tick_lower", "tick_upper", "amount0_desired", "amount1_desired",
              "amount0_min", "amount1_min", "recipient", "deadline"]),
    "decrease": (f"decreaseLiquidity({_DEC_T})", [_DEC_T],
                 ["token_id", "liquidity", "amount0_min", "amount1_min", "deadline"]),
    "collect": (f"collect({_COL_T})", [_COL_T], ["token_id", "recipient", "amount0_max", "amount1_max"]),
    "burn": ("burn(uint256)", ["uint256"], ["token_id"]),
    "swap": (f"exactInputSingle({_SWAP_T})", [_SWAP_T],
             ["token_in", "token_out", "fee", "recipient", "amount_in", "amount_out_min", "sqrt_price_limit"]),
    "multicall": ("multicall(bytes[])", ["bytes[]"], ["data"]),
    "router_multicall": ("multicall(uint256,bytes[])", ["uint256", "bytes[]"], ["deadline", "data"]),
    "positions": ("positions(uint256)", ["uint256"], ["token_id"]),
    "quote": ("quoteExactInputSingle((address,address,uint256,uint24,uint160))",
              ["(address,address,uint256,uint24,uint160)"],
              ["token_in", "token_out", "amount_in", "fee", "sqrt_price_limit"]),
    "aggregate3": ("aggregate3((address,bool,bytes)[])", ["(address,bool,bytes)[]"], ["calls"]),
}
SEL: dict[str, str] = {k: selector(v[0]) for k, v in SPECS.items()}
KIND_BY_SEL: dict[str, str] = {v: k for k, v in SEL.items()}
_STRUCT_KINDS = {"mint", "decrease", "collect", "swap", "quote"}   # single tuple param -> flatten
_ADDR_FIELDS = {"token0", "token1", "recipient", "token_in", "token_out", "spender"}


def _b(h: str) -> bytes:
    return bytes.fromhex(h[2:] if h.startswith("0x") else h)


def _h(b: bytes) -> str:
    return "0x" + b.hex()


def _a(addr: str) -> str:
    return addr.lower()


def _enc(kind: str, args: list) -> str:
    sig, types, _ = SPECS[kind]
    return SEL[kind] + encode(types, args).hex()


# ----------------------------------------------------------------------------- builders
def enc_approve(spender: str, amount: int) -> str:
    return _enc("approve", [_a(spender), amount])


def enc_mint(token0: str, token1: str, fee: int, tick_lower: int, tick_upper: int, amount0_desired: int,
             amount1_desired: int, amount0_min: int, amount1_min: int, recipient: str, deadline: int) -> str:
    return _enc("mint", [(_a(token0), _a(token1), fee, tick_lower, tick_upper, amount0_desired, amount1_desired,
                          amount0_min, amount1_min, _a(recipient), deadline)])


def enc_decrease(token_id: int, liquidity: int, amount0_min: int, amount1_min: int, deadline: int) -> str:
    return _enc("decrease", [(token_id, liquidity, amount0_min, amount1_min, deadline)])


def enc_collect(token_id: int, recipient: str, amount0_max: int = UINT128_MAX, amount1_max: int = UINT128_MAX) -> str:
    return _enc("collect", [(token_id, _a(recipient), amount0_max, amount1_max)])


def enc_burn(token_id: int) -> str:
    return _enc("burn", [token_id])


def enc_exact_input_single(token_in: str, token_out: str, fee: int, recipient: str, amount_in: int,
                           amount_out_min: int, sqrt_price_limit: int = 0) -> str:
    return _enc("swap", [(_a(token_in), _a(token_out), fee, _a(recipient), amount_in, amount_out_min,
                          sqrt_price_limit)])


def enc_npm_multicall(inner: list[str]) -> str:
    return _enc("multicall", [[_b(d) for d in inner]])


def enc_router_multicall(deadline: int, inner: list[str]) -> str:
    return _enc("router_multicall", [deadline, [_b(d) for d in inner]])


def enc_positions(token_id: int) -> str:
    return _enc("positions", [token_id])


# ----------------------------------------------------------------------------- decoders
@dataclass(frozen=True)
class Decoded:
    kind: str
    args: dict


def decode_calldata(data: str) -> Decoded:
    """Decode calldata of any known kind. Raises ValueError on an unknown selector or malformed args."""
    raw = _b(data)
    sel = _h(raw[:4])
    kind = KIND_BY_SEL.get(sel)
    if kind is None:
        raise ValueError(f"unknown selector {sel}")
    _, types, names = SPECS[kind]
    try:
        vals = decode(types, raw[4:])
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"malformed {kind} calldata: {e}") from e
    if kind in _STRUCT_KINDS:
        vals = vals[0]
    args = dict(zip(names, vals))
    for k in _ADDR_FIELDS & args.keys():
        args[k] = args[k].lower()
    if kind == "aggregate3":
        args["calls"] = [(t.lower(), f, _h(d)) for t, f, d in args["calls"]]
    if "data" in args:
        args["data"] = [_h(d) for d in args["data"]]
    return Decoded(kind, args)


def dec_mint_return(ret: str) -> tuple[int, int, int, int]:
    """-> (tokenId, liquidity, amount0, amount1)"""
    v = decode(["uint256", "uint128", "uint256", "uint256"], _b(ret))
    return v[0], v[1], v[2], v[3]


def dec_pair_return(ret: str) -> tuple[int, int]:
    """decreaseLiquidity / collect -> (amount0, amount1)"""
    v = decode(["uint256", "uint256"], _b(ret))
    return v[0], v[1]


def dec_swap_return(ret: str) -> int:
    return decode(["uint256"], _b(ret))[0]


def dec_bool_return(ret: str) -> bool:
    return bool(decode(["bool"], _b(ret))[0])


def dec_positions_return(ret: str) -> dict:
    v = decode(["uint96", "address", "address", "address", "uint24", "int24", "int24", "uint128", "uint256",
                "uint256", "uint128", "uint128"], _b(ret))
    keys = ["nonce", "operator", "token0", "token1", "fee", "tick_lower", "tick_upper", "liquidity",
            "fee_growth_inside0_last_x128", "fee_growth_inside1_last_x128", "tokens_owed0", "tokens_owed1"]
    return dict(zip(keys, v))


def kind_of(data: str) -> str | None:
    return KIND_BY_SEL.get(_h(_b(data)[:4]))


__all__ = [n for n in dir() if n.startswith(("enc_", "dec_"))] + ["SPECS", "SEL", "Decoded", "decode_calldata",
                                                                  "kind_of", "UINT128_MAX", "UINT256_MAX",
                                                                  "MULTICALL3"]
