import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from .config import state_dir


def session_file(session_id: str, kind: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id or "default")
    return state_dir() / kind / f"{safe}.json"


def pass_file(root) -> Path:
    digest = hashlib.sha1(os.path.normcase(os.path.realpath(root)).encode()).hexdigest()[:16]
    return state_dir() / "passed" / digest


def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save(path: Path, data) -> None:
    if not data:
        path.unlink(missing_ok=True)
        return
    write(path, json.dumps(data))


@contextmanager
def locked(path: Path):
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + 3
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except (FileExistsError, PermissionError):
            with suppress(OSError):
                if time.time() - lock.stat().st_mtime > 2:
                    lock.unlink()
                    continue
            if time.time() > deadline:
                raise TimeoutError(f"state lock busy: {lock}")
            time.sleep(0.02)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def update(path: Path, default, change):
    with locked(path):
        old = load(path, default)
        save(path, change(old))
    return old


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    for attempt in range(20):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == 19:
                os.unlink(temp)
                raise
            time.sleep(0.05)
