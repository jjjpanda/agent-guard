import subprocess
import time
from pathlib import Path

from ..gate.files import toplevel
from . import allow, shell
from .allow import verify_command
from .config import enabled, for_path, resolve
from .event import Decision, Event
from .prose import NEXT_TURN, UNSCORED, check, configured, limits_file
from .state import load, pass_file, save, session_file, update, write


def ignored(path: str, root) -> bool:
    try:
        return subprocess.run(["git", "-C", str(root), "check-ignore", "-q", path], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def edited_paths(event: Event):
    if event.tool in ("edit", "write"):
        yield resolve(event.path, event.cwd)
    elif event.tool == "bash":
        commands = allow.write_commands(shell.without_heredocs(event.command), event.cwd)
        for stage, base in dict.fromkeys(commands):
            yield from (p for p in shell.write_set(stage, base, after=True) if "$" not in p)


def record_edit(event: Event) -> None:
    marked = set()
    for path in set(edited_paths(event)):
        cfg = for_path(path)
        root = cfg["root"] and toplevel(cfg["root"])
        if root and root not in marked and enabled(cfg, "stop") and not ignored(path, root):
            record_repo(event.session_id, str(root))
            marked.add(root)


def record_repo(session_id: str, key: str) -> None:
    at = time.time()

    def mark(edits: dict) -> dict:
        first = span(edits.get(key, 0))[0]
        return {**edits, key: [first if first > last_pass(key) else at, at]}

    update(session_file(session_id, "edits"), {}, mark)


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


def unverified(edits: dict) -> list[str]:
    return sorted(root for root, at in edits.items() if Path(root).is_dir() and span(at)[1] > last_pass(root))


def dirty(session_id: str) -> list[str]:
    kept = []

    def fresh(edits: dict) -> dict:
        kept[:] = unverified(edits)
        return {root: edits[root] for root in kept}

    update(session_file(session_id, "edits"), {}, fresh)
    return kept


def stop(event: Event) -> Decision:
    blocks = session_file(event.session_id, "blocks")
    count = load(blocks, 0) if event.stop_retry else 0
    roots = dirty(event.session_id) if count < for_path(event.cwd or ".")["stop_retries"] else []
    if roots or not event.stop_retry:
        save(blocks, count + 1 if roots else 0)
    if roots:
        listed = ", ".join(Path(root).as_posix() for root in roots)
        return Decision("deny", f"agent-guard: edited repo(s) are not verified since the last edit: {listed}. "
                        f"Run `{verify_command(event.session_id)}` and fix every failure before you stop. "
                        "Do not repeat your prior reply; only run the check or report what changed.")
    prose(event)
    return Decision()


def prose(event: Event) -> None:
    cfg = for_path(event.cwd or ".")
    command = configured(cfg) if enabled(cfg, "prose") else ""
    notes, limits = check(event.reply, command, cfg["root"])
    if limits or not command:
        save(limits_file(cfg["root"]), limits or {})
    if limits is not None or notes:
        update(session_file(event.session_id, "warnings"), [],
               lambda queued: [w for w in queued if not w.startswith((UNSCORED, NEXT_TURN))] + notes)


def queue_warnings(session_id: str, warnings: list[str]) -> None:
    if warnings:
        update(session_file(session_id, "warnings"), [], lambda queued: queued + warnings)


def take_warnings(session_id: str) -> list[str]:
    return update(session_file(session_id, "warnings"), [], lambda queued: [])
