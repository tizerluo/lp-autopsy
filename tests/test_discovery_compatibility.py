"""Real ea179f0 scanner vs current scanner over replayable, fully offline read transports."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from eth_abi import decode, encode

from lpbot import config
from lpbot.chain import abi
from lpbot.ops.runner import PaperRunner
from lpbot.rotation import onchain_scan as OS
from lpbot.rotation import onchain_universe as OU


BASELINE = "ea179f0"
CHAINS = ["bsc", "robinhood"]
NOW = 1_800_000_000
Q96, Q128 = 1 << 96, 1 << 128


def _address(number):
    return "0x" + format(number, "040x")


def _encoded(types, values):
    return "0x" + encode(types, values).hex()


def _legacy_modules(directory, monkeypatch):
    modules = []
    for stem in ("onchain_universe", "onchain_scan"):
        try:
            source = subprocess.run(
                ["git", "show", f"{BASELINE}:src/lpbot/rotation/{stem}.py"],
                cwd=config.ROOT, check=True, text=True, capture_output=True,
            ).stdout
        except subprocess.CalledProcessError:
            pytest.skip(f"historical git baseline {BASELINE} not present in clean open-source history")
        path = directory / f"legacy_{stem}.py"
        path.write_text(source)
        name = f"_test_ea179f0_{stem}"
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        modules.append(module)
    old_ou, old_os = modules
    old_os.OU = old_ou  # the old scan must use the old algorithms, not the current import
    return old_ou, old_os


class World:
    def __init__(self, chains):
        self.cfg = copy.deepcopy(chains)
        self.phase = 0
        self.queries, self.factory_reads, self.rpc_reads = [], [], []
        self.assets, self.pools, self.names = {}, {}, {}
        self.rpcs = {}
        for index, chain in enumerate(CHAINS, 1):
            cfg = chains[chain]
            stable, native = cfg["stables"][0].lower(), cfg["wrapped_native"].lower()
            meme_a, meme_b, stock = [_address(index * 100 + n) for n in (1, 2, 3)]
            names = {name: _address(index * 1000 + n) for n, name in enumerate(("meme_a", "meme_b", "stock", "quote", "late"), 1)}
            names["ref"] = cfg["usd_ref_pool"].lower()
            self.names[chain] = names
            self.assets[chain] = {
                stable: "USDT" if chain == "bsc" else "USDG",
                native: "WBNB" if chain == "bsc" else "WETH",
                meme_a: "MEMEA", meme_b: "MEMEB", stock: "TSLAB" if chain == "bsc" else "SPCX",
            }
            # One quote side in the old registry, both orientations. The very
            # active quote/quote pools must never crowd out legacy max_snap.
            self.pools[chain] = {
                names["meme_a"]: (meme_a, stable, 2500, 10),
                names["meme_b"]: (stable, meme_b, 2500, 11),
                names["stock"]: (stock, stable, 2500, 12),
                names["ref"]: (stable, native, 500, 13),
                names["quote"]: (native, stable, 3000, 14),
                names["late"]: (meme_a, stable, 500, 400_001),
            }
            self.rpcs[chain] = ReadRpc(self, chain)

    @property
    def now(self):
        return NOW + self.phase * 6 * 3600

    @property
    def head(self):
        return 400_000 + self.phase * 43_200

    def header(self, block):
        return {"number": hex(block), "timestamp": hex(NOW - 200_000 + block // 2),
                "hash": "0x" + format(block, "064x")}

    def created(self, chain, pool, index):
        token0, token1, fee, block = self.pools[chain][pool]
        return {"address": self.cfg[chain]["factory"].lower(), "blockNumber": hex(block), "logIndex": hex(index),
                "blockHash": self.header(block)["hash"], "removed": index == 0,
                "topics": [OU.POOL_CREATED, "0x" + token0[2:].rjust(64, "0"),
                           "0x" + token1[2:].rjust(64, "0"), hex(fee)],
                "data": _encoded(["int24", "address"], [50, pool])}

    def post(self, chain, body):
        self.queries.append((self.phase, chain, copy.deepcopy(body)))
        lo, hi = body["from_block"], body["to_block"]
        topic = abi.T_SWAP_PCS if self.cfg[chain]["dex"] == "pcs_v3" else abi.T_SWAP_UNI
        names = self.names[chain]
        counts = {names["meme_a"]: 10, names["meme_b"]: 8 if self.phase == 0 else 0,
                  names["stock"]: 6, names["ref"]: 40, names["quote"]: 40,
                  names["late"]: 4 if self.phase else 0}
        logs, transactions = [], []
        for pool_index, (pool, count) in enumerate(counts.items(), 1):
            for index in range(count):
                block = lo + index % (hi - lo)
                tx_hash = "0x" + format(lo * 10_000 + pool_index * 100 + index, "064x")
                amount0 = 10 ** 18 if index % 2 else -(10 ** 18)
                data_types = ["int256", "int256", "uint160", "uint128", "int24"]
                values = [amount0, -amount0, Q96, 10 ** 23, 0]
                if topic == abi.T_SWAP_PCS:
                    data_types += ["uint128", "uint128"]
                    values += [0, 0]
                log = {"address": pool, "block_number": block, "log_index": index,
                       "block_hash": self.header(block)["hash"], "removed": pool_index == 1 and index == 0,
                       "topic0": topic, "data": _encoded(data_types, values), "transaction_hash": tx_hash}
                fields = body["field_selection"]["log"]
                logs.append({key: value for key, value in log.items() if key in fields})
                tx = {"hash": tx_hash, "from": _address(900 + index % 2)}
                tx_fields = body["field_selection"].get("transaction", [])
                transactions.append({key: value for key, value in tx.items() if key in tx_fields})
        return {"data": [{"logs": logs, "transactions": transactions}], "next_block": hi}


class ReadRpc:
    def __init__(self, world, chain):
        self.world, self.chain = world, chain

    def head(self):
        self.world.rpc_reads.append((self.world.phase, self.chain, "head"))
        return self.world.head + OS.HEAD_MARGIN

    def block_header(self, block):
        self.world.rpc_reads.append((self.world.phase, self.chain, "header"))
        return self.world.header(block)

    def call(self, method, params, **kwargs):
        assert method == "eth_getBlockByNumber"
        return self.block_header(int(params[0], 16))

    def get_logs(self, frm, to, address, topics=None, **kwargs):
        self.world.rpc_reads.append((self.world.phase, self.chain, "get_logs"))
        self.world.factory_reads.append((self.world.phase, self.chain, frm, to, address, topics))
        if address.lower() != self.world.cfg[self.chain]["factory"].lower():
            return []  # BSC's second discovery-only v3 deployment has no pools in this input
        return [self.world.created(self.chain, pool, index)
                for index, pool in enumerate(self.world.pools[self.chain])
                if frm <= self.world.pools[self.chain][pool][3] <= to]

    def eth_call(self, to, data, block="latest", **kwargs):
        to = to.lower()
        method = "multicall" if to == abi.MULTICALL3.lower() and data.startswith(abi.SEL["aggregate3"]) else "eth_call"
        self.world.rpc_reads.append((self.world.phase, self.chain, method))
        if to == abi.MULTICALL3.lower() and data.startswith(abi.SEL["aggregate3"]):
            calls, = decode(["(address,bool,bytes)[]"], bytes.fromhex(data[10:]))
            results = [(True, bytes.fromhex(self._read(target.lower(), "0x" + calldata.hex())[2:]))
                       for target, _, calldata in calls]
            return _encoded(["(bool,bytes)[]"], [results])
        return self._read(to, data)

    def _read(self, to, data):
        selector = data[:10]
        if selector in (abi.SEL["getBlockNumber"], abi.SEL["arbBlockNumber"]):
            return _encoded(["uint256"], [self.world.head])
        if selector == abi.SEL["getCurrentBlockTimestamp"]:
            return _encoded(["uint256"], [self.world.now])
        if selector == abi.SEL["symbol"]:
            return _encoded(["string"], [self.world.assets[self.chain][to]])
        if selector == abi.SEL["decimals"]:
            return _encoded(["uint256"], [18])
        if selector == abi.SEL["balanceOf"]:
            return _encoded(["uint256"], [10 ** 24])
        token0, token1, fee, _ = self.world.pools[self.chain][to]
        rank = list(self.world.pools[self.chain]).index(to) + 1
        if selector == abi.SEL["token0"]:
            return _encoded(["address"], [token0])
        if selector == abi.SEL["token1"]:
            return _encoded(["address"], [token1])
        if selector == abi.SEL["fee"]:
            return _encoded(["uint256"], [fee])
        if selector == abi.SEL["tickSpacing"]:
            return _encoded(["uint256"], [50])
        if selector == abi.SEL["slot0"]:
            sp = Q96 * (10_000 + self.world.phase * rank) // 10_000
            fp = 3300 + (3300 << 16) if self.world.cfg[self.chain]["dex"] == "pcs_v3" else 0
            return _encoded(["uint160", "int24", "uint16", "uint16", "uint16", "uint256", "bool"],
                            [sp, 0, 0, 0, 0, fp, True])
        if selector == abi.SEL["liquidity"]:
            return _encoded(["uint256"], [10 ** 23])
        if selector in (abi.SEL["feeGrowthGlobal0X128"], abi.SEL["feeGrowthGlobal1X128"]):
            return _encoded(["uint256"], [self.world.phase * rank * (Q128 // 1000)])
        raise AssertionError((to, selector))


def _capture(out, result, phase):
    return {"phase": phase, "result": copy.deepcopy(result),
            "universe": (out / "universe_onchain.json").read_bytes(),
            "snapshots": {chain: (out / f"snapshots_{chain}.json").read_bytes()
                          if (out / f"snapshots_{chain}.json").exists() else None for chain in CHAINS},
            "history": json.loads((out / "history.jsonl").read_text().splitlines()[-1]),
            "discovery": {chain: json.loads((out / f"discovery_{chain}.json").read_text())
                          if (out / f"discovery_{chain}.json").exists() else None for chain in CHAINS}}


@pytest.fixture(params=["cold", "upgrade_incremental"])
def scans(request, tmp_path, monkeypatch):
    old_ou, old_os = _legacy_modules(tmp_path, monkeypatch)
    chains, targets = config.load("chains"), copy.deepcopy(config.load("targets"))
    targets["universe"].update(min_tvl_usd=1, min_vol24_usd=0, min_tx24=1, min_age_d=0.1)
    targets["universe"]["entry"]["min_eff_apr"] = 0
    cfg = {**old_ou.DEFAULTS, "windows": 2, "width": {chain: 20 for chain in CHAINS}, "max_snap": 3, "probe_usd": 1000.0}
    worlds = {"old": World(chains), "new": World(chains)}
    out = {name: tmp_path / name for name in worlds}
    for path in out.values():
        path.mkdir()
    for name, ou, os in (("old", old_ou, old_os), ("new", OU, OS)):
        world, real_hs = worlds[name], ou.HyperSync
        monkeypatch.setattr(os, "time", SimpleNamespace(time=lambda: 123456.0))
        monkeypatch.setattr(os, "config", SimpleNamespace(load=lambda name: copy.deepcopy(chains if name == "chains" else targets)))
        monkeypatch.setattr(os, "scan_cfg", lambda targets: copy.deepcopy(cfg))
        monkeypatch.setattr(os, "Rpc", lambda chain, use_hyperrpc=False, w=world: w.rpcs[chain])
        monkeypatch.setattr(ou, "HyperSync", lambda chain, w=world, cls=real_hs: cls(chain, post=lambda body: w.post(chain, body)))
    compared = []
    old_cold = old_os.run(out["old"], CHAINS, gt=False, now=worlds["old"].now)
    if request.param == "cold":
        new_cold = OS.run(out["new"], CHAINS, gt=False, now=worlds["new"].now)
        compared.append((_capture(out["old"], old_cold, 0), _capture(out["new"], new_cold, 0)))
    else:
        # An upgraded deployment starts with only legacy registries and files;
        # old quote/quote creation logs are behind next_block and cannot replay.
        shutil.copytree(out["old"], out["new"], dirs_exist_ok=True)
    for world in worlds.values():
        world.phase = 1
    old_next = old_os.run(out["old"], CHAINS, gt=False, now=worlds["old"].now)
    new_next = OS.run(out["new"], CHAINS, gt=False, now=worlds["new"].now)
    compared.append((_capture(out["old"], old_next, 1), _capture(out["new"], new_next, 1)))
    return SimpleNamespace(mode=request.param, worlds=worlds, out=out, compared=compared, old_ou=old_ou, old_os=old_os,
                           evidence_path=tmp_path / "compatibility-evidence.json")


def _write_evidence(scans):
    phases = []
    for old, new in scans.compared:
        phase, chains = old["phase"], {}
        for chain in CHAINS:
            rpc_counts = {name: dict(Counter(method for when, ch, method in world.rpc_reads if when == phase and ch == chain))
                          for name, world in scans.worlds.items()}
            hs_counts = {name: sum(when == phase and ch == chain for when, ch, _ in world.queries)
                         for name, world in scans.worlds.items()}
            snap_bytes = {name: sample["snapshots"][chain] for name, sample in (("old", old), ("new", new))}
            cand_bytes = {name: json.dumps(sample["result"]["chains"][chain]["cands"], default=str).encode()
                          for name, sample in (("old", old), ("new", new))}
            chains[chain] = {
                "hypersync_physical_calls": hs_counts, "rpc_physical_calls_by_kind": rpc_counts,
                "extra_rpc_calls": sum(rpc_counts["new"].values()) - sum(rpc_counts["old"].values()),
                "extra_multicalls": rpc_counts["new"].get("multicall", 0) - rpc_counts["old"].get("multicall", 0),
                "snapshot_bytes": {name: {"length": len(value), "sha256": hashlib.sha256(value).hexdigest()}
                                   for name, value in snap_bytes.items()},
                "candidate_bytes": {name: {"length": len(value), "sha256": hashlib.sha256(value).hexdigest()}
                                    for name, value in cand_bytes.items()},
            }
        phases.append({"phase": phase, "chains": chains, "legacy_result_equal": new["result"] == old["result"],
                       "legacy_universe_bytes_equal": new["universe"] == old["universe"]})
    scans.evidence_path.write_text(json.dumps({"baseline_commit": BASELINE, "scenario": scans.mode,
                                               "real_network_requests": 0, "measurement": "offline fake transport only",
                                               "phases": phases}, indent=2, sort_keys=True))


def test_real_legacy_scans_preserve_all_runner_artifacts_bytes(scans):
    for old, new in scans.compared:
        assert new["result"] == old["result"]
        assert new["universe"] == old["universe"]
        assert {key: value for key, value in new["history"].items() if key != "discovery"} == old["history"]
        assert set(new["history"]["discovery"]) == set(CHAINS)
        for chain in CHAINS:
            assert "error" not in old["result"]["chains"][chain], old["result"]
            assert "error" not in new["result"]["chains"][chain], new["result"]
            assert new["snapshots"][chain] == old["snapshots"][chain]
            old_cands, new_cands = (sample["result"]["chains"][chain]["cands"] for sample in (old, new))
            assert json.dumps(new_cands, default=str).encode() == json.dumps(old_cands, default=str).encode()
            assert new["discovery"][chain] is not None
            assert {"rows", "top_steady", "top_wash"} <= set(new["discovery"][chain])
            pools = {row["pool"] for row in new["discovery"][chain]["rows"]}
            assert scans.worlds["new"].names[chain]["ref"] in pools
            if scans.mode == "cold":
                assert scans.worlds["new"].names[chain]["quote"] in pools
            assert all(candidate["pool"] not in {scans.worlds["new"].names[chain]["ref"],
                                                  scans.worlds["new"].names[chain]["quote"]} for candidate in new_cands)
    assert all(scans.compared[-1][0]["result"]["chains"][chain]["cands"] for chain in CHAINS)

    for phase in {sample[0]["phase"] for sample in scans.compared}:
        old_queries = [(chain, body) for when, chain, body in scans.worlds["old"].queries if when == phase]
        new_queries = [(chain, body) for when, chain, body in scans.worlds["new"].queries if when == phase]
        assert len(new_queries) == len(old_queries) == 4  # two unchanged windows on each chain, no extra queries
        window = lambda item: (item[0], item[1]["from_block"], item[1]["to_block"], item[1]["logs"])
        assert list(map(window, new_queries)) == list(map(window, old_queries))
        for _, body in new_queries:
            assert {"data", "topic0", "transaction_hash"} <= set(body["field_selection"]["log"])
            assert {"hash", "from"} <= set(body["field_selection"]["transaction"])
            assert body.get("join_mode", "Default") == "Default"
    assert scans.worlds["new"].factory_reads == [entry for entry in scans.worlds["old"].factory_reads
                                                if scans.mode == "cold" or entry[0] == 1]
    _write_evidence(scans)


def test_runner_ignores_poisoned_discovery_files_and_uses_only_legacy_paths(scans, monkeypatch):
    out, now = scans.out["new"], scans.worlds["new"].now
    result = scans.compared[-1][1]["result"]
    runner = SimpleNamespace(dir=out.parent / "paper", ucfg={"top_n": 10, "onchain_file": str(out / "universe_onchain.json")},
                             ONCHAIN_MAX_AGE_S=PaperRunner.ONCHAIN_MAX_AGE_S)
    candidates_before = PaperRunner._onchain_candidates(runner, CHAINS, set(), now)
    assert candidates_before[1] == "ok" and candidates_before[0]
    sigma_before, target_pools = {}, {}
    for chain in CHAINS:
        target_pools[chain] = result["chains"][chain]["cands"][0]["pool"]
        path = out / f"snapshots_{chain}.json"
        data = json.loads(path.read_text())
        hist = [{"ts": now - (8 - index) * 7200 - 60, "sp": Q96 * (100000 + index % 3 * 10) // 100000}
                for index in range(9)]
        data[target_pools[chain]]["hist"] = hist
        path.write_text(json.dumps(data))
        sigma_before[chain] = PaperRunner._snapshot_sigma(runner, chain, target_pools[chain], now, {})
        assert sigma_before[chain] == scans.old_ou.sigma_from_snapshots(hist, now)
        assert sigma_before[chain] is not None and sigma_before[chain] > 0
        assert (out / f"discovery_{chain}.json").exists()

    legacy_names = {path.name for path in scans.out["old"].iterdir()}
    new_paths = {path.resolve() for path in out.glob("*.json") if path.name not in legacy_names}
    assert {f"discovery_{chain}.json" for chain in CHAINS} <= {path.name for path in new_paths}
    poison = {"key": "bsc:0xshadow", "chain": "bsc", "pool": "0xshadow", "eff_apr": 10 ** 99, "wash_score": 1.0,
              "hist": [{"ts": now - index * 60, "sp": 1 if index % 2 else Q96 * 10 ** 10} for index in range(20)]}
    for path in new_paths:
        path.write_text(json.dumps({"ts": now, "rows": [poison], "top_steady": [poison], "top_wash": [poison],
                                    "cands": [poison], target_pools["bsc"]: {"hist": poison["hist"]}}))

    reads, original = [], Path.read_text

    def read_text(path, *args, **kwargs):
        resolved = path.resolve()
        reads.append(resolved)
        assert resolved not in new_paths, "runner must not consume discovery or its extra snapshot files"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert PaperRunner._onchain_candidates(runner, CHAINS, set(), now) == candidates_before
    for chain in CHAINS:
        assert PaperRunner._snapshot_sigma(runner, chain, target_pools[chain], now, {}) == sigma_before[chain]
    assert {path.name for path in reads} == {"universe_onchain.json", "snapshots_bsc.json", "snapshots_robinhood.json"}


def test_discovery_sidecar_write_failure_does_not_change_legacy_scan_outputs(scans, monkeypatch):
    attempted, original = [], OS._save

    def save(path, payload):
        if path.name.startswith("discovery_"):
            attempted.append(path.name)
            raise OSError("synthetic discovery-only write failure")
        return original(path, payload)

    monkeypatch.setattr(OS, "_save", save)
    for world in scans.worlds.values():
        world.phase = 2
    old_result = scans.old_os.run(scans.out["old"], CHAINS, gt=False, now=scans.worlds["old"].now)
    new_result = OS.run(scans.out["new"], CHAINS, gt=False, now=scans.worlds["new"].now)
    assert attempted
    assert new_result == old_result
    assert (scans.out["new"] / "universe_onchain.json").read_bytes() == (scans.out["old"] / "universe_onchain.json").read_bytes()
    for chain in CHAINS:
        assert "error" not in new_result["chains"][chain]
        assert (scans.out["new"] / f"snapshots_{chain}.json").read_bytes() == (scans.out["old"] / f"snapshots_{chain}.json").read_bytes()
    old_history = json.loads((scans.out["old"] / "history.jsonl").read_text().splitlines()[-1])
    new_history = json.loads((scans.out["new"] / "history.jsonl").read_text().splitlines()[-1])
    assert {key: value for key, value in new_history.items() if key != "discovery"} == old_history
    assert all(summary.get("error_class") for summary in new_history["discovery"].values())
