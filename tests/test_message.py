import contextlib
import io
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from agent_guard import message, team
from agent_guard.adapters import antigravity, claude, codex, opencode
from agent_guard.core import allow, db, prose
from agent_guard.core.config import draft
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase

ME = "claude-0001"
YOU = "codex-0002"


class MessageTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.score = self.enterContext(mock.patch.object(prose, "score", return_value={"passed": True}))
        for name in (ME, YOU):
            team.seen(name, self.repo.as_posix())

    def call(self, *args, code=0, main=message.main):
        out = io.StringIO()
        out.reconfigure = lambda **_: None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(main([*map(str, args), "--repo", str(self.repo)]), code, out.getvalue())
        return out.getvalue()

    def send(self, *args, text="The login file moved.", name=ME, code=0):
        path = draft(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return self.call("send", path, "--as", name, *args, code=code)

    def hook(self, app, command="ls", session="s1", agent_id=""):
        cwd = str(self.repo)
        if app is antigravity:
            app.handle({"hookEventName": "PreToolUse", "conversationId": session, "cwd": cwd,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
            return str(app.handle({"hookEventName": "PreInvocation", "conversationId": session, "cwd": cwd, "invocationNum": 1}))
        if app is opencode:
            app.handle({"event": "pre", "session": session, "agent_id": agent_id, "cwd": cwd, "tool": "shell", "args": {"command": command}})
            return str(app.handle({"event": "context", "session": agent_id or session, "cwd": cwd}))
        return str(app.handle({"hook_event_name": "PreToolUse", "session_id": session, "cwd": cwd, "tool_name": "Bash",
                               "tool_input": {"command": command}} | ({"agent_id": agent_id} if agent_id else {})))

    def join(self, app, name, **who):
        return self.hook(app, allow.guard_command("team", "status", "--as", name), **who)

    def test_every_app_hears_once_and_only_its_own(self):
        for app in (claude, codex, antigravity, opencode):
            name = f"{app.__name__.rsplit('.', 1)[1]}-00aa"
            team.seen(name, self.repo.as_posix())
            self.join(app, name)
            self.send("--to", name)
            self.assertNotIn(f"to {name}", self.hook(app, session="other"))
            self.assertIn(f"from {ME} to {name}", self.hook(app), name)
            self.assertNotIn(f"to {name}", self.hook(app), name)

    def test_a_helper_and_its_main_chat_are_told_apart(self):
        for app, first in ((claude, "claude"), (codex, "codex"), (opencode, "opencode")):
            main, helper = f"{first}-00a1", f"{first}-00a2"
            for name in (main, helper):
                team.seen(name, self.repo.as_posix())
            self.join(app, main)
            self.join(app, helper, agent_id="h1")
            self.join(app, main, agent_id="h1")
            self.send("--to", main)
            self.send("--to", helper)
            heard = self.hook(app)
            self.assertIn(f"to {main}", heard)
            self.assertNotIn(f"to {helper}", heard)
            self.assertIn(f"to {helper}", self.hook(app, agent_id="h1"))

    def test_a_new_chat_can_take_over_a_name(self):
        self.join(claude, ME, session="old")
        self.join(claude, ME, session="new")
        self.send("--to", ME, name=YOU)
        self.assertNotIn(ME, self.hook(claude, session="old"))
        self.assertIn(ME, self.hook(claude, session="new"))

    def test_wider_messages_are_listed_and_never_announced(self):
        self.join(codex, YOU)
        goal = db.rows("INSERT INTO goals (title, done_when, repo, head) VALUES ('g', 'd', ?, ?) RETURNING id", self.repo.as_posix(), ME)[0]["id"]
        task = db.rows("INSERT INTO tasks (goal_id, title, done_when) VALUES (?, 't', 'd') RETURNING id", goal)[0]["id"]
        for args in ((), ("--goal", goal), ("--task", task), ("--everyone",)):
            self.send(*args)
        self.assertNotIn("message", self.hook(codex))
        shown = self.call("list")
        for place in (f"to {self.repo.as_posix()}", f"to goal {goal}", f"to task {task}", "to everyone"):
            self.assertIn(place, shown)

    def test_send_and_read(self):
        out = self.call("send", "--as", "codex", "--to", ME)
        self.assertIn("You are codex-", out)
        self.assertIn(f"--to {ME}", out)
        self.send("--to", YOU, text="Line one\nLine two")
        self.assertFalse(draft(ME).exists())
        self.assertIn("Line one", self.call("list"))
        shown = self.call("read", 1)
        for text in ("Line one\nLine two", "not the user", f"--to {ME}", "reply draft path", "without a file"):
            self.assertIn(text, shown)
        self.assertIn(draft(YOU).as_posix(), self.call("send", "--as", YOU, "--to", ME))
        with contextlib.redirect_stdout(io.StringIO()) as help_text, self.assertRaises(SystemExit):
            message.parse(["send", "--help"])
        self.assertIn("omit to print your draft path", help_text.getvalue())
        for args in (("--to", "codex-ffff"), ("--goal", 99), ("--task", 99)):
            self.send(*args, code=1)
        self.call("read", 9, code=1)

    def test_a_new_sender_signs_in_before_its_message_is_saved(self):
        out = self.call("send", "note.md", "--as", "claude", "--to", YOU)
        self.assertIn('send "note.md" --as claude-', out)
        self.assertEqual(db.rows("SELECT * FROM messages"), [])

    def test_a_reviewer_can_be_answered(self):
        self.hook(codex, allow.guard_command("review", "answer", 1, "--as", "codex-00bb", "pass"))
        self.send("--to", "codex-00bb")
        self.assertIn("to codex-00bb", self.hook(codex))

    def test_a_search_or_another_app_does_not_claim_a_name(self):
        own = allow.guard_command("team", "status", "--as", YOU)
        for app, command in ((codex, f"grep '{own}' README.md"), (codex, f"grep 'guard.py team status --as {YOU}' README.md"), (claude, own),
                             (codex, f"cat > note.md <<'EOF'\n{own}\nEOF")):
            self.hook(app, command)
            self.assertEqual(db.rows("SELECT caller FROM agents WHERE name = ?", YOU), [{"caller": None}], command)
        for command in (own, f"cd x && {own}", f"& {own}", own.replace('"', "'")):
            db.rows("UPDATE agents SET caller = NULL")
            self.hook(codex, command)
            self.assertEqual(db.rows("SELECT caller FROM agents WHERE name = ?", YOU), [{"caller": "s1"}], command)

    def test_a_message_just_before_a_wait_ends_it(self):
        self.join(codex, YOU)
        self.send("--to", YOU)
        self.assertNotIn("message", self.hook(codex, allow.guard_command("team", "take", "--as", YOU, "--wait", 90)))
        self.assertIn(f"to {YOU}", self.call("take", "--as", YOU, "--wait", 30, main=team.main))

    def test_wait_zero_still_delivers_mail(self):
        for verb in ("take", "status"):
            self.send("--to", YOU)
            self.assertIn(f"to {YOU}", self.call(verb, "--as", YOU, "--wait", 0, main=team.main))

    def test_a_search_for_wait_still_brings_the_news(self):
        self.join(codex, YOU)
        self.send("--to", YOU)
        self.assertIn(f"to {YOU}", self.hook(codex, "rg -- --wait"))

    def test_reading_works_outside_a_repo(self):
        self.send("--to", YOU)
        with mock.patch.object(message, "toplevel", return_value=None):
            self.assertIn("The login file moved.", self.call("read", 1))
            self.assertIn("1  ", self.call("list"))
            self.call("send", "--as", ME, code=1)

    def test_hard_text_is_saved_with_a_warning(self):
        self.score.return_value = {"passed": False, "problems": [{"rule": "r", "line": 1, "fix": "Cut it."}]}
        self.assertIn("Cut it.", self.send("--to", YOU))
        self.assertEqual(len(db.rows("SELECT * FROM messages")), 1)

    def test_a_message_ends_a_wait(self):
        db.rows("INSERT INTO goals (title, done_when, repo, head) VALUES ('g', 'd', ?, ?)", self.repo.as_posix(), ME)
        db.rows("INSERT INTO tasks (goal_id, title, done_when, state, worker) VALUES (1, 't', 'd', 'claimed', 'codex-0003')")
        for name, verb in ((YOU, "take"), (ME, "status")):
            with ThreadPoolExecutor(1) as pool:
                pool.submit(lambda name=name: (time.sleep(0.4), db.rows(
                    "INSERT INTO messages (to_agent, author, text) VALUES (?, 'codex-0003', 'x')", name)))
                began = time.monotonic()
                self.assertIn(f"from codex-0003 to {name}", self.call(verb, "--as", name, "--wait", 30, main=team.main))
                self.assertLess(time.monotonic() - began, 10)

    def test_commands_need_no_approval(self):
        for args in (("send", "--as", "codex"), ("list",), ("read", 1)):
            command = allow.guard_command("message", *args)
            self.assertEqual(decide(Event("bash", command=command, cwd=str(self.repo))).action, "allow", command)
