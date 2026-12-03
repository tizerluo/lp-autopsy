"""Open-source repository privacy & hygiene guardrails.

Uses SHA-256 digests (never plaintext) to verify that no sanitized operational wallet,
NFT token ID, private domain, or local Keychain identifier can ever re-enter the repository.
Also enforces generic structural patterns (no personal emails, no /Users/ paths, no hardcoded
wallet defaults in `src/lpbot/live/`).
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# SHA-256 digests of lowercase identifiers removed during open-source sanitization.
FORBIDDEN_DIGESTS: dict[str, str] = {
    "legacy_wallet": "20f1d7e0d9338214e22c4cc82ae2b9d15f3a1ddee57c7441185296e4a017f289",
    "private_domain_1": "4dec3fba0285e1667b3430c0a237cd625476304958b3fc34722cb298e8579f5e",
    "private_handle_1": "7adf9a95ee9b1135c587600f4ed7a4e924cb44b144ce46fe28716e815f8b142d",
    "private_handle_2": "0f5e15c90987243fdcc87bbcc261d6191c0593af70b1456cf923897f341b8e6a",
    "private_keychain": "1328ffd84368b26608349ffdc3827f051a6dcda572bd0b2fb9350269e2c6c307",
    "legacy_nft_1": "8adc365bf5f74b6167be78d18ee3636a6aff5357b339d2ce2da09ec43611a387",
    "legacy_nft_2": "05d7def11972a25be344ed03f771058e9c0ba31c0f22caf795fcf0fb534de089",
    "legacy_nft_3": "53752e24f48c6ba4e10d4e7363b8851317084cca0e5698da090ed47638313d4d",
    "legacy_nft_4": "a9090deeb5889f3551ba3d9ff9ed51cecdd7007c3cab7056feb024aaebd13173",
    "legacy_nft_5": "77476f10bf0303549c7494939aeb8988985db020f0912934fedec57d0f96b164",
    "legacy_nft_6": "4e8916a438e02152b512ca45efda36183ddb39601fa7b2c96578fe2e7ee21891",
    "private_repo_1": "570917cc2f38edb369e6861dba2965dbbdaa0b67609220ba72cb8970c400565f",
    "private_ns_1": "ddbda6e849ec51588ba30e5e3bd24e022303dc780322e1b04c73bf35a9dbb9fe",
    "live_block_1": "ce8ccc02ba28fee2cd7dcf80219fba82471d32311dbded578a05522442c62a1a",
    "live_block_2": "44d44f7a193ea4380986a4513b1daca183a7e06358c59576e1b9b515ed3bc217",
    "live_block_3": "4f5ab2c168118c891a1e4be65bf51a2ea89f1cfe8e9403382e43ff2ed132058e",
    "live_block_4": "f1dc0f59592d593dcb6aa94a456fdf74564dbebf6bc6057cb45cc1b779ebd6ad",
    "audit_block_1": "c45155a7bcedf87785640b576b1f3a6f9d0e60a602aa2e6517704677474eff06",
}

SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"}
TEXT_EXTS = {
    ".py", ".md", ".yaml", ".yml", ".json", ".jsonl", ".jsonc", ".toml",
    ".js", ".mjs", ".css", ".html", ".txt", ".sh", ".example", "",
}

_TOKEN_RE = re.compile(r"0x[0-9a-fA-F]{40}|[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+|[a-zA-Z0-9_-]{6,}|\b[0-9]{7}\b")
_PERSONAL_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|qq|163|126|outlook|hotmail|icloud|protonmail)\.com\b", re.I)
_WORKERS_DEV_RE = re.compile(r"https?://([a-z0-9-]+(?:\.[a-z0-9-]+)*)\.workers\.dev\b", re.I)
_HOME_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+)")


def _iter_repo_text_files():
    for path in sorted(ROOT.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() not in TEXT_EXTS:
            continue
        if path.stat().st_size > 2 * 1024 * 1024:
            continue
        yield path


def test_no_sanitized_identifiers_present():
    forbidden = {v: k for k, v in FORBIDDEN_DIGESTS.items()}
    hits: list[str] = []
    for path in _iter_repo_text_files():
        rel = path.relative_to(ROOT)
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        # Check extracted tokens and dot-separated domain slices
        seen: set[str] = set()
        for m in _TOKEN_RE.finditer(text):
            tok = m.group(0).lower()
            seen.add(tok)
            if "." in tok:
                parts = tok.split(".")
                for i in range(len(parts) - 1):
                    seen.add(".".join(parts[i:]))
                for part in parts:
                    seen.add(part)
        for tok in seen:
            digest = hashlib.sha256(tok.encode()).hexdigest()
            if digest in forbidden:
                hits.append(f"{rel}: matched forbidden token class {forbidden[digest]}")
    assert not hits, "Forbidden sanitized identifiers found:\n" + "\n".join(hits)


def test_no_personal_emails_home_paths_or_live_workers_urls():
    hits: list[str] = []
    for path in _iter_repo_text_files():
        rel = path.relative_to(ROOT)
        if rel == Path("tests/test_oss_hygiene.py"):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if m := _PERSONAL_EMAIL_RE.search(text):
            hits.append(f"{rel}: personal email {m.group(0)}")
        if m := _HOME_PATH_RE.search(text):
            hits.append(f"{rel}: absolute user home path {m.group(0)}")
        for m in _WORKERS_DEV_RE.finditer(text):
            host = m.group(1).lower()
            if not host.endswith(".example") and host != "example":
                hits.append(f"{rel}: non-example workers.dev URL {m.group(0)}")
    assert not hits, "Privacy hygiene violations:\n" + "\n".join(hits)


def test_no_hardcoded_wallet_defaults_in_live_modules():
    live_dir = ROOT / "src/lpbot/live"
    addr_default = re.compile(r'(?:address|wallet|default)\s*=\s*["\']0x[0-9a-fA-F]{40}["\']')
    hits = []
    for path in sorted(live_dir.glob("*.py")):
        if m := addr_default.search(path.read_text(encoding="utf-8")):
            hits.append(f"{path.name}: {m.group(0)}")
    assert not hits, "Hardcoded wallet default in live module:\n" + "\n".join(hits)


def test_no_internal_agent_copy_in_dashboard_or_docs():
    ui_rx = re.compile(r"\b(?:Claude|Astra)\b")
    hits = []
    for sub in ("src/lpbot/dashboard", "fixtures/dashboard_data"):
        for path in sorted((ROOT / sub).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".woff2":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if m := ui_rx.search(text):
                hits.append(f"{path.relative_to(ROOT)}: {m.group(0)}")
    doc_rx = re.compile(r"\b(?:Astra|MISSION-LOG)\b|\.\./\.\./MISSION-LOG")
    for sub in ("docs", "tests"):
        for path in sorted((ROOT / sub).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix.lower() not in {".md", ".py"}:
                continue
            if path.relative_to(ROOT) == Path("tests/test_oss_hygiene.py"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if m := doc_rx.search(text):
                hits.append(f"{path.relative_to(ROOT)}: {m.group(0)}")
    assert not hits, "Internal agent/process copy found:\n" + "\n".join(hits)


def test_required_oss_files_exist():
    for rel in ("LICENSE", "SECURITY.md", "README.md", "README.zh-CN.md", ".env.example",
                ".gitignore", "Dockerfile", "docker-compose.yml", "skills/lpbot/SKILL.md",
                "docs/empirical-findings.md", "docs/adding-a-chain.md",
                ".github/workflows/ci.yml"):
        assert (ROOT / rel).is_file(), f"missing required OSS file: {rel}"
