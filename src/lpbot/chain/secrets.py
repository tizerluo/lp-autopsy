"""Runtime-only secrets. Values come from environment variables (`LPBOT_SECRET_<NAME>`) or macOS Keychain.

Hard rules:
- Never write a secret to disk, logs, fixtures, exceptions or repr().
- Any URL containing a secret must be built here and passed around as `SecretUrl`, whose repr is redacted.
"""
from __future__ import annotations

import os
import subprocess
import sys

_REGISTRY: set[str] = set()   # all secret values seen this process, for redaction

KEYCHAIN = {
    "hyperrpc": ("hyperrpc.envio.dev", os.environ.get("LPBOT_KEYCHAIN_ACCOUNT", "lpbot")),
    "hypersync": ("hypersync.envio.dev", os.environ.get("LPBOT_KEYCHAIN_ACCOUNT", "lpbot")),
}


def get(name: str) -> str:
    """Fetch a secret by logical name. Env override `LPBOT_SECRET_<NAME>` (runtime injection) wins."""
    env_key = f"LPBOT_SECRET_{name.upper()}"
    env = os.environ.get(env_key)
    if env:
        val = env
    else:
        if sys.platform != "darwin":
            raise RuntimeError(
                f"secret {name!r} not found in environment ({env_key}); macOS Keychain is unavailable on {sys.platform}"
            )
        if name not in KEYCHAIN:
            raise RuntimeError(f"unknown secret {name!r}; set {env_key} in environment")
        service, account = KEYCHAIN[name]
        try:
            val = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"secret {name!r} not found in environment ({env_key}) and `security` CLI is unavailable"
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"secret {name!r} not set in {env_key} and missing from Keychain ({service}/{account})"
            ) from exc
    if not val:
        raise RuntimeError(f"secret {name!r} is empty")
    _REGISTRY.add(val)
    return val


def redact(text: str) -> str:
    for v in _REGISTRY:
        if v:
            text = text.replace(v, "<redacted>")
    return text


class SecretUrl(str):
    """A str subclass whose repr/str-in-logs is redacted. Use .reveal() only at the HTTP call site."""

    def __repr__(self) -> str:  # noqa: D105
        return f"SecretUrl({redact(str.__str__(self))!r})"

    def safe(self) -> str:
        return redact(str.__str__(self))

    def reveal(self) -> str:
        return str.__str__(self)
