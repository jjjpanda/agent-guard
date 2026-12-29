import json
import re
import sqlite3
import sys
import zlib
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from .allow import guard_command
from .config import notes_dir, resolve, store_dir, under, watches
from .event import Event


def at(column: str, watch: tuple[str, ...] = ()) -> str:
    return f"EXISTS (SELECT 1 FROM json_each(?) WHERE under({column}, value))" if watch else f"{column} = ?"


def scope(repo: str, watch: tuple[str, ...]) -> str:
    return json.dumps(watch) if watch else repo


def in_goal(watch: tuple[str, ...] = ()) -> str:
    return f"({at('g.repo', watch)} OR EXISTS (SELECT 1 FROM tasks gt WHERE gt.goal_id = g.id AND {at('gt.task_repo', watch)}))"


IN_GOAL = in_goal()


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
)""", """CREATE TABLE IF NOT EXISTS reviews (
  id           INTEGER PRIMARY KEY,
  repo         TEXT NOT NULL,
  remote       TEXT NOT NULL,
  branch       TEXT NOT NULL,
  base_sha     TEXT NOT NULL,
  commit_sha   TEXT NOT NULL,
  brief        TEXT NOT NULL,
  author       TEXT NOT NULL,
  reviewer     TEXT CHECK (reviewer <> author),
  result       TEXT CHECK (result IN ('pass', 'skip', 'findings', 'second')),
  findings     TEXT,
  changed_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CHECK (result IS NULL OR reviewer IS NOT NULL)
)""", """CREATE TABLE IF NOT EXISTS agents (
  name      TEXT PRIMARY KEY,
  app       TEXT NOT NULL,
  repo      TEXT NOT NULL,
  idle_since TEXT,
  caller    TEXT,
  chat      TEXT,
  folder    TEXT,
  last_msg_id INTEGER NOT NULL DEFAULT 0,
  team_seen TEXT,
  last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)""", """CREATE TABLE IF NOT EXISTS goals (
  id        INTEGER PRIMARY KEY,
  title     TEXT NOT NULL,
  done_when TEXT NOT NULL,
  repo      TEXT NOT NULL,
  head      TEXT NOT NULL,
  handoff   TEXT,
  needs_review TEXT,
  state     TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'stopped', 'done'))
)""", """CREATE TABLE IF NOT EXISTS tasks (
  id         INTEGER PRIMARY KEY,
  goal_id    INTEGER NOT NULL REFERENCES goals (id),
  title      TEXT NOT NULL,
  done_when  TEXT NOT NULL,
  task_repo  TEXT,
  state      TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'claimed', 'done', 'back', 'split', 'merged')),
  worker     TEXT,
  past       TEXT NOT NULL DEFAULT '',
  result     TEXT,
  note       TEXT,
  last_seen  TEXT,
  changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CHECK ((state = 'open') = (worker IS NULL))
)""", "CREATE UNIQUE INDEX IF NOT EXISTS one_task ON tasks (worker) WHERE state = 'claimed'", """CREATE TABLE IF NOT EXISTS feedback (
  id         INTEGER PRIMARY KEY,
  repo       TEXT NOT NULL,
  author     TEXT NOT NULL,
  title      TEXT NOT NULL,
  reproduce  TEXT NOT NULL,
  impact     TEXT NOT NULL,
  state      TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)""", """CREATE TABLE IF NOT EXISTS messages (
  id         INTEGER PRIMARY KEY,
  repo       TEXT,
  goal_id    INTEGER,
  task_id    INTEGER,
  to_agent   TEXT,
  author     TEXT NOT NULL,
  text       TEXT NOT NULL,
  reply_to   INTEGER REFERENCES messages(id),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  told_at    TEXT
)""", """CREATE TABLE IF NOT EXISTS prs (
  goal_id INTEGER NOT NULL REFERENCES goals (id),
  repo    TEXT NOT NULL,
  number  INTEGER NOT NULL,
  seen    TEXT NOT NULL,
  task_id INTEGER,
  PRIMARY KEY (goal_id, repo)
)""", """CREATE TABLE IF NOT EXISTS rounds (
  review_id  INTEGER NOT NULL REFERENCES reviews (id),
  number     INTEGER NOT NULL,
  commit_sha TEXT NOT NULL,
  findings   TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  reviewer   TEXT,
  PRIMARY KEY (review_id, number)
)""", """CREATE TABLE IF NOT EXISTS events (
  id        INTEGER PRIMARY KEY,
  time      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  kind      TEXT NOT NULL CHECK (kind IN ('goal', 'task', 'review', 'check')),
  item_id   NOT NULL,
  goal_id   INTEGER,
  old_state TEXT,
  new_state TEXT NOT NULL,
  agent     TEXT
)""")
EVENT = "INSERT INTO events (kind, item_id, goal_id, old_state, new_state, agent) "
REVIEW_GOAL = f"(SELECT g.id FROM goals g WHERE 'goal-' || g.id = NEW.branch AND {IN_GOAL.replace('?', 'NEW.repo')})"
LOGGED = (
    ("goal_new", "INSERT ON goals", "'goal', NEW.id, NEW.id, NULL, NEW.state, NEW.head"),
    ("goal_state", "UPDATE OF state ON goals WHEN OLD.state <> NEW.state", "'goal', NEW.id, NEW.id, OLD.state, NEW.state, NEW.head"),
    ("task_new", "INSERT ON tasks", "'task', NEW.id, NEW.goal_id, NULL, NEW.state, NEW.worker"),
    ("task_state", "UPDATE OF state ON tasks WHEN OLD.state <> NEW.state",
     "'task', NEW.id, NEW.goal_id, OLD.state, NEW.state, coalesce(NEW.worker, OLD.worker)"),
    ("review_ask", "INSERT ON reviews", f"'review', NEW.id, {REVIEW_GOAL}, NULL, 'asked', NEW.author"),
    ("review_take", "UPDATE OF reviewer ON reviews WHEN OLD.reviewer IS NULL AND NEW.reviewer IS NOT NULL",
     f"'review', NEW.id, {REVIEW_GOAL}, 'asked', 'taken', NEW.reviewer"),
    ("review_free", "UPDATE OF reviewer ON reviews WHEN OLD.reviewer IS NOT NULL AND NEW.reviewer IS NULL",
     f"'review', NEW.id, {REVIEW_GOAL}, 'taken', 'asked', OLD.reviewer"),
    ("review_answer", "UPDATE OF result ON reviews WHEN OLD.result IS NOT NEW.result",
     f"'review', NEW.id, {REVIEW_GOAL}, 'taken', NEW.result, NEW.reviewer"),
)
TABLES += tuple(f"CREATE TRIGGER IF NOT EXISTS log_{name} AFTER {when} BEGIN {EVENT}VALUES ({values}); END"
                for name, when, values in LOGGED)
TABLES += tuple(f"CREATE TRIGGER IF NOT EXISTS keep_events_{verb} BEFORE {verb} ON events "
                "BEGIN SELECT RAISE(ABORT, 'events are append-only'); END" for verb in ("UPDATE", "DELETE"))
ADDED = (("tasks", "task_repo"), ("agents", "idle_since"), ("agents", "caller"), ("agents", "chat"), ("agents", "folder"), ("goals", "handoff"), ("goals", "needs_review"), ("rounds", "reviewer"), ("messages", "reply_to", "INTEGER REFERENCES messages(id)"))
ADDED += (("agents", "last_msg_id", "INTEGER NOT NULL DEFAULT 0",
           "UPDATE agents SET last_msg_id = (SELECT ifnull(max(id), 0) FROM messages)"),
          ("agents", "team_seen", "TEXT"))
VERSION = zlib.crc32(repr((TABLES, ADDED)).encode()) & 0x7FFFFFFF
SAME = "p.repo = reviews.repo AND p.remote = reviews.remote AND p.commit_sha = reviews.commit_sha"
NEWEST = f"NOT EXISTS (SELECT 1 FROM reviews p WHERE {SAME} AND p.id > reviews.id)"
REVIEW = ("SELECT *, (SELECT count(*) FROM reviews p WHERE p.repo = reviews.repo AND p.remote = reviews.remote "
          "AND p.branch = reviews.branch AND p.base_sha = reviews.base_sha AND p.result = 'findings' AND p.id <= reviews.id) "
          "+ (result IS NOT 'findings') AS round FROM reviews ")
CHANGES = {"bash", "edit", "write", "unparsed"}
FROZEN = "started_at < datetime('now', '-60 seconds')"
STOPPED = "started_at > datetime('now', '-15 seconds')"
TASK_FOLDER = re.compile(r"\.worktrees[\\/]+task-(\d{1,9})(?!\d)")
FIRST_WORD = re.compile(r"\s*([a-z]{1,12}[0-9]{0,2}|[A-Z][a-z]+-[A-Z][A-Za-z]+)(?=\s|$)")
NOTE = ('agent-guard: ABNORMAL. The guard froze on "{action}" at {at} (call {id}), or the user may have stopped the command. '
        "That command may have run unchecked. This must be fixed. Finish the user's task first. "
        "Then check what the command did and find the cause. Write the cause and a suggested fix to a file in {notes}, "
        "run `{command}`, and ask the user to approve the fix.")


def add_column(con, table: str, column: str, kind: str = "TEXT", fill: str = "") -> None:
    if any(row[1] == column for row in con.execute(f"PRAGMA table_info({table})")):
        return
    try:
        if fill:
            con.execute("BEGIN IMMEDIATE")
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        if fill:
            con.execute(fill)
            con.commit()
    except sqlite3.OperationalError as error:
        if "duplicate column" not in str(error).lower():
            raise
        con.rollback()


def set_up(con) -> None:
    mode = None
    with suppress(sqlite3.OperationalError):
        mode = con.execute("PRAGMA journal_mode = WAL").fetchone()
    for table in TABLES:
        con.execute(table)
    for column in ADDED:
        add_column(con, *column)
    if mode == ("wal",):
        con.execute(f"PRAGMA user_version = {VERSION}")


@contextmanager
def opened(wait: float = 5):
    notes_dir().mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store_dir() / "agent-guard.db", timeout=wait)) as con, con:
        if con.execute("PRAGMA user_version").fetchone() != (VERSION,):
            set_up(con)
        con.create_function("under", 2, lambda path, root: bool(path and root) and under(path, root))
        con.create_function("watches", 2, lambda path, folder: bool(path and folder) and watches(path, folder))
        yield con


def action(event: Event) -> str:
    if event.tool != "bash":
        return event.name or event.tool
    first = FIRST_WORD.match(event.command)
    return (first[1] if first else "shell") + (" (has push)" if "push" in event.command else "")


def run(sql: str, *values) -> list[tuple]:
    with suppress(sqlite3.Error, OSError), opened(1) as con:
        return con.execute(sql, values).fetchall()
    return []


def seen(events) -> None:
    text = "\n".join(f"{event.cwd}\n{event.path}\n{event.command}" for event in events)
    if numbers := set(TASK_FOLDER.findall(text)):
        with suppress(sqlite3.Error, OSError), opened(0.1) as con:
            con.execute(f"UPDATE tasks SET last_seen = CURRENT_TIMESTAMP WHERE id IN ({', '.join(numbers)})")


@contextmanager
def logged(event: Event):
    row = run("INSERT INTO guard_calls (app, session, action) VALUES (?, ?, ?) RETURNING id",
              event.app, event.session_id, action(event)) if event.tool in CHANGES else []
    try:
        yield
    finally:
        if row:
            run("DELETE FROM guard_calls WHERE id = ?", *row[0])


def clear_stopped(app: str, session: str) -> None:
    run(f"DELETE FROM guard_calls WHERE app = ? AND session = ? AND report IS NULL AND {STOPPED}", app, session)


def freeze_note(app: str, session: str) -> str:
    rows = run(f"SELECT id, action, strftime('%H:%M', started_at, 'localtime') FROM guard_calls "
               f"WHERE app = ? AND session = ? AND report IS NULL AND {FROZEN} ORDER BY id", app, session)
    notes = notes_dir().as_posix()
    return "\n".join(NOTE.format(action=name, at=at, id=number, notes=notes, command=guard_command("report", number, "<file>"))
                     for number, name, at in rows)


def rows(sql: str, *values) -> list[dict]:
    with opened() as con:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute(sql, values).fetchall()]


def save_handoff(number: int, head: str, text: str) -> None:
    with opened() as con:
        if not con.execute("UPDATE goals SET handoff = ?, head = '' WHERE id = ? AND head = ? AND state <> 'done'",
                           (text, number, head)).rowcount:
            raise ValueError(f"goal {number} is done or {head} is no longer its head")


def save_check(repo: str, remote: str, commit: str, base: str, result: str, failed=(), goal: int | None = None) -> None:
    state = f"{result}: {', '.join(failed)}" if failed else result
    with opened() as con:
        con.execute(EVENT + "VALUES ('check', ?, ?, (SELECT result FROM checks WHERE repo = ? AND remote = ? AND commit_sha = ?), "
                    "?, NULL)", (commit, goal, repo, remote, commit, state))
        con.execute("INSERT OR REPLACE INTO checks (repo, remote, commit_sha, base_sha, result) VALUES (?, ?, ?, ?, ?)",
                    (repo, remote, commit, base, result))


def saved_check(repo: str, remote: str, commit: str) -> tuple[str, str]:
    with opened() as con:
        row = con.execute("SELECT result, base_sha FROM checks WHERE repo = ? AND remote = ? AND commit_sha = ?",
                          (repo, remote, commit)).fetchone()
    return row or ("", "")


def add_review(*values) -> int:
    with opened() as con:
        return con.execute("INSERT INTO reviews (repo, remote, branch, base_sha, commit_sha, brief, author) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?)", values).lastrowid


def one_review(where: str, *values) -> dict | None:
    with opened() as con:
        con.row_factory = sqlite3.Row
        row = con.execute(REVIEW + where, values).fetchone()
    return dict(row) if row else None


def review(number: int) -> dict | None:
    return one_review("WHERE id = ?", number)


def newest_review(repo: str, remote: str, commit: str) -> dict | None:
    return one_review("WHERE repo = ? AND remote = ? AND commit_sha = ? ORDER BY id DESC LIMIT 1", repo, remote, commit)


def last_branch_review(repo: str, remote: str, branch: str) -> dict | None:
    return one_review("WHERE repo = ? AND remote = ? AND branch = ? AND result IS NOT NULL ORDER BY id DESC LIMIT 1",
                      repo, remote, branch)


def goal_of(branch: str, repo: str) -> dict | None:
    found = re.fullmatch(r"goal-([1-9][0-9]*)", branch)
    return goal_state(int(found[1]), repo) if found else None


def goal_state(goal_id: int, repo: str) -> dict | None:
    found = rows(f"SELECT g.id, g.needs_review FROM goals g WHERE g.id = ? AND {IN_GOAL}", goal_id, repo, repo)
    return found[0] if found else None


def clear_needs_review(goal_id: int) -> None:
    with opened() as con:
        con.execute("UPDATE goals SET needs_review = NULL WHERE id = ?", (goal_id,))


def take_review(number: int, name: str) -> bool:
    with opened() as con:
        return con.execute("UPDATE reviews SET reviewer = ?, changed_at = CURRENT_TIMESTAMP WHERE id = ? AND reviewer IS NULL "
                           f"AND author <> ? AND {NEWEST} AND NOT EXISTS (SELECT 1 FROM reviews p WHERE {SAME} AND p.reviewer = ?)",
                           (name, number, name, name)).rowcount == 1


def save_round(review_id: int, name: str, number: int, commit: str, findings: str | None) -> bool:
    with opened() as con:
        ok = con.execute(f"SELECT 1 FROM reviews WHERE id = ? AND reviewer = ? AND result IS NULL AND {NEWEST}",
                         (review_id, name)).fetchone()
        if not ok:
            return False
        con.execute("INSERT INTO rounds (review_id, number, commit_sha, findings, reviewer) VALUES (?, ?, ?, ?, ?)",
                    (review_id, number, commit, findings, name))
        return True


def rounds(review_id: int, name: str | None = None) -> list[dict]:
    return rows("SELECT review_id, number, commit_sha, findings, created_at FROM rounds "
                "WHERE review_id = ?1 AND (?2 IS NULL OR ifnull(reviewer, ?2) = ?2) ORDER BY number", review_id, name)


def answer_review(number: int, name: str, result: str, findings: str | None, commit: str | None = None) -> bool:
    with opened() as con:
        if commit:
            saved = con.execute("UPDATE reviews SET result = ?, findings = ?, commit_sha = ?, changed_at = CURRENT_TIMESTAMP "
                                f"WHERE id = ? AND reviewer = ? AND result IS NULL AND {NEWEST}",
                                (result, findings, commit, number, name)).rowcount == 1
        else:
            saved = con.execute("UPDATE reviews SET result = ?, findings = ?, changed_at = CURRENT_TIMESTAMP "
                                f"WHERE id = ? AND reviewer = ? AND result IS NULL AND {NEWEST}",
                                (result, findings, number, name)).rowcount == 1
        return saved


def answers(row: dict, result: str) -> list[str]:
    with opened() as con:
        rows = con.execute("SELECT findings FROM reviews WHERE repo = ? AND remote = ? AND commit_sha = ? AND result = ? ORDER BY id",
                           (row["repo"], row["remote"], row["commit_sha"], result))
        return [found for (found,) in rows]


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
