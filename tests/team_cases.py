import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agent_guard import team
from agent_guard.adapters import antigravity, claude, codex, opencode
from agent_guard.core import db, prose
from agent_guard.core.allow import guard_command
from agent_guard.core.config import draft, repo_key
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase

ROOT = Path(__file__).resolve().parents[1]
KILLED = """
import sys, time
sys.path.insert(0, sys.argv[1])
from agent_guard import team
team.hand_over = lambda *args: print("claimed", flush=True) or time.sleep(60)
team.main(sys.argv[2:])
"""
RACE = """
import sys
sys.path.insert(0, sys.argv[1])
from agent_guard import team
while task := team.claim(*sys.argv[2:]):
    print(task["id"])
    team.change(task, state="done")
"""


class TeamCase(RepoCase):
    def verdicts(self, command, cwd=""):
        cwd = str(cwd or self.repo)
        shell = {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}}
        found = {app.__name__.rsplit(".", 1)[1]: app.handle(shell).get("hookSpecificOutput", {}).get("permissionDecision", "pass")
                 for app in (claude, codex)}
        out = antigravity.handle({"hookEventName": "PreToolUse", "conversationId": "s1", "cwd": cwd,
                                  "toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
        found["antigravity"] = "pass" if out == antigravity.NEUTRAL else out["decision"].removeprefix("force_")
        out = opencode.handle({"event": "pre", "session": "s1", "cwd": cwd, "tool": "shell", "args": {"command": command}})
        return found | {"opencode": out["decision"].removeprefix("force_")}

    def every(self, action):
        return dict.fromkeys(("claude", "antigravity", "opencode"), action) | {"codex": {"ask": "deny", "allow": "pass"}.get(action, action)}



class CommandCase(TeamCase):
    HEAD, ONE, TWO = "claude-0001", "codex-0001", "opencode-0001"

    def setUp(self):
        super().setUp()
        self.write("a.py", "x = 1\n")
        self.commit()
        self.enterContext(mock.patch.object(team, "POLL", 0.05))
        self.score = self.enterContext(mock.patch.object(prose, "score", return_value={"passed": True}))

    def file(self, text, name="draft-claude-0001.md"):
        draft().parent.mkdir(parents=True, exist_ok=True)
        path = draft().parent / name
        path.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")
        return path

    def call(self, name, *args, repo=None):
        out, err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8"), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = team.main([*map(str, args), *(["--as", name] if name else []), "--repo", str(repo or self.repo)])
        out.seek(0)
        return code, out.read() + err.getvalue()

    def ok(self, name, *args, **more):
        code, out = self.call(name, *args, **more)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, name, *args, **more):
        code, out = self.call(name, *args, **more)
        self.assertEqual(code, 1, out)
        return out

    def start(self, *titles):
        self.ok(self.HEAD, "goal", self.file("Ship it\nAll parts work"))
        goal = db.rows("SELECT max(id) AS id FROM goals")[0]["id"]
        if titles:
            self.ok(self.HEAD, "tasks", goal, self.file([{"title": t, "done_when": f"{t} works"} for t in titles]))
        return goal

    def folder(self, name):
        return self.repo / ".worktrees" / name

    def take_and_prepare(self, name, number):
        self.ok(name, "take")
        return self.ok(name, "folder", number)

    def work(self, name, number, text="y = 1\n"):
        folder = self.folder(f"task-{number}")
        (folder / f"t{number}.py").write_text(text, encoding="utf-8")
        self.git("-C", str(folder), "add", "-A")
        self.git("-C", str(folder), "commit", "-q", "--no-verify", "-m", "work")

    def hand_in(self, name, number):
        self.work(name, number)
        return self.ok(name, "done", number, self.file("Did it → fine"))

    def merge(self, goal, number):
        self.git("-C", str(self.folder(f"goal-{goal}")), "merge", "-q", "--no-edit", f"task-{number}")

    def states(self):
        return {row["id"]: (row["state"], row["worker"]) for row in db.rows("SELECT id, state, worker FROM tasks")}

    def names(self):
        return {row["name"] for row in db.rows("SELECT name FROM agents")}


