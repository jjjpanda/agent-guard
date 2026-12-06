import sys
import time
from pathlib import Path

from .config import GUARD_ROOT, enabled, for_path, resolve
from .event import Decision, Event
from .guard import ignored
from .prose import check, limits_file
from .state import load, pass_file, save, session_file, update, write

ENTRY = (GUARD_ROOT / "guard.py").as_posix()


def record_edit(event: Event) -> None:
    if event.tool not in ("edit", "write"):
        return
    path = resolve(event.path, event.cwd)
    cfg = for_path(path)
    root = cfg["root"]
    if root is None or not enabled(cfg, "stop") or ignored(path, root):
        return
    at, key = time.time(), str(root)

    def mark(edits: dict) -> dict:
        first = span(edits.get(key, 0))[0]
        return {**edits, key: [first if first > last_pass(key) else at, at]}

    update(session_file(event.session_id, "edits"), {}, mark)


def span(value) -> list[float]:
    return list(value) if isinstance(value, list) else [value, value]


def edit_seconds(session_id: str, root) -> float:
    first = span(load(session_file(session_id, "edits"), {}).get(str(root), 0))[0]
    return time.time() - first if first else 0.0


def record_pass(root, started: float) -> None:
    write(pass_file(root), str(started))


def last_pass(root) -> float:
    try:
        return float(pass_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0


def dirty(session_id: str) -> list[str]:
    kept = []

    def fresh(edits: dict) -> dict:
        kept[:] = sorted(root for root, at in edits.items() if span(at)[1] > last_pass(root))
        return {root: edits[root] for root in kept}

    update(session_file(session_id, "edits"), {}, fresh)
    return kept


def verify_command(session_id: str) -> str:
    exe = Path(sys.executable).as_posix()
    python = f'"{exe}"' if " " in exe else exe
    return f'{python} -I -S "{ENTRY}" gate --dirty "{session_id}" --changed --run-tests'


def stop(event: Event) -> Decision:
    if not event.stop_retry:
        save(session_file(event.session_id, "prose"), False)
    roots = [] if event.stop_retry else dirty(event.session_id)
    if roots:
        listed = ", ".join(Path(root).as_posix() for root in roots)
        return Decision("deny", f"agent-guard: edited repo(s) are not verified since the last edit: {listed}. "
                        f"Run `{verify_command(event.session_id)}` and fix every failure before you stop.")
    return prose(event)


def prose(event: Event) -> Decision:
    blocked = session_file(event.session_id, "prose")
    if event.stop_retry and load(blocked, False):
        save(blocked, False)
        return Decision()
    cfg = for_path(event.cwd or ".")
    command = cfg["prose_command"] if enabled(cfg, "prose") else ""
    decision, limits = check(event.reply, command, cfg["root"])
    save(blocked, decision.action == "deny")
    if limits or not command:
        save(limits_file(cfg["root"]), limits)
    return decision


def queue_warnings(session_id: str, warnings: list[str]) -> None:
    if warnings:
        update(session_file(session_id, "warnings"), [], lambda queued: queued + warnings)


def take_warnings(session_id: str) -> list[str]:
    return update(session_file(session_id, "warnings"), [], lambda queued: [])
