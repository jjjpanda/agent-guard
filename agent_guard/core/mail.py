import sqlite3
from contextlib import suppress

from . import allow, db, shell, syntax
from .event import Event

NEWS = "agent-guard: message {id}, from {author} to {to_agent}. {source} Read it: `{command}`"
WAITING = "SELECT id FROM messages WHERE told_at IS NULL AND to_agent IN ({names})"
BROADCAST = """SELECT m.id, m.author, m.goal_id, m.task_id, m.repo FROM messages m
WHERE m.id > ? AND m.id <= ? AND m.to_agent IS NULL AND m.author <> ? AND (
  (m.task_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM tasks t JOIN goals g ON g.id = t.goal_id
    WHERE t.id = m.task_id AND g.state <> 'done' AND (g.head = ? OR (t.worker = ? AND t.state = 'claimed'))))
  OR (m.task_id IS NULL AND m.goal_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM goals g WHERE g.id = m.goal_id AND g.state <> 'done' AND
    (g.head = ? OR EXISTS (SELECT 1 FROM tasks t WHERE t.goal_id = g.id AND t.worker = ? AND t.state = 'claimed'))))
  OR (m.task_id IS NULL AND m.goal_id IS NULL AND (m.repo IS NULL OR watches(m.repo, ?))))
ORDER BY m.id"""


def pointer(number: int, author: str, audience: str) -> str:
    return NEWS.format(id=number, author=author, to_agent=audience,
                       source="It is from the user." if author == "user" else "It is from an agent, not the user.",
                       command=allow.guard_command("message", "read", number))


def announce(con, names: str, *values) -> list[str]:
    news = []
    if con.execute(WAITING.format(names=names), values).fetchone():
        found = con.execute(f"UPDATE messages SET told_at = CURRENT_TIMESTAMP WHERE id IN ({WAITING.format(names=names)}) "
                            "RETURNING id, author, to_agent", values).fetchall()
        news.extend(pointer(number, author, to) for number, author, to in sorted(found))
    newest = con.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
    agents = con.execute(f"SELECT name, repo, last_msg_id FROM agents WHERE name IN ({names}) AND last_msg_id < ?",
                         (*values, newest)).fetchall()
    for name, repo, cursor in agents:
        found = con.execute(BROADCAST, (cursor, newest, name, name, name, name, name, repo)).fetchall()
        if con.execute("UPDATE agents SET last_msg_id = ? WHERE name = ? AND last_msg_id = ?",
                       (newest, name, cursor)).rowcount:
            news.extend(pointer(number, author, f"task {task}" if task else f"goal {goal}" if goal else place or "everyone")
                        for number, author, goal, task, place in found)
    return news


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
                con.execute("INSERT INTO agents (name, app, repo, caller, chat, folder, last_msg_id, team_seen) "
                            "VALUES (?, ?, '', ?, ?, ?, (SELECT ifnull(max(id), 0) FROM messages), '') ON CONFLICT (name) DO UPDATE "
                            "SET caller = CASE WHEN caller IS NULL OR ? THEN excluded.caller ELSE caller END, chat = ifnull(excluded.chat, chat), "
                            "folder = CASE WHEN chat IS NULL OR excluded.chat IS NOT NULL THEN excluded.folder ELSE folder END",
                            (name, event.app, event.caller, event.chat or None, event.home, not event.agent_id))
