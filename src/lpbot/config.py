"""Config loading. All tunables live in config/*.yaml; code never hard-codes thresholds or pool addresses."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]          # .../lpbot
CONFIG_DIR = ROOT / "config"
FIXTURES_DIR = ROOT / "fixtures"


def load(name: str, config_dir: Path | None = None) -> dict:
    with open((config_dir or CONFIG_DIR) / f"{name}.yaml") as f:
        return yaml.safe_load(f)


@dataclass(frozen=True)
class PoolRef:
    chain: str
    address: str

    @classmethod
    def parse(cls, s: str) -> "PoolRef":
        chain, addr = s.split(":", 1)
        return cls(chain.strip(), addr.strip().lower())

    def __str__(self) -> str:
        return f"{self.chain}:{self.address}"


@dataclass(frozen=True)
class Slot:
    name: str
    cap_share: float
    klass: str            # "stock" | "meme"
    active: PoolRef
    backups: tuple[PoolRef, ...]


def slots(config_dir: Path | None = None) -> list[Slot]:
    t = load("targets", config_dir)
    return [Slot(n, float(s["cap_share"]), s["class"], PoolRef.parse(s["active"]),
                 tuple(PoolRef.parse(b) for b in s.get("backups") or ()))
            for n, s in t["slots"].items()]


def all_pools(config_dir: Path | None = None) -> list[PoolRef]:
    seen: dict[str, PoolRef] = {}
    for s in slots(config_dir):
        for p in (s.active, *s.backups):
            seen[str(p)] = p
    return list(seen.values())
