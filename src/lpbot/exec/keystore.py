"""Encrypted local hot-wallet key storage for optional live execution.

Security invariants:
- the private key is never written in plaintext anywhere (repo, logs, notes, state dirs) and never on a command
  line (argv is visible in `ps`): it moves only through stdin pipes and process memory;
- storage backend is either macOS Keychain (default on macOS) or an AES-256-CBC file (openssl, PBKDF2 200k iterations,
  default on Linux) whose passphrase is a separate file; both files mode 600 inside a mode-700 directory, outside the repo;
- there is deliberately NO export function: copying a key to another machine must be done explicitly by the operator;
- what is stored on disk next to the bot is only the PUBLIC record (address, backend, key name, created).

Loading checks that the decrypted key derives the recorded address and fails closed with a message that never contains
key material.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from coincurve import PrivateKey

from lpbot.exec.txsign import address_of, new_key

KEYCHAIN_SERVICE = "lpbot.hot-wallet"
DEFAULT_SECRETS_DIR = Path.home() / ".secrets"
_HEX64 = re.compile(rb"(?:0x)?[0-9a-fA-F]{64}")
_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"}


class KeyRefusal(RuntimeError):
    """Raised for every key problem; messages never include key material."""


@dataclass(frozen=True)
class WalletRecord:
    address: str
    backend: str              # "keychain" | "encfile"
    name: str                 # Keychain account / file stem
    created: str
    secrets_dir: str | None = None

    def to_json(self) -> str:
        return json.dumps(self.__dict__, indent=1)

    @staticmethod
    def load(path: Path) -> "WalletRecord":
        return WalletRecord(**json.loads(Path(path).read_text()))


def _check_name(name: str) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,63}", name):
        raise KeyRefusal("wallet name must be 3-64 chars of [a-z0-9._-]")


# ----------------------------------------------------------------------------- Keychain backend
def _keychain_put(name: str, hexkey: str) -> None:
    if sys.platform != "darwin":
        raise KeyRefusal("keychain backend requires macOS; use --backend encfile on Linux")
    # `security -i` reads commands from stdin: the secret never appears in argv
    cmd = f'add-generic-password -s {KEYCHAIN_SERVICE} -a {name} -l "lpbot hot wallet {name}" -w {hexkey}\n'
    r = subprocess.run(["security", "-i"], input=cmd.encode(), capture_output=True, timeout=30, env=_ENV)
    del cmd
    if r.returncode or b"error" in r.stderr.lower():
        raise KeyRefusal("Keychain write failed (details omitted)")


def _keychain_get(name: str) -> bytes:
    if sys.platform != "darwin":
        raise KeyRefusal("keychain backend requires macOS; use --backend encfile on Linux")
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"],
                       capture_output=True, timeout=30, env=_ENV)
    if r.returncode:
        raise KeyRefusal("Keychain read failed (no such wallet or access denied)")
    return r.stdout.strip()


def _keychain_exists(name: str) -> bool:
    if sys.platform != "darwin":
        return False
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name],
                       capture_output=True, timeout=30, env=_ENV)
    return r.returncode == 0


# ----------------------------------------------------------------------------- encrypted-file backend
def _enc_paths(secrets_dir: Path, name: str) -> tuple[Path, Path]:
    return secrets_dir / f"lpbot-{name}.key.enc", secrets_dir / f"lpbot-{name}.pass"


def _secure_dir(d: Path) -> None:
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    if d.stat().st_mode & 0o077:
        os.chmod(d, 0o700)


def _check_perms(*paths: Path) -> None:
    for p in paths:
        if not p.is_file() or p.stat().st_mode & 0o077:
            raise KeyRefusal(f"secret file missing or not mode 600: {p.name}")
    if paths and paths[0].parent.stat().st_mode & 0o077:
        raise KeyRefusal("secrets directory is not mode 700")


def _encfile_put(secrets_dir: Path, name: str, hexkey: str) -> None:
    _secure_dir(secrets_dir)
    kf, pf = _enc_paths(secrets_dir, name)
    if kf.exists() or pf.exists():
        raise KeyRefusal("refusing to overwrite an existing encrypted key")
    fd = os.open(pf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secrets.token_hex(32))
    r = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-salt",
                        "-out", str(kf), "-pass", f"file:{pf}"], input=hexkey.encode(), capture_output=True,
                       timeout=30, env=_ENV)
    if r.returncode or not kf.exists():
        raise KeyRefusal("encryption failed (details omitted)")
    os.chmod(kf, 0o600)


def _encfile_get(secrets_dir: Path, name: str) -> bytes:
    kf, pf = _enc_paths(secrets_dir, name)
    _check_perms(kf, pf)
    r = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-in", str(kf),
                        "-pass", f"file:{pf}"], capture_output=True, timeout=30, env=_ENV)
    if r.returncode:
        raise KeyRefusal("decryption failed (details omitted)")
    return r.stdout.strip()


# ----------------------------------------------------------------------------- public API
def create_wallet(record_path: Path, name: str, backend: str = "keychain", secrets_dir: Path | None = None) -> WalletRecord:
    """Generate a fresh key, store it with `backend`, verify it loads back to the same address, and write the PUBLIC
    record to `record_path` (refuses to overwrite). Returns the record; the key itself is never returned."""
    _check_name(name)
    record_path = Path(record_path)
    if record_path.exists():
        raise KeyRefusal(f"wallet record already exists: {record_path}")
    sd = Path(secrets_dir) if secrets_dir else DEFAULT_SECRETS_DIR
    key = new_key()
    addr = address_of(key)
    hexkey = key.secret.hex()
    try:
        if backend == "keychain":
            if _keychain_exists(name):
                raise KeyRefusal(f"Keychain already holds a wallet named {name}")
            _keychain_put(name, hexkey)
        elif backend == "encfile":
            _encfile_put(sd, name, hexkey)
        else:
            raise KeyRefusal(f"unknown backend {backend!r}")
    finally:
        del hexkey, key
    rec = WalletRecord(addr, backend, name, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       str(sd) if backend == "encfile" else None)
    if address_of(load_key(rec)) != addr:
        raise KeyRefusal("stored key does not load back to the generated address")
    record_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(record_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write(rec.to_json())
    return rec


def load_key(rec: WalletRecord) -> PrivateKey:
    """Key for `rec` into memory only; verifies it derives rec.address. Fails closed (KeyRefusal, no details)."""
    if rec.backend == "keychain":
        raw = _keychain_get(rec.name)
    elif rec.backend == "encfile":
        raw = _encfile_get(Path(rec.secrets_dir or DEFAULT_SECRETS_DIR), rec.name)
    else:
        raise KeyRefusal(f"unknown backend {rec.backend!r}")
    if not _HEX64.fullmatch(raw):
        raise KeyRefusal("stored secret is not a 32-byte hex key")
    h = raw[2:] if raw.startswith(b"0x") else raw
    try:
        key = PrivateKey(bytes.fromhex(h.decode()))
    except Exception:  # noqa: BLE001
        raise KeyRefusal("stored secret is not a valid key") from None
    finally:
        del raw, h
    if address_of(key).lower() != rec.address.lower():
        raise KeyRefusal("key/address mismatch")
    return key


def delete_test_keychain_entry(name: str) -> None:
    """Tests only: remove a Keychain entry created under a `lpbot-test-` name."""
    if not name.startswith("lpbot-test-"):
        raise KeyRefusal("only test wallets can be deleted programmatically")
    subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name],
                   capture_output=True, timeout=30, env=_ENV)
