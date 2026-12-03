"""WP0: config, ABI decoding of recorded logs, snapshot helpers, secrets hygiene."""
import re

import pytest
import subprocess
from pathlib import Path

from lpbot import config, fixtures_io
from lpbot.chain import abi, secrets, snapshot

ROOT = Path(__file__).resolve().parents[1]


def test_slots_load():
    s = {x.name: x for x in config.slots()}
    assert set(s) == {"main", "satellite", "stock"}
    assert s["main"].active.chain == "bsc" and len(s["main"].backups) == 2
    assert abs(sum(x.cap_share for x in s.values()) - 1.333) < 1e-9
    assert len(config.all_pools()) == 9


def test_topics_are_keccak_of_signatures():
    assert abi.T_SWAP_UNI == "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
    assert abi.T_SWAP_PCS == "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
    assert abi.SEL["slot0"] == "0x3850c7bd" and abi.SEL["aggregate3"] == "0x82ad56cb"


def test_decode_recorded_logs(smoke_run):
    metas = fixtures_io.metas(smoke_run)
    n_swaps = 0
    for key, m in metas.items():
        evs = fixtures_io.events(smoke_run, m.chain, m.address)
        raw = fixtures_io.raw_logs(smoke_run, m.chain, m.address)
        swaps = [e for e in evs if type(e).__name__ == "SwapEvent"]
        n_swaps += len(swaps)
        expect = abi.T_SWAP_PCS if m.dex == "pcs_v3" else abi.T_SWAP_UNI
        assert sum(lg["topics"][0] == expect for lg in raw) == len(swaps)
        for e in swaps:   # sign convention: exactly one side into the pool
            assert (e.amount0 > 0) != (e.amount1 > 0)
    assert n_swaps > 50


def test_snapshots_consistent(smoke_run):
    metas = fixtures_io.metas(smoke_run)
    for key, m in metas.items():
        for fs in fixtures_io.full_snapshots(smoke_run, m.chain, m.address):
            ticks = snapshot.initialized_ticks(fs.bitmap, m.tick_spacing)
            assert ticks == sorted(fs.ticks)
            assert all(t.initialized for t in fs.ticks.values())
            # active liquidity == sum of liquidityNet of initialized ticks <= current tick (within the recorded words)
            lo_word = min(fs.bitmap)
            if all(t >= (lo_word << 8) * m.tick_spacing for t in fs.ticks):
                assert sum(t.liquidity_net for k, t in fs.ticks.items() if k <= fs.state.tick) >= 0


def test_lp_fee_share():
    from lpbot.types import PoolMeta, TokenMeta
    t = TokenMeta("0x0", "X", 18)
    pcs = PoolMeta("bsc", "0x1", "pcs_v3", t, t, 2500, 50, 3200 + (3200 << 16))
    assert pcs.lp_fee_share == pytest.approx((0.68, 0.68))
    uni = PoolMeta("robinhood", "0x2", "uni_v3", t, t, 500, 10, 4 + (4 << 4))
    assert uni.lp_fee_share == pytest.approx((0.75, 0.75))


def test_secret_url_redacted():
    secrets._REGISTRY.add("abcdef123456")
    u = secrets.SecretUrl("https://x.rpc/abcdef123456")
    assert "abcdef123456" not in repr(u) and "abcdef123456" not in u.safe()
    assert secrets.redact("err https://x.rpc/abcdef123456 boom") == "err https://x.rpc/<redacted> boom"


def test_no_secrets_on_disk():
    """No HyperRPC/HyperSync token-shaped strings in the repo (fixtures, code, config)."""
    try:
        toks = [secrets.get("hyperrpc"), secrets.get("hypersync")]
    except Exception:  # noqa: BLE001 - offline CI without Keychain: fall back to pattern scan only
        toks = []
    pat = re.compile(r"hypersync\.xyz/[0-9a-fA-F-]{16,}")
    for p in ROOT.rglob("*"):
        if p.is_file() and ".venv" not in p.parts and p.suffix in {".py", ".json", ".jsonl", ".yaml", ".md", ".log", ".txt"}:
            text = p.read_text(errors="ignore")
            assert not pat.search(text), p
            for t in toks:
                assert t not in text, p
