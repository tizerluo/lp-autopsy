"""Opt-in test boundary: use PYTHONPATH=tests/offline_guard:src with uv run pytest.

This file is not imported by the product. Offline tests still use their fake RPCs and temporary test keys.
"""
from pathlib import Path
import sys


def guard(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}:
        raise PermissionError("offline tests forbid network access")
    if event == "subprocess.Popen" and Path(str(args[0])).name == "security":
        raise PermissionError("offline tests forbid Keychain access")


sys.addaudithook(guard)
