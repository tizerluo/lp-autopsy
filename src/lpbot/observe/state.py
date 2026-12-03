"""Durable JSONL and atomic sidecars, confined to the observation/scanner directories."""
import fcntl
import hashlib
import json
import os
from pathlib import Path


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_directory(path):
    path = Path(path)
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True)
        sync_dir(directory.parent)


def atomic_json(path, value):
    path = Path(path)
    ensure_directory(path.parent)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    with temporary.open("w") as handle:
        json.dump(value, handle, ensure_ascii=False, sort_keys=True, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    sync_dir(path.parent)


def read_lines(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_bytes().splitlines(keepends=True) if line.endswith(b"\n")]


def append(path, record):
    path = Path(path)
    ensure_directory(path.parent)
    data = (json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode()
    with path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size:
            handle.seek(size - 1)
        if size and handle.read(1) != b"\n":
            position, end = size, 0
            while position:
                start = max(0, position - 8192)
                handle.seek(start)
                chunk = handle.read(position - start)
                index = chunk.rfind(b"\n")
                if index >= 0:
                    end = start + index + 1
                    break
                position = start
            handle.seek(end)
            tail = handle.read()
            quarantine = path.with_name(path.name + ".partial-" + hashlib.sha256(tail).hexdigest()[:16])
            with quarantine.open("wb") as saved:
                saved.write(tail)
                saved.flush()
                os.fsync(saved.fileno())
            handle.truncate(end)
        handle.seek(0, os.SEEK_END)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    sync_dir(path.parent)


def atomic_text(path, text):
    path = Path(path)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    with temporary.open("w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    sync_dir(path.parent)
