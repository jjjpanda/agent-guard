import re
import sqlite3
from contextlib import suppress

from . import db
from .event import Event

NAMED = re.compile(r"""(?:^|[\n;&|])\s*(?:&\s*)?(?:"[^"\n]*"|[^\s"';&|]+)\s+-I\s+-S\s+(?:"[^"\n]*guard\.py"|[^\s"';&|]*guard\.py)\s+"""
                   r"(?:team|review|feedback|message)\s[^\n;&|]*--as\s+([a-z]+-[0-9a-f]{4})(?![\w-])")
NEWS = "agent-guard: message {id}, from {author} to {to_agent}. It is from an agent, not the user. Read it: `{command}`"
WAITING = "SELECT id FROM messages WHERE told_at IS NULL AND to_agent IN ({names})"


def announce(con, names: str, *values) -> list[str]:
    from .allow import guard_command

    if not con.execute(WAITING.format(names=names), values).fetchone():
        return []
    found = con.execute(f"UPDATE messages SET told_at = CURRENT_TIMESTAMP WHERE id IN ({WAITING.format(names=names)}) "
                        "RETURNING id, author, to_agent", values).fetchall()
    return [NEWS.format(id=number, author=author, to_agent=to, command=guard_command("message", "read", number))
            for number, author, to in sorted(found)]


def for_name(name: str) -> str:
    with db.opened() as con:
        return "\n".join(announce(con, "?", name))


def for_caller(event: Event) -> list[str]:
    if "--wait" in event.command:
        return []
    with suppress(sqlite3.Error, OSError), db.opened(1) as con:
        return announce(con, "SELECT name FROM agents WHERE app = ? AND caller = ?", event.app, event.caller)
    return []


def learn(event: Event) -> None:
    names = set(NAMED.findall(event.command)) if event.tool == "bash" and event.caller else ()
    if own := [name for name in names if name.startswith(f"{event.app}-")]:
        with suppress(sqlite3.Error, OSError), db.opened(1) as con:
            for name in own:
                con.execute("INSERT INTO agents (name, app, repo, caller) VALUES (?, ?, '', ?) ON CONFLICT (name) DO UPDATE "
                            "SET caller = excluded.caller WHERE caller IS NULL OR ?", (name, event.app, event.caller, not event.agent_id))
