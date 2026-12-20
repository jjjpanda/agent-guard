import subprocess
import time
from contextlib import suppress
from pathlib import Path

from ..gate.files import toplevel
from . import allow, shell
from .allow import verify_command
from .config import enabled, for_path, resolve
from .event import Decision, Event
from .prose import ESCALATE, NEXT_TURN, UNSCORED, check, configured, evaluate, limits_file, reword, score, split
from .state import load, pass_file, save, session_file, update, write

HELD = "Reply held. A rewrite or the original will follow."


def ignored(path: str, root) -> bool:
    try:
        return subprocess.run(["git", "-C", str(root), "check-ignore", "-q", path], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def edited_paths(event: Event):
    if event.tool in ("edit", "write"):
        yield resolve(event.path, event.cwd)
    elif event.tool == "bash":
        commands = allow.write_commands(event.command, event.cwd)
        for stage, base in dict.fromkeys(commands):
            yield from shell.write_set(stage, base, after=True)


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


def stop(event: Event, prose_block: bool = True) -> Decision:
    if not event.stop_retry:
        save(session_file(event.session_id, "prose"), False)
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
    return prose(event, block=prose_block)


def apply_prose_strike(event: Event, cfg: dict, decision: Decision, block: bool, blocked, strikes_file) -> Decision:
    limit, strikes = max(1, cfg["prose_strikes"]), load(strikes_file, 0)
    next_strikes = min(limit, strikes + 1)
    save(strikes_file, next_strikes)
    if not block or next_strikes < limit:
        lead = ESCALATE if next_strikes >= limit else NEXT_TURN
        queue_warnings(event.session_id, [reword(decision.reason, lead)])
        return Decision()
    save(blocked, event.reply)
    return decision


def prose(event: Event, block: bool = True) -> Decision:
    blocked = session_file(event.session_id, "prose")
    strikes_file = session_file(event.session_id, "prose_strikes")
    paroled = event.stop_retry and load(blocked, False)
    save(blocked, False)
    cfg = for_path(event.cwd or ".")
    command = configured(cfg) if enabled(cfg, "prose") else ""
    cached = take_prose_cache(event.session_id, event.reply, command)
    decision, limits = check(event.reply, command, cfg["root"], cached=cached)
    if limits or not command:
        save(limits_file(cfg["root"]), limits or {})
    if limits is not None or decision.warnings:
        update(session_file(event.session_id, "warnings"), [],
               lambda queued: [w for w in queued if not w.startswith(UNSCORED)] + decision.warnings)
    if limits is None:
        return Decision()
    if decision.action != "deny" or paroled:
        save(strikes_file, max(0, load(strikes_file, 0) - (decision.action != "deny")))
        return Decision()
    return apply_prose_strike(event, cfg, decision, block, blocked, strikes_file)


def queue_warnings(session_id: str, warnings: list[str]) -> None:
    if warnings:
        update(session_file(session_id, "warnings"), [], lambda queued: queued + warnings)


def take_warnings(session_id: str) -> list[str]:
    return update(session_file(session_id, "warnings"), [], lambda queued: [])


def reset_turn(session_id: str) -> None:
    save(session_file(session_id, "prose"), False)
    save(session_file(session_id, "blocks"), 0)
    save(session_file(session_id, "display"), {})
    save(session_file(session_id, "prose_cache"), {})


def has_unverified_edits(session_id: str, cfg: dict) -> bool:
    if cfg["stop_retries"] <= 0:
        return False
    if not unverified(load(session_file(session_id, "edits"), {})):
        return False
    return load(session_file(session_id, "blocks"), 0) < cfg["stop_retries"]


def will_prose_block(session_id: str, cwd: str) -> tuple[bool, str, Path | None]:
    cfg = for_path(cwd or ".")
    command = configured(cfg) if enabled(cfg, "prose") else ""
    if not command or load(session_file(session_id, "prose"), False):
        return False, "", None
    if load(session_file(session_id, "prose_strikes"), 0) + 1 < max(1, cfg["prose_strikes"]):
        return False, "", None
    if has_unverified_edits(session_id, cfg):
        return False, "", None
    return True, command, cfg["root"]


def buffer_delta(buf: Path, message_id: str, index: int, delta: str) -> None:
    def add(old: dict) -> dict:
        chunks = dict(old["chunks"]) if old.get("id") == message_id else {}
        chunks[str(index)] = delta
        return {"id": message_id, "chunks": chunks}

    update(buf, {}, add)


def clear_buffer(buf: Path, message_id: str) -> None:
    with suppress(OSError):
        if load(buf, {}).get("id") == message_id:
            save(buf, {})


def already_blocked(session_id: str, text: str) -> bool:
    blocked = load(session_file(session_id, "prose"), False)
    return isinstance(blocked, str) and blocked.strip() == text.strip()


def will_reject(session_id: str, cwd: str, text: str) -> bool:
    if already_blocked(session_id, text):
        save(session_file(session_id, "hidden"), text)
        return True
    holding, command, root = will_prose_block(session_id, cwd)
    if not holding or not text.strip():
        return False
    configured_args = split(command)
    args = [arg for arg in configured_args if arg != "--ask"]
    result = score(text, args, root)
    rejected = evaluate(result, args)[0].action == "deny"
    reusable = rejected or args == configured_args
    save(session_file(session_id, "prose_cache"), {"reply": text, "command": command, "result": result} if reusable else {})
    if rejected:
        save(session_file(session_id, "hidden"), text)
    return rejected


def display(session_id: str, cwd: str, message_id: str, index: int, final: bool, delta: str) -> str | None:
    restored = "" if index else update(session_file(session_id, "hidden"), "", lambda _: "")
    if load(session_file(session_id, "prose"), False):
        restored = ""
    try:
        shown = display_batch(session_id, cwd, message_id, index, final, delta)
    except Exception:
        shown = None
    if not restored:
        return shown
    return f"{restored.rstrip()}\n\n{delta if shown is None else shown}"


def display_batch(session_id: str, cwd: str, message_id: str, index: int, final: bool, delta: str) -> str | None:
    buf = session_file(session_id, "display")
    held = load(buf, {}) if index else {}
    chunks = held["chunks"] if held.get("id") == message_id else {}
    if index and not chunks:
        return None
    chunks = {**chunks, str(index): delta}
    text = "".join(chunks[k] for k in sorted(chunks, key=int))
    if not final:
        if not index and not will_prose_block(session_id, cwd)[0]:
            return None
        try:
            buffer_delta(buf, message_id, index, delta)
        except Exception:
            clear_buffer(buf, message_id)
            return text
        return ""
    clear_buffer(buf, message_id)
    try:
        rejected = will_reject(session_id, cwd, text)
    except Exception:
        rejected = False
    if rejected:
        return HELD
    return text if index else None


def take_prose_cache(session_id: str, reply: str, command: str) -> dict | None:
    if not command or not reply.strip():
        return None
    cached = update(session_file(session_id, "prose_cache"), {}, lambda _: {})
    if cached.get("command") == command and cached.get("reply", "").strip() == reply.strip():
        result = cached.get("result")
        return result if isinstance(result, dict) else None
    return None
