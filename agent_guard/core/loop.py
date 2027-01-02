from .config import enabled, for_path
from .event import Event
from .prose import NEXT_TURN, UNSCORED, check, configured, habits_file, limits_file
from .state import save, session_file, update

RECENT = 5


def score_reply(event: Event) -> None:
    cfg = for_path(event.cwd or ".")
    command = configured(cfg) if enabled(cfg, "prose") else ""
    notes, limits, missed = check(event.reply, command, cfg["root"])
    if limits or not command:
        save(limits_file(cfg["root"]), limits or {})
    if limits is not None:
        update(habits_file(event.app), [], lambda past: [*past, missed][-RECENT:])
    if limits is not None or notes:
        update(session_file(event.session_id, "warnings"), [],
               lambda queued: [w for w in queued if not w.startswith((UNSCORED, NEXT_TURN))] + notes)


def queue_warnings(session_id: str, warnings: list[str]) -> None:
    if warnings:
        update(session_file(session_id, "warnings"), [], lambda queued: queued + warnings)


def take_warnings(session_id: str) -> list[str]:
    return update(session_file(session_id, "warnings"), [], lambda queued: [])
