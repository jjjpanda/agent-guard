import subprocess
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from agent_guard.adapters import antigravity, claude, codex, opencode
from agent_guard.core import db, notes
from agent_guard.core.config import state_dir, user
from agent_guard.core.event import Event

from .helpers import RepoCase

APPS = {"claude": claude, "codex": codex, "antigravity": antigravity, "opencode": opencode}


class NotesCase(RepoCase):
    def left(self, app, percent, session="s1"):
        folder = state_dir().parent / f"agent-events-{user()}"
        folder.mkdir(exist_ok=True)
        (folder / f"{app}.{session}.context").write_text(str(percent), encoding="utf-8")

    def began(self, app, session="s1"):
        cwd = str(self.repo)
        return str(APPS[app].handle({
            "antigravity": {"hookEventName": "PreInvocation", "conversationId": session, "cwd": cwd, "invocationNum": 0},
            "opencode": {"event": "context", "session": session, "cwd": cwd, "first": True},
        }.get(app, {"hook_event_name": "SessionStart", "session_id": session, "cwd": cwd})))

    def used_tool(self, app, agent_id=""):
        cwd = str(self.repo)
        if app == "antigravity":
            antigravity.handle({"hookEventName": "PreToolUse", "conversationId": "s1", "cwd": cwd,
                                "toolCall": {"name": "view_file", "args": {"AbsolutePath": "a.py"}}})
            return str(antigravity.handle({"hookEventName": "PreInvocation", "conversationId": "s1", "cwd": cwd, "invocationNum": 1}))
        if app == "opencode":
            opencode.handle({"event": "pre", "session": "s1", "agent_id": agent_id, "cwd": cwd, "tool": "read", "args": {"path": "a.py"}})
            return str(opencode.handle({"event": "context", "session": agent_id or "s1", "agent_id": agent_id, "cwd": cwd}))
        return str(APPS[app].handle({"hook_event_name": "PreToolUse", "session_id": "s1", "agent_id": agent_id, "cwd": cwd,
                                     "tool_name": "Read", "tool_input": {"file_path": "a.py"}}))


class StartTest(NotesCase):
    def test_every_app_starts_with_the_folder(self):
        for app in APPS:
            self.assertIn("where you are", self.began(app), app)

    def test_quiet_lines_are_left_out(self):
        self.git("checkout", "-q", "-b", "topic")
        self.write("a.py", "x = 1\n")
        self.commit()
        clean = f"agent-guard: where you are:\n- Folder: {self.repo}\n- Branch: topic"
        self.assertEqual(notes.start(str(self.repo), "s1"), clean)
        self.write("b.py", "x = 1\n")
        self.assertEqual(notes.start(str(self.repo), "s1"), f"{clean}, with unsaved changes")

    def test_a_worktree_names_its_repo(self):
        self.write("a.py", "x = 1\n")
        self.commit()
        self.git("worktree", "add", "-q", "-b", "side", str(self.repo.parent / "side"))
        note = notes.start(str(self.repo.parent / "side"), "s1")
        self.assertIn(f"- Repo: {self.repo.as_posix()}\n- Branch: side", note)

    def test_team_work_is_listed_and_capped(self):
        repo = self.repo.as_posix()
        for title, state in (("Old goal", "done"), ("Paused goal", "stopped"), ("Login", "active")):
            db.rows("INSERT INTO goals (title, done_when, repo, head, state) VALUES (?, 'd', ?, 'claude-0001', ?)", title, repo, state)
        for number in range(7):
            db.rows("INSERT INTO tasks (goal_id, title, done_when) VALUES (3, ?, 'd')", f"Part {number}")
        db.rows("INSERT INTO tasks (goal_id, title, done_when, state, worker, last_seen) "
                "VALUES (3, 'Busy', 'd', 'claimed', 'codex-0003', CURRENT_TIMESTAMP)")
        for name, caller, age in (("claude-0001", "s1", 0), ("codex-0002", None, 0), ("codex-0003", "s3", 5), ("codex-0004", "s4", 5)):
            db.rows("INSERT INTO agents (name, app, repo, caller, last_seen) VALUES (?, 'x', ?, ?, datetime('now', ?))",
                    name, repo, caller, f"-{age} hours")
        note = notes.start(str(self.repo), "s1")
        self.assertIn("- Active goals: 3 Login\n- Open tasks: 1 Part 0; 2 Part 1; 3 Part 2; 4 Part 3; 5 Part 4; 2 more\n"
                      "- Other agents in the last hour: codex-0002; codex-0003 on task 8", note)

    def test_it_works_without_a_repo_git_or_database(self):
        outside = str(self.repo.parent)
        self.assertEqual(notes.start(outside, "s1"), f"agent-guard: where you are:\n- Folder: {outside}")
        self.assertEqual(notes.start("", "s1"), "")
        only = f"agent-guard: where you are:\n- Folder: {self.repo}"
        with mock.patch.object(db, "opened", side_effect=OSError):
            for error in (OSError, subprocess.TimeoutExpired("git", 2)):
                with mock.patch("agent_guard.gate.files.subprocess.run", side_effect=error):
                    self.assertEqual(notes.start(str(self.repo), "s1"), only)


class ContextTest(NotesCase):
    def told(self, percent):
        self.left("claude", percent)
        found = notes.context(Event("read", session_id="s1", app="claude"))
        self.assertIn(found, ([], [notes.LEFT.format(left=percent)]))
        return bool(found)

    def test_every_app_hears_once_and_helpers_never(self):
        for app in APPS:
            self.assertNotIn("of your context", self.used_tool(app), app)
            self.left(app, 48)
            self.left(app, 48, "h1")
            if app != "antigravity":
                self.assertNotIn("of your context", self.used_tool(app, "h1"), app)
            self.assertIn("48% of your context", self.used_tool(app), app)
            self.assertNotIn("of your context", self.used_tool(app), app)
            (state_dir() / "context" / "s1.json").unlink()

    def test_each_level_once_and_again_after_a_compact(self):
        steps = ((51, False), (50, True), (30, False), (25, True), (27, False), (24, False), (9, True), (3, False),
                 (80, False), (49, True), (8, True), (40, True), (39, False))
        self.assertEqual([(left, self.told(left)) for left, _ in steps], list(steps))

    def test_a_bad_file_or_busy_state_is_silent(self):
        for text in ("", "half"):
            self.left("claude", text)
            self.assertEqual(notes.context(Event("read", session_id="s1", app="claude")), [])
        self.left("claude", 5)
        with mock.patch.object(notes, "update", side_effect=TimeoutError):
            self.assertEqual(notes.context(Event("read", session_id="s1", app="claude")), [])

    def test_calls_at_the_same_time_give_one_note(self):
        self.left("claude", 20)
        with ThreadPoolExecutor(8) as pool:
            found = list(pool.map(lambda _: notes.context(Event("read", session_id="s1", app="claude")), range(16)))
        self.assertEqual(sum(map(len, found)), 1)

    def test_note_tells_workers_to_stop_taking_tasks(self):
        self.assertIn("stop taking new team tasks", notes.LEFT)
        self.left("claude", 49)
        self.assertEqual(notes.left("claude", "s1"), 49)
        self.assertIsNone(notes.left("claude", "missing"))
