import json
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from unittest import mock

from agent_guard.adapters import antigravity, claude, codex, opencode
from agent_guard.core import db, guard
from agent_guard.core.config import notes_dir, store_dir
from agent_guard.core.event import FIX, Decision, Event

from .helpers import RepoCase

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "tests" / "guard_entry.py"
HANG = """
import sys, time
sys.path.insert(0, sys.argv[1])
from agent_guard.core import guard
from agent_guard.core.event import Decision, Event
guard.TIMEOUT = 60
guard.judge = lambda event: print("in", flush=True) or time.sleep(60)
guard.decide(Event("bash", command="git push origin x", session_id="s1", app=sys.argv[2]))
"""
SLOW = """
import sys, time
sys.path.insert(0, sys.argv[1])
from agent_guard.core import guard
guard.TIMEOUT = 0.05
guard.judge = lambda event: time.sleep(60)
from agent_guard.adapters import claude, codex, antigravity, opencode
raise SystemExit({"claude": claude, "codex": codex, "antigravity": antigravity, "opencode": opencode}[sys.argv[2]].main())
"""


class FreezeTest(RepoCase):
    def rows(self):
        return db.run("SELECT id, app, action FROM guard_calls")

    def freeze(self, app):
        hung = subprocess.Popen([sys.executable, "-B", "-c", HANG, str(ROOT), app], stdout=subprocess.PIPE, text=True)
        self.assertEqual(hung.stdout.readline().strip(), "in")
        hung.kill()
        hung.wait()
        hung.stdout.close()

    def age(self, seconds=61):
        db.run(f"UPDATE guard_calls SET started_at = datetime('now', '-{seconds} seconds')")

    def notes(self):
        base = {"session_id": "s1", "cwd": str(self.repo), "hook_event_name": "UserPromptSubmit"}
        later = {"conversationId": "s1", "cwd": str(self.repo), "hookEventName": "PreInvocation", "invocationNum": 3}
        found = {
            "claude": claude.handle(base),
            "codex": codex.handle(base),
            "antigravity": antigravity.handle(later),
            "opencode": opencode.handle({"event": "context", "session": "s1", "cwd": str(self.repo)}),
        }
        return {app: json.dumps(out) for app, out in found.items()}

    def guard(self, *args):
        return subprocess.run([sys.executable, "-I", "-S", str(ENTRY), *args], capture_output=True, text=True,
                              encoding="utf-8", timeout=90)

    def test_finished_and_crashed_calls_leave_no_row(self):
        seen = []
        with mock.patch.object(guard, "judge", side_effect=lambda event: seen.extend(self.rows()) or Decision()):
            guard.decide(Event("bash", command="ls", app="claude"))
            guard.decide(Event("read", path="a.py", app="claude"))
        self.assertEqual([row[1:] for row in seen], [("claude", "ls")])
        with mock.patch.object(guard, "judge", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            guard.decide(Event("bash", command="ls"))
        self.assertEqual(self.rows(), [])

    def test_action_holds_no_secrets(self):
        cases = {"git push": "git (has push)", "TOKEN=abc curl x": "shell", "curl -H 'k: abc' x": "curl",
                 "cd x && git push": "cd (has push)", "": "shell",
                 "ghp_EXAMPLE1234567890": "shell", "Set-Content a x": "Set-Content",
                 "python3 script.py": "python3", "pip3 install foo": "pip3", "base64 file": "base64",
                 "Get-ChildItem": "Get-ChildItem", "abcdefghijklmnop": "shell",
                 "sk-abcdefghijklmnopq": "shell", "AIzaSyAbCdEfGhIjKlMn": "shell", "a1b2c3d4e5f6": "shell"}
        self.assertEqual({k: db.action(Event("bash", command=k)) for k in cases}, cases)
        self.assertEqual(db.action(Event("edit", name="Edit", path="secret.py")), "Edit")

    def prompts(self, session="s1"):
        base = {"session_id": session, "cwd": str(self.repo), "hook_event_name": "UserPromptSubmit"}
        first = {"conversationId": session, "cwd": str(self.repo), "hookEventName": "PreInvocation", "invocationNum": 0}
        found = {
            "claude": claude.handle(base),
            "codex": codex.handle(base),
            "antigravity": antigravity.handle(first),
            "opencode": opencode.handle({"event": "context", "session": session, "cwd": str(self.repo)}),
        }
        return {app: json.dumps(out) for app, out in found.items()}

    def test_stopped_call_is_dropped_on_user_prompt(self):
        for app in ("claude", "codex", "antigravity", "opencode"):
            self.freeze(app)
        antigravity.handle({"conversationId": "s1", "cwd": str(self.repo), "hookEventName": "PreInvocation", "invocationNum": 1})
        self.assertEqual([row[1] for row in self.rows()], ["claude", "codex", "antigravity", "opencode"])
        self.prompts()
        self.assertEqual(self.rows(), [])
        self.age()
        self.assertFalse([app for app, text in self.notes().items() if "ABNORMAL" in text])

    def test_prompt_keeps_old_reported_and_other_session_rows(self):
        with db.opened() as con:
            con.execute("INSERT INTO guard_calls (app, session, action, started_at) VALUES "
                        "('claude', 's1', 'old', datetime('now', '-16 seconds')), "
                        "('claude', 's1', 'reported', datetime('now', '-2 seconds')), "
                        "('claude', 's2', 'other', datetime('now', '-2 seconds')), "
                        "('codex', 's1', 'other-app', datetime('now', '-2 seconds'))")
            con.execute("UPDATE guard_calls SET report = 'done' WHERE action = 'reported'")
        claude.handle({"session_id": "s1", "cwd": str(self.repo), "hook_event_name": "UserPromptSubmit"})
        self.assertEqual([row[2] for row in self.rows()], ["old", "reported", "other", "other-app"])
        self.age()
        note = json.dumps(claude.handle({"session_id": "s1", "cwd": str(self.repo), "hook_event_name": "UserPromptSubmit"}))
        self.assertIn("ABNORMAL", note)
        self.assertIn("stopped the command", note)
        self.assertIn("old", note)

    def test_freeze_is_noted_until_reported(self):
        for app in ("claude", "codex", "antigravity", "opencode"):
            self.freeze(app)
        self.age(20)
        self.assertFalse([app for app, text in self.notes().items() if "ABNORMAL" in text])
        self.age(61)
        for _ in range(2):
            for app, text in self.notes().items():
                self.assertEqual(text.count("ABNORMAL"), 1, app)
                self.assertIn("git (has push)", text)
        self.assertIn("no report yet", self.guard("freezes").stdout)
        file = notes_dir() / "cause.md"
        file.write_text("Cause: a loop → fix it\n", encoding="utf-8")
        for number, _, _ in self.rows():
            self.assertEqual(self.guard("report", str(number), str(file)).returncode, 0)
        self.assertFalse([app for app, text in self.notes().items() if "ABNORMAL" in text])
        self.assertIn("a loop → fix it", self.guard("freezes").stdout)

    def test_a_patch_is_logged_once(self):
        with mock.patch.object(db, "run", wraps=db.run) as run:
            guard.decide(*(Event("edit", name="patch", path=f"{n}.py", cwd=str(self.repo)) for n in "abcd"))
        self.assertEqual(run.call_count, 2)

    def test_report_refuses_bad_input(self):
        empty = self.write("empty.md", "\n")
        self.freeze("claude")
        number = str(self.rows()[0][0])
        for args in (("report", "9", str(self.write("a.md", "x"))), ("report", number, str(empty)), ("report", "9", "missing")):
            out = self.guard(*args)
            self.assertEqual(out.returncode, 1, args)
            self.assertNotIn("Traceback", out.stderr)
        self.assertEqual(self.guard("report", "9").returncode, 2)

    def test_broken_database_does_not_block_work(self):
        store_dir().mkdir(parents=True)
        (store_dir() / "agent-guard.db").write_text("not a database " * 100, encoding="utf-8")
        self.assertEqual(guard.decide(Event("bash", command="ls", cwd=str(self.repo))).action, "pass")
        self.assertEqual(db.freeze_note("claude", "s1"), "")
        db.clear_stopped("claude", "s1")
        self.assertIn("agent-guard:", self.guard("freezes").stderr)

    def test_slow_check_blocks_without_saving_a_freeze(self):
        payloads = {
            "claude": {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(self.repo),
                       "tool_name": "Bash", "tool_input": {"command": "ls"}},
            "codex": {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(self.repo),
                      "tool_name": "Bash", "tool_input": {"command": "ls"}},
            "antigravity": {"hookEventName": "PreToolUse", "conversationId": "s1", "cwd": str(self.repo),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}},
            "opencode": {"event": "pre", "session": "s1", "cwd": str(self.repo),
                         "tool": "shell", "args": {"command": "ls"}},
        }
        for app, payload in payloads.items():
            out = subprocess.run([sys.executable, "-B", "-c", SLOW, str(ROOT), app],
                                 input=json.dumps(payload), capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, app)
            body = json.loads(out.stdout)
            if app in ("claude", "codex"):
                decision, reason = body["hookSpecificOutput"]["permissionDecision"], body["hookSpecificOutput"]["permissionDecisionReason"]
            else:
                decision, reason = body["decision"], body["reason"]
            self.assertEqual(decision, "deny", app)
            self.assertEqual(reason, f"{FIX}\n{guard.TIMED_OUT}", app)
        self.assertEqual(self.rows(), [])

    def test_an_old_database_switches_to_wal_while_many_open_it(self):
        store_dir().mkdir(parents=True)
        with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as con, con:
            con.execute(db.TABLES[0])
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from agent_guard.core import db; print(flush=True); sys.stdin.readline()\n"
                "for _ in range(10): db.rows(\"INSERT INTO guard_calls (app, session, action) VALUES ('a', 's', 'x')\")")
        running = [subprocess.Popen([sys.executable, "-B", "-c", code, str(ROOT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True) for _ in range(8)]
        for process in running:
            process.stdout.readline()
        for process in running:
            process.stdin.write("\n")
            process.stdin.flush()
        for process in running:
            self.assertEqual((process.communicate(timeout=30)[1], process.returncode), ("", 0))
        with db.opened() as con:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            self.assertEqual(con.execute("SELECT count(*) FROM guard_calls").fetchone(), (80,))

    def test_setup_runs_only_when_the_schema_version_changes(self):
        with db.opened() as con:
            con.execute("DROP TABLE feedback")
        with db.opened() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM sqlite_master WHERE name = 'feedback'").fetchone(), (0,))
        with mock.patch.object(db, "VERSION", db.VERSION ^ 1), db.opened() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM feedback").fetchone(), (0,))
            self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (db.VERSION,))

    def test_a_failed_wal_switch_is_tried_again(self):
        store_dir().mkdir(parents=True)
        with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as reader:
            for table in db.TABLES:
                reader.execute(table)
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM tasks").fetchall()
            with db.opened(0.1) as con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (0,))
        with db.opened() as con:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (db.VERSION,))

    def test_a_busy_database_counts_toward_the_time_limit(self):
        with db.opened():
            pass
        release = threading.Event()
        self.addCleanup(release.set)
        with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as lock, \
                mock.patch.object(guard, "TIMEOUT", 1.5), mock.patch.object(guard, "judge", side_effect=lambda _: release.wait(9)):
            lock.execute("BEGIN EXCLUSIVE")
            began = time.monotonic()
            self.assertTrue(guard.decide(Event("bash", command="ls", cwd=str(self.repo))).fix)
            self.assertLess(time.monotonic() - began, 3)

    def test_slow_edit_and_read_time_out(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch.object(guard, "TIMEOUT", 0.05), mock.patch.object(guard, "judge", side_effect=lambda _: release.wait(1)):
            for event in (Event("edit", path="a.py", cwd=str(self.repo)), Event("read", path="a.py", cwd=str(self.repo))):
                decision = guard.decide(event)
                self.assertEqual((decision.action, decision.reason, decision.fix), ("deny", guard.TIMED_OUT, True))
        self.assertEqual(self.rows(), [])

    def test_real_guard_limit_is_ten_seconds(self):
        code = "import sys; sys.path.insert(0, sys.argv[1]); from agent_guard.core import guard; print(guard.TIMEOUT)"
        out = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(ROOT)],
                             capture_output=True, text=True, check=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "10")

    def test_an_old_tasks_table_upgrades_safely_and_stays_compatible(self):
        store_dir().mkdir(parents=True)
        old_tasks = db.TABLES[6].replace("  task_repo  TEXT,\n", "")
        with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as con, con:
            con.execute(db.TABLES[5].replace("  handoff   TEXT,\n", "").replace("  needs_review TEXT,\n", ""))
            con.execute(old_tasks)
            con.execute(db.TABLES[4].replace("  idle_since TEXT,\n  caller    TEXT,\n", ""))
            con.execute("INSERT INTO goals (id, title, done_when, repo, head) VALUES (1, 'g', 'd', '/r', 'h')")
            con.execute("INSERT INTO tasks (id, goal_id, title, done_when) VALUES (1, 1, 'old', 'd')")
        code = "import sys; sys.path.insert(0, sys.argv[1]); from agent_guard.core import db; print(flush=True); sys.stdin.readline()\nwith db.opened(): pass"
        running = [subprocess.Popen([sys.executable, "-B", "-c", code, str(ROOT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True) for _ in range(4)]
        for process in running:
            process.stdout.readline()
        for process in running:
            process.stdin.write("\n")
            process.stdin.flush()
        for process in running:
            self.assertEqual((process.communicate(timeout=30)[1], process.returncode), ("", 0))
        with db.opened() as con:
            cols = [row[1] for row in con.execute("PRAGMA table_info(tasks)")]
            self.assertIn("task_repo", cols)
            self.assertEqual(con.execute("SELECT head, handoff, needs_review FROM goals WHERE id = 1").fetchone(), ("h", None, None))
            self.assertLessEqual({"idle_since", "caller"}, {row[1] for row in con.execute("PRAGMA table_info(agents)")})
            round_cols = [(row[1], row[5]) for row in con.execute("PRAGMA table_info(rounds)")]
            self.assertEqual(round_cols, [("review_id", 1), ("number", 2), ("commit_sha", 0), ("findings", 0), ("created_at", 0), ("reviewer", 0)])
            con.execute("INSERT INTO tasks (id, goal_id, title, done_when) VALUES (2, 1, 'legacy', 'd')")
            rows = con.execute("SELECT id, task_repo FROM tasks ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, None), (2, None)])
        found = db.rows("SELECT t.*, g.repo FROM tasks t JOIN goals g ON g.id = t.goal_id")
        self.assertEqual([row["repo"] for row in found], ["/r", "/r"])

    def test_old_messages_gain_a_nullable_integer_reply_reference(self):
        store_dir().mkdir(parents=True)
        schema = next(table for table in db.TABLES if table.startswith("CREATE TABLE IF NOT EXISTS messages"))
        with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as con, con:
            con.execute(schema.replace("  reply_to   INTEGER REFERENCES messages(id),\n", ""))
            con.execute("INSERT INTO messages (author, text) VALUES ('user', 'old message')")
        for _ in range(2):
            with db.opened() as con:
                self.assertEqual(con.execute("SELECT reply_to FROM messages WHERE id = 1").fetchone(), (None,))
                columns = {row[1]: row[2] for row in con.execute("PRAGMA table_info(messages)")}
                self.assertEqual(columns["reply_to"], "INTEGER")
                self.assertTrue(any(row[2:5] == ("messages", "reply_to", "id") for row in con.execute("PRAGMA foreign_key_list(messages)")))
        with db.opened() as con:
            con.execute("INSERT INTO messages (author, text, reply_to) VALUES ('codex-0001', 'reply', 1)")
        self.assertEqual(db.rows("SELECT reply_to FROM messages ORDER BY id"), [{"reply_to": None}, {"reply_to": 1}])

    def test_old_agents_gain_an_integer_message_cursor(self):
        store_dir().mkdir(parents=True)
        schema = next(table for table in db.TABLES if table.startswith("CREATE TABLE IF NOT EXISTS agents"))
        with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as con, con:
            con.execute(schema.replace("  last_msg_id INTEGER NOT NULL DEFAULT 0,\n", ""))
            con.execute("INSERT INTO agents (name, app, repo) VALUES ('codex-0001', 'codex', '/r')")
            con.execute(next(table for table in db.TABLES if table.startswith("CREATE TABLE IF NOT EXISTS messages")))
            con.execute("INSERT INTO messages (author, text) VALUES ('user', 'pause')")
        for _ in range(2):
            with db.opened() as con:
                self.assertEqual(con.execute("SELECT last_msg_id FROM agents").fetchone(), (1,))
                column = next(row for row in con.execute("PRAGMA table_info(agents)") if row[1] == "last_msg_id")
                self.assertEqual(column[2:5], ("INTEGER", 1, "0"))
