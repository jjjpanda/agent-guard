import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

from agent_guard.adapters import antigravity, claude, codex, opencode
from agent_guard.core import db, guard
from agent_guard.core.config import notes_dir, store_dir
from agent_guard.core.event import Decision, Event

from .helpers import RepoCase

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "guard.py"
HANG = """
import sys, time
sys.path.insert(0, sys.argv[1])
from agent_guard.core import guard
from agent_guard.core.event import Decision, Event
guard.judge = lambda event: print("in", flush=True) or time.sleep(60)
guard.decide(Event("bash", command="git push origin x", session_id="s1", app=sys.argv[2]))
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

    def age(self):
        db.run("UPDATE guard_calls SET started_at = datetime('now', '-61 seconds')")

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
                              encoding="utf-8", timeout=30)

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

    def test_freeze_is_noted_until_reported(self):
        for app in ("claude", "codex", "antigravity", "opencode"):
            self.freeze(app)
        self.assertFalse([app for app, text in self.notes().items() if "ABNORMAL" in text])
        self.age()
        for _ in range(2):
            for app, text in self.notes().items():
                self.assertEqual(text.count("ABNORMAL"), 1, app)
                self.assertIn("git (has push)", text)
        self.assertIn("no report yet", self.guard("freezes").stdout)
        file = notes_dir() / "cause.md"
        file.parent.mkdir(parents=True)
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
        self.assertIn("agent-guard:", self.guard("freezes").stderr)
