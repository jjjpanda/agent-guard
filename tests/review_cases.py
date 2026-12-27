import contextlib
import io
import json
from unittest import mock

from agent_guard import review
from agent_guard.core import db, prose
from agent_guard.core.config import draft, repo_key
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .push_cases import PushCase

FOUND = [{"path": "a.py", "line": 1, "kind": "bug", "summary": "x is wrong", "evidence": "b.py expects 2"}]


class ReviewCase(PushCase):
    def push(self, command, cwd=None, app="claude"):
        return decide(Event("bash", command=command, cwd=str(cwd or self.repo), app=app))

    def kind(self, command, cwd=None):
        found = self.push(command, cwd)
        return "fix" if found.action == "deny" and found.fix else found.action

    def setUp(self):
        super().setUp()
        self.score = self.enterContext(mock.patch.object(prose, "score", return_value={"passed": True}))
        self.trust('disable = ["comments", "ratchet"]\n')
        self.change(1)

    def change(self, value):
        self.save("a.py", f"x = {value}\n")
        self.assertEqual(self.gate("--push", "origin")[0], 0)

    def note(self, text, name="draft-claude-0001.md"):
        draft().parent.mkdir(parents=True, exist_ok=True)
        path = draft().parent / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def run_review(self, *args, repo=None):
        out, err = io.TextIOWrapper(io.BytesIO()), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = review.main([*map(str, args), "--repo", str(repo or self.repo)])
        out.seek(0)
        return code, out.read() + err.getvalue()

    def ok(self, *args, **more):
        code, out = self.run_review(*args, **more)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, *args, **more):
        code, out = self.run_review(*args, **more)
        self.assertEqual(code, 1, out)
        return out

    def ask(self, brief="Make x right → done"):
        last = db.last_branch_review(repo_key(self.repo), "origin", self.git("branch", "--show-current").strip())
        approved = ["--approved"] if last and last["result"] == "findings" else []
        self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note(brief), *approved)
        return db.newest_review(repo_key(self.repo), "origin", self.head())["id"]

    def reviewed(self, result, name="codex-7f3a", found=FOUND):
        number = self.ask()
        self.ok("take", number, "--as", name)
        if result == "pass":
            self.ok("round", number, "--as", name)
        extra = ["--findings", self.note(json.dumps(found), "draft-codex-7f3a.json")] if result == "findings" else []
        self.ok("answer", number, "--as", name, result, *extra)
        return number

