import hashlib
import re
import subprocess
import time
from pathlib import Path

from ..gate.files import git, toplevel
from . import allow, shell
from .allow import guard_command
from .config import enabled, for_path, resolve, trusted_repo
from .event import Decision, Event
from .prose import NEXT_TURN, UNSCORED, check, configured, limits_file
from .state import load, pass_file, save, session_file, update, write

COMMITS = re.compile(r"\bgit\b.*\b(?:commit|stash)\b", re.S)
REFS = ("rev-parse", "--branches", "--glob=refs/stas[h]", "HEAD")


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
            record_repo(event.session_id, str(root), not COMMITS.search(event.command))
            marked.add(root)


def refs(root) -> str:
    return hashlib.sha1((git(root, *REFS) or "").encode()).hexdigest()


def record_repo(session_id: str, key: str, undoable: bool = False) -> None:
    at = time.time()

    def mark(edits: dict) -> dict:
        old = span(edits.get(key, 0))
        if old[0] > last_pass(key):
            return {**edits, key: [old[0], at, *old[2:]]}
        return {**edits, key: [at, at, *([refs(key)] if undoable else [])]}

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


def undone(root: str, base: list) -> bool:
    return bool(base) and git(root, "status", "--porcelain", "--untracked-files=normal") == "" and refs(root) == base[0]


def unverified(edits: dict) -> list[str]:
    return sorted(root for root, at in edits.items()
                  if Path(root).is_dir() and span(at)[1] > last_pass(root) and not undone(root, span(at)[2:]))


def dirty(session_id: str) -> list[str]:
    kept = []

    def fresh(edits: dict) -> dict:
        kept[:] = unverified(edits)
        return {root: edits[root] for root in kept}

    update(session_file(session_id, "edits"), {}, fresh)
    return kept


def verify_command(session_id: str, flags: str = "--changed --run-tests") -> str:
    return guard_command("gate", "--dirty", f'"{session_id}"', flags)


def verify_steps(session_id: str, roots: list[str]) -> str:
    trust = {trusted_repo(for_path(root)) for root in roots}
    step = f"`{verify_command(session_id)}`"
    if len(trust) == 1:
        return step
    return f"`{verify_command(session_id, '--trusted-only --changed --run-tests')}` for the trusted repos, then {step} for the rest"


def stop(event: Event) -> Decision:
    blocks = session_file(event.session_id, "blocks")
    count = load(blocks, 0) if event.stop_retry else 0
    roots = dirty(event.session_id) if count < for_path(event.cwd or ".")["stop_retries"] else []
    if roots or not event.stop_retry:
        save(blocks, count + 1 if roots else 0)
    if roots:
        listed = ", ".join(Path(root).as_posix() for root in roots)
        return Decision("deny", f"agent-guard: edited repo(s) are not verified since the last edit: {listed}. "
                        f"Run {verify_steps(event.session_id, roots)} and fix every failure before you stop. "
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
