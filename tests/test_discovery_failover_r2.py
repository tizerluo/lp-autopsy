"""P2 R2: optional transaction enrichment cannot break the legacy scanner or its runner readers."""
from __future__ import annotations

import copy
import json
import math
import shutil
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from lpbot import config
from lpbot.chain import abi
from lpbot.ops.runner import PaperRunner
from lpbot.rotation import onchain_scan as OS
from lpbot.rotation import onchain_universe as OU
from test_discovery_compatibility import CHAINS, NOW, Q96, World, _address, _encoded, _legacy_modules


class FaultWorld(World):
    def __init__(self, chains):
        super().__init__(chains)
        self.fault, self.partial = None, {}
        for index, chain in enumerate(CHAINS, 1):
            token, pool = _address(index * 100 + 4), _address(index * 1000 + 7)
            self.assets[chain][token] = "MEMEC"
            self.names[chain]["meme_c"] = pool
            self.pools[chain][pool] = (token, chains[chain]["stables"][0].lower(), 2500, 15)

    def post(self, chain, body):
        response = super().post(chain, body)
        lo, hi = body["from_block"], body["to_block"]
        fields = body["field_selection"]["log"]
        tx_fields = body["field_selection"].get("transaction", [])
        topic = abi.T_SWAP_PCS if self.cfg[chain]["dex"] == "pcs_v3" else abi.T_SWAP_UNI
        page = response["data"][0]
        for index in range(9):
            block = lo + index % (hi - lo)
            tx_hash = "0x" + format(lo * 10_000 + 9000 + index, "064x")
            types = ["int256", "int256", "uint160", "uint128", "int24"]
            values = [10 ** 18, -(10 ** 18), Q96, 10 ** 23, 0]
            if topic == abi.T_SWAP_PCS:
                types += ["uint128", "uint128"]
                values += [0, 0]
            log = {"address": self.names[chain]["meme_c"], "block_number": block, "log_index": 100 + index,
                   "block_hash": self.header(block)["hash"], "removed": False, "topic0": topic,
                   "data": _encoded(types, values), "transaction_hash": tx_hash}
            page["logs"].append({key: value for key, value in log.items() if key in fields})
            tx = {"hash": tx_hash, "from": _address(975)}
            page["transactions"].append({key: value for key, value in tx.items() if key in tx_fields})
        if not tx_fields or self.fault is None:
            return response
        if self.fault == "join_http_400":
            raise HTTPError("https://offline.invalid/optional-join", 400, "unsupported transaction join", None, None)
        if self.fault == "bad_transactions":
            page["transactions"] = {"unexpected": "object instead of transaction array"}
            return response
        assert self.fault == "second_page_failure"
        if chain in self.partial:
            assert lo == self.partial[chain]["mid"] and hi == self.partial[chain]["hi"]
            raise HTTPError("https://offline.invalid/optional-page", 400, "second enriched page failed", None, None)
        mid = lo + (hi - lo) // 2
        self.partial[chain] = {"lo": lo, "mid": mid, "hi": hi}
        page["logs"] = [log for log in page["logs"] if log["block_number"] < mid]
        hashes = {log["transaction_hash"] for log in page["logs"]}
        page["transactions"] = [tx for tx in page["transactions"] if tx["hash"] in hashes]
        response["next_block"] = mid
        return response


class Clock:
    def __init__(self):
        self.value = 1000.0

    def read(self):
        return self.value


@pytest.fixture
def harness(tmp_path, monkeypatch):
    old_ou, old_os = _legacy_modules(tmp_path, monkeypatch)
    chains, targets = config.load("chains"), copy.deepcopy(config.load("targets"))
    targets["universe"].update(min_tvl_usd=1, min_vol24_usd=0, min_tx24=1, min_age_d=0.1)
    targets["universe"]["entry"]["min_eff_apr"] = 0
    cfg = {**old_ou.DEFAULTS, "windows": 2, "width": {chain: 20 for chain in CHAINS}, "max_snap": 5, "probe_usd": 1000.0}
    worlds = {name: FaultWorld(chains) for name in ("old", "new")}
    paths = {name: tmp_path / name for name in worlds}
    clock = Clock()
    for name, ou, os in (("old", old_ou, old_os), ("new", OU, OS)):
        world, real_hs = worlds[name], ou.HyperSync
        monkeypatch.setattr(os, "time", SimpleNamespace(time=clock.read, monotonic=clock.read))
        monkeypatch.setattr(os, "config", SimpleNamespace(load=lambda name: copy.deepcopy(chains if name == "chains" else targets)))
        monkeypatch.setattr(os, "scan_cfg", lambda targets: copy.deepcopy(cfg))
        monkeypatch.setattr(os, "Rpc", lambda chain, use_hyperrpc=False, w=world: w.rpcs[chain])
        monkeypatch.setattr(ou, "HyperSync", lambda chain, w=world, cls=real_hs:
                            cls(chain, post=lambda body: w.post(chain, body), sleep=lambda _: None))
    monkeypatch.setattr(OS, "_monotonic", clock.read, raising=False)
    old_os.run(paths["old"], CHAINS, gt=False, now=NOW)
    # Replay a common persisted price history, with enough observations for the
    # actual runner sigma reader. This is old cached state, not a new algorithm.
    target = NOW + 6 * 3600
    for chain in CHAINS:
        path = paths["old"] / f"snapshots_{chain}.json"
        data = json.loads(path.read_text())
        for record in data.values():
            original = record["hist"][0]
            record["hist"] = [{**original, "ts": target - (13 - index) * 7200,
                                "block": 400_000 + 2 * (target - (13 - index) * 7200 - NOW),
                                "sp": Q96 * (10000 + index % 3) // 10000} for index in range(13)]
        path.write_text(json.dumps(data))
    shutil.copytree(paths["old"], paths["new"])
    for world in worlds.values():
        world.phase = 1
    return SimpleNamespace(old_os=old_os, worlds=worlds, paths=paths, clock=clock, now=target)


def _runner_view(path, now):
    runner = SimpleNamespace(dir=path.parent / "paper", ucfg={"top_n": 5, "onchain_file": str(path / "universe_onchain.json")},
                             ONCHAIN_MAX_AGE_S=PaperRunner.ONCHAIN_MAX_AGE_S)
    candidates, reason = PaperRunner._onchain_candidates(runner, CHAINS, set(), now + 1)
    assert reason == "ok" and candidates is not None and len(candidates) == 5
    sigmas = {candidate["key"]: PaperRunner._snapshot_sigma(runner, candidate["chain"], candidate["pool"], now + 1, {})
              for candidate in candidates}
    assert all(value is not None and value > 0 for value in sigmas.values())
    return candidates, sigmas


@pytest.mark.parametrize("fault", ["join_http_400", "bad_transactions", "second_page_failure"])
def test_enrichment_failure_replays_whole_legacy_windows_and_keeps_runner_usable(harness, fault):
    old, new = harness.worlds["old"], harness.worlds["new"]
    old.fault = new.fault = fault  # the real old implementation never asks for the failing optional fields
    reference = harness.old_os.run(harness.paths["old"], CHAINS, gt=False, now=harness.now)
    result = OS.run(harness.paths["new"], CHAINS, gt=False, now=harness.now)
    for chain in CHAINS:
        assert "error" not in reference["chains"][chain]
        assert "error" not in result["chains"][chain], result["chains"][chain]
        a, b = reference["chains"][chain], result["chains"][chain]
        assert json.dumps(b["cands"], default=str).encode() == json.dumps(a["cands"], default=str).encode()
        assert (harness.paths["new"] / f"snapshots_{chain}.json").read_bytes() == (
            harness.paths["old"] / f"snapshots_{chain}.json").read_bytes()
        for field in ("sampled_blocks", "sampled_swaps", "sampled_in_registry", "active", "snapshotted", "measured", "candidates", "top"):
            assert b[field] == a[field]
        old_requests = [body for phase, ch, body in old.queries if phase == 1 and ch == chain]
        new_requests = [body for phase, ch, body in new.queries if phase == 1 and ch == chain]
        ordinary = [body for body in new_requests if not body["field_selection"].get("transaction")]
        enriched = [body for body in new_requests if body["field_selection"].get("transaction")]
        assert ordinary == old_requests  # original lo..hi and original fields, not the failed continuation point
        assert len(enriched) == (2 if fault == "second_page_failure" else 1)
        assert all(body["to_block"] == old_requests[0]["to_block"] for body in enriched)
        assert b["hypersync_calls"] == len(new_requests)
        payload = json.loads((harness.paths["new"] / f"discovery_{chain}.json").read_text())
        assert payload["rows"] and not payload["top_wash"]
        assert all(row["wash_score"] is None for row in payload["rows"])
        assert all(row["metrics"]["sample_count"] == row["metrics"]["valid_sample_count"] == 0
                   for row in payload["rows"])  # no partial optional samples survive to a ranking
    assert _runner_view(harness.paths["new"], harness.now) == _runner_view(harness.paths["old"], harness.now)


@pytest.mark.parametrize("sidecar", ["delay", "raise"])
def test_sidecar_runs_only_after_fresh_legacy_universe_is_published(harness, monkeypatch, sidecar):
    reference = harness.old_os.run(harness.paths["old"], CHAINS, gt=False, now=harness.now)
    expected_view = _runner_view(harness.paths["old"], harness.now)
    original, observed = OS._publish_discovery, []

    def publish(*args, **kwargs):
        path = harness.paths["new"] / "universe_onchain.json"
        visible = json.loads(path.read_text()) if path.exists() else {}
        observation = {"ts": visible.get("ts"), "bytes": path.read_bytes() if path.exists() else None}
        try:
            observation["runner"] = _runner_view(harness.paths["new"], harness.now)
        except AssertionError:
            observation["runner"] = None
        observed.append(observation)
        harness.clock.value += 3.0  # deterministic stand-in for a blocked sidecar; no sleep or background job
        assert path.read_bytes() == observation["bytes"]
        if sidecar == "raise":
            raise OSError("synthetic optional sidecar failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(OS, "_publish_discovery", publish)
    result = OS.run(harness.paths["new"], CHAINS, gt=False, now=harness.now)
    assert len(observed) == 2
    assert all(observation["ts"] == harness.now and observation["runner"] == expected_view for observation in observed)
    expected_bytes = (harness.paths["old"] / "universe_onchain.json").read_bytes()
    assert all(observation["bytes"] == expected_bytes for observation in observed)
    assert (harness.paths["new"] / "universe_onchain.json").read_bytes() == expected_bytes
    assert result == reference
    assert _runner_view(harness.paths["new"], harness.now) == expected_view
    history = json.loads((harness.paths["new"] / "history.jsonl").read_text().splitlines()[-1])
    for chain in CHAINS:
        seconds = history["discovery"][chain]["sidecar_secs"]
        assert isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds >= 3
