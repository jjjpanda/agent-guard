import sqlite3
from contextlib import suppress

from . import allow, db, shell, syntax
from .event import Event

NEWS = "agent-guard: message {id}, from {author} to {to_agent}. It is from an agent, not the user. Read it: `{command}`"
WAITING = "SELECT id FROM messages WHERE told_at IS NULL AND to_agent IN ({names})"


def announce(con, names: str, *values) -> list[str]:
    if not con.execute(WAITING.format(names=names), values).fetchone():
        return []
    found = con.execute(f"UPDATE messages SET told_at = CURRENT_TIMESTAMP WHERE id IN ({WAITING.format(names=names)}) "
                        "RETURNING id, author, to_agent", values).fetchall()
    return [NEWS.format(id=number, author=author, to_agent=to, command=allow.guard_command("message", "read", number))
            for number, author, to in sorted(found)]


def for_name(name: str) -> str:
    with db.opened() as con:
        return "\n".join(announce(con, "?", name))


def own_commands(event: Event) -> list[list[str]]:
    if event.tool != "bash" or "guard.py" not in event.command:
        return []
    found = (syntax.guard_args(words[1:], here) for words, here in allow.located(shell.without_heredocs(event.command), event.cwd)
             if syntax.interpreter(words[0], here))
    return [args for args in found if args]


def for_caller(event: Event) -> list[str]:
    if any(args[0] == "team" and "--wait" in args for args in own_commands(event)):
        return []
    with suppress(sqlite3.Error, OSError), db.opened(1) as con:
        return announce(con, "SELECT name FROM agents WHERE app = ? AND caller = ?", event.app, event.caller)
    return []


def learn(event: Event) -> None:
    names = {name for args in own_commands(event) for flag, name in zip(args, args[1:]) if flag == "--as"}
    if known := [name for name in names if name.startswith(f"{event.app}-") and event.caller]:
        with suppress(sqlite3.Error, OSError), db.opened(1) as con:
            for name in known:
                con.execute("INSERT INTO agents (name, app, repo, caller, chat, folder) VALUES (?, ?, '', ?, ?, ?) ON CONFLICT (name) DO UPDATE "
                            "SET caller = CASE WHEN caller IS NULL OR ? THEN excluded.caller ELSE caller END, chat = ifnull(excluded.chat, chat), "
                            "folder = CASE WHEN chat IS NULL OR excluded.chat IS NOT NULL THEN excluded.folder ELSE folder END",
                            (name, event.app, event.caller, event.chat or None, event.home, not event.agent_id))
