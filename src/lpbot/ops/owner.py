"""Local owner requests for the paper runner. The journal, not the queue receipt, commits an action."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid

from lpbot import config

ACTIONS = {"resume_slot", "resume_pool", "reset_halt"}
IDENTITY_FIELDS = ("action", "target", "by", "note")


def validate_request(request: dict, expected_id: str | None = None) -> None:
    if not isinstance(request, dict):
        raise ValueError("owner request must be an object")
    request_id = request.get("id")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", request_id):
        raise ValueError("invalid owner request id")
    if expected_id is not None and request_id != expected_id:
        raise ValueError("owner request id does not match its filename")
    if request.get("by") != "owner":
        raise ValueError("owner actions require by=owner")
    if not isinstance(request.get("action"), str) or request["action"] not in ACTIONS:
        raise ValueError("unknown owner action")
    note = request.get("note")
    if not isinstance(note, str) or not note.strip() or len(note) > 2000:
        raise ValueError("owner note must contain 1-2000 characters")
    wall = request.get("wall")
    if isinstance(wall, bool) or not isinstance(wall, (int, float)) or not math.isfinite(wall):
        raise ValueError("owner request requires a finite wall time")
    target = request.get("target")
    if request["action"] == "reset_halt":
        if target is not None:
            raise ValueError("reset_halt takes no target")
    elif not isinstance(target, str) or not target or len(target) > 200:
        raise ValueError("owner resume requires a target")


def target_error(engine, request: dict) -> str | None:
    if request["action"] == "resume_slot" and request["target"] not in engine.slot_by_name:
        return "unknown logical slot"
    if request["action"] == "resume_pool" and request["target"] not in engine.slot_pools:
        return "unknown tracked slot pool"
    return None


def apply_owner(engine, request: dict) -> None:
    validate_request(request)
    error = target_error(engine, request)
    if error:
        raise ValueError(error)
    if request["action"] == "reset_halt":
        # A redundant reset must not silently rebase a healthy portfolio's drawdown peak.
        if engine.ks.halted or engine.ks.drawdown_alert is not None:
            engine.reset_halt()
    else:
        target = request["target"]
        management = engine._management
        line = management.lines.get(target) if management is not None else None
        if engine.ks.is_held(target) or (line is not None and line.held):
            engine.resume_slot(target)


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path: Path, record: dict, *, exclusive: bool = False) -> None:
    """Publish complete 0600 files atomically; an id may never overwrite another pending request."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".tmp-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            if exclusive:
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
            _sync_dir(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def same_request(a: dict, b: dict) -> bool:
    return all(a.get(key) == b.get(key) for key in IDENTITY_FIELDS)


def append_journal(path: Path, record: dict) -> None:
    """Owner operations are rare: publish old journal + whole new row atomically to avoid a torn commit row."""
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".owner-journal-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            if path.exists():
                with path.open("rb") as previous:
                    shutil.copyfileobj(previous, handle)
            handle.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            _sync_dir(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def recover_alert_tail(path: Path, recovery: Path) -> list[dict]:
    """Isolate torn trailing bytes before any new append; preserve a complete final JSON object lacking only LF."""
    if not path.exists():
        return []
    data = path.read_bytes()
    rows, boundary = [], 0
    for line in data.splitlines(keepends=True):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            row = None
        if isinstance(row, dict) or not line.strip():
            boundary += len(line)
            rows.append(row)
        else:
            # Only a trailing damaged suffix may be removed. Existing complete records must retain their bytes.
            remainder = data[boundary:]
            if any(_valid_alert_line(part) for part in remainder.splitlines()[1:]):
                boundary += len(line)
                continue
            recovery.mkdir(parents=True, exist_ok=True, mode=0o700)
            tail = recovery / ("alerts-tail-" + hashlib.sha256(remainder).hexdigest() + ".bin")
            if not tail.exists():
                with tempfile.NamedTemporaryFile(mode="wb", dir=recovery, prefix=".tail-", delete=False) as handle:
                    temporary = Path(handle.name)
                    try:
                        handle.write(remainder)
                        handle.flush()
                        os.fsync(handle.fileno())
                        os.replace(temporary, tail)
                        _sync_dir(recovery)
                    finally:
                        temporary.unlink(missing_ok=True)
            _sync_dir(recovery)
            with path.open("r+b") as handle:
                handle.truncate(boundary)
                handle.flush()
                os.fsync(handle.fileno())
            data = data[:boundary]
            break
    if data and not data.endswith(b"\n"):
        with path.open("ab") as handle:
            handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    return [row for row in rows if isinstance(row, dict)]


def _valid_alert_line(line: bytes) -> bool:
    try:
        return isinstance(json.loads(line), dict)
    except (ValueError, UnicodeDecodeError):
        return False


def request_action(state_dir, action: str, target: str | None, note: str, *, request_id: str | None = None,
                   clock=time.time) -> dict:
    """Queue only: no engine, store or RPC is opened, including while the runner is stopped."""
    request = {"id": uuid.uuid4().hex if request_id is None else request_id, "action": action,
               "target": target, "by": "owner", "note": note, "wall": clock()}
    validate_request(request)
    if action == "resume_pool":
        request["target"] = target = str(config.PoolRef.parse(target))
    base = Path(state_dir) / "owner_requests"
    pending, result = base / "pending" / f"{request['id']}.json", base / "results" / f"{request['id']}.json"

    def read(path):
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            return None

    def checked(existing, *, completed):
        original = existing.get("request", existing)
        if not same_request(original, request):
            raise ValueError("request id already belongs to a different owner request")
        return existing if completed else {"id": request["id"], "outcome": "queued", "request": existing}

    def remove_published():
        if read(pending) == request:  # remove only this publisher's envelope; never overwrite a committed receipt
            pending.unlink(missing_ok=True)
            _sync_dir(pending.parent)

    while True:
        existing = read(result)
        if existing is not None:
            return checked(existing, completed=True)
        queued = read(pending)
        existing = read(result)  # pending may just have completed, including a conflicting instruction
        if existing is not None:
            return checked(existing, completed=True)
        if queued is not None:
            return checked(queued, completed=False)
        try:
            write_json(pending, request, exclusive=True)
        except FileExistsError:
            continue
        existing = read(result)  # close the publication/completion window too
        if existing is not None:
            try:
                return checked(existing, completed=True)
            finally:
                remove_published()
        return {"id": request["id"], "outcome": "queued", "request": request}
