import re
import sqlite3
import sys
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from .allow import guard_command
from .config import notes_dir, resolve, store_dir
from .event import Event

TABLES = ("""CREATE TABLE IF NOT EXISTS guard_calls (
  id         INTEGER PRIMARY KEY,
  app        TEXT NOT NULL,
  session    TEXT NOT NULL,
  action     TEXT NOT NULL,
  started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  report     TEXT
)""", """CREATE TABLE IF NOT EXISTS checks (
  repo       TEXT NOT NULL,
  remote     TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  base_sha   TEXT NOT NULL,
  result     TEXT NOT NULL CHECK (result IN ('pass', 'fail', 'no_tests')),
  ran_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (repo, remote, commit_sha)
)""")
CHANGES = {"bash", "edit", "write", "unparsed"}
FROZEN = "started_at < datetime('now', '-60 seconds')"
FIRST_WORD = re.compile(r"\s*([a-z]{1,12}[0-9]{0,2}|[A-Z][a-z]+-[A-Z][A-Za-z]+)(?=\s|$)")
NOTE = ('agent-guard: ABNORMAL. The guard froze on "{action}" at {at} (call {id}). That command may have run unchecked. '
        "This must be fixed. Finish the user's task first. Then check what the command did and find the cause. "
        "Write the cause and a suggested fix to a file in {notes}, run `{command}`, and ask the user to approve the fix.")


@contextmanager
def opened():
    store_dir().mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as con, con:
        for table in TABLES:
            con.execute(table)
        yield con


def action(event: Event) -> str:
    if event.tool != "bash":
        return event.name or event.tool
    first = FIRST_WORD.match(event.command)
    return (first[1] if first else "shell") + (" (has push)" if "push" in event.command else "")


def run(sql: str, *values) -> list[tuple]:
    with suppress(sqlite3.Error, OSError), opened() as con:
        return con.execute(sql, values).fetchall()
    return []


@contextmanager
def logged(event: Event):
    row = run("INSERT INTO guard_calls (app, session, action) VALUES (?, ?, ?) RETURNING id",
              event.app, event.session_id, action(event)) if event.tool in CHANGES else []
    try:
        yield
    finally:
        if row:
            run("DELETE FROM guard_calls WHERE id = ?", *row[0])


def freeze_note(app: str, session: str) -> str:
    rows = run(f"SELECT id, action, strftime('%H:%M', started_at, 'localtime') FROM guard_calls "
               f"WHERE app = ? AND session = ? AND report IS NULL AND {FROZEN} ORDER BY id", app, session)
    notes = notes_dir().as_posix()
    return "\n".join(NOTE.format(action=name, at=at, id=number, notes=notes, command=guard_command("report", number, "<file>"))
                     for number, name, at in rows)


def save_check(repo: str, remote: str, commit: str, base: str, result: str) -> None:
    with opened() as con:
        con.execute("INSERT OR REPLACE INTO checks (repo, remote, commit_sha, base_sha, result) VALUES (?, ?, ?, ?, ?)",
                    (repo, remote, commit, base, result))


def saved_check(repo: str, remote: str, commit: str) -> tuple[str, str]:
    with opened() as con:
        row = con.execute("SELECT result, base_sha FROM checks WHERE repo = ? AND remote = ? AND commit_sha = ?",
                          (repo, remote, commit)).fetchone()
    return row or ("", "")


def freezes() -> int:
    with opened() as con:
        rows = con.execute("SELECT id, datetime(started_at, 'localtime'), app, action, report FROM guard_calls "
                           f"WHERE {FROZEN} ORDER BY id").fetchall()
    for number, at, app, name, report in rows:
        print(f"{number}  {at}  {app}  {name}\n    {report or 'no report yet'}")
    if not rows:
        print("no frozen calls")
    return 0


def report(number: str, path: str) -> int:
    text = Path(resolve(path, "")).read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"{path} is empty")
    with opened() as con:
        if not con.execute("UPDATE guard_calls SET report = ? WHERE id = ?", (text, number)).rowcount:
            raise ValueError(f"no frozen call {number}")
    print(f"report saved for call {number}")
    return 0


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        return report(*argv[1:]) if argv[0] == "report" else freezes()
    except (sqlite3.Error, OSError, ValueError) as error:
        print(f"agent-guard: {error}", file=sys.stderr)
        return 1
