import contextlib
import io
import json

from unittest import mock

from agent_guard import feedback
from agent_guard.core import allow, brevity, db, prose
from agent_guard.core.config import draft
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase

GOOD = {"title": "test_push is flaky", "reproduce": "Run it 20 times. It fails twice.", "impact": "Each failure costs a new run."}


class FeedbackTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.score = self.enterContext(mock.patch.object(prose, "score", return_value={"passed": True}))

    def call(self, *args, code=0):
        out = io.StringIO()
        out.reconfigure = lambda **_: None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(feedback.main([*map(str, args), "--repo", str(self.repo)]), code, out.getvalue())
        return out.getvalue()

    def file(self, data):
        path = draft("codex-0001", "json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_add_list_show_close(self):
        self.assertIn("draft-codex-0001.json", self.call("add", "--as", "codex-0001"))
        path = self.file(GOOD)
        self.call("add", path, "--as", "codex-0001")
        self.assertFalse(path.exists())
        self.assertIn("1  test_push is flaky", self.call("list"))
        shown = self.call("show", 1)
        for text in (*GOOD.values(), "codex-0001"):
            self.assertIn(text, shown)
        self.call("close", 1)
        self.assertIn("no open feedback", self.call("list"))
        self.assertIn("closed", self.call("show", 1))
        self.call("show", 2, code=1)

    def test_the_messages_name_the_repo_flag(self):
        self.assertIn("--repo <the repo it is about>", brevity.session_prompt(str(self.repo)))
        out = io.StringIO()
        out.reconfigure = lambda **_: None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(feedback.main(["add", "--as", "codex-0001", "--repo", str(self.repo.parent)]), 1)
        self.assertIn("with --repo <the repo it is about>", out.getvalue())

    def test_every_part_is_needed(self):
        for part in GOOD:
            for bad in (GOOD | {part: " "}, {k: v for k, v in GOOD.items() if k != part}):
                path = self.file(bad)
                self.assertIn(part, self.call("add", path, "--as", "codex-0001", code=1))
                self.assertTrue(path.exists())
        self.assertEqual(db.rows("SELECT * FROM feedback"), [])

    def test_hard_text_is_not_saved(self):
        self.score.return_value = {"passed": False, "problems": [{"rule": "r", "line": 1, "fix": "Cut it."}]}
        path = self.file(GOOD)
        self.assertIn("In impact:\n- Line 1: Cut it.", self.call("add", path, "--as", "codex-0001", code=1))
        self.assertEqual(db.rows("SELECT * FROM feedback"), [])

    def test_agents_are_told_and_need_no_approval(self):
        self.write(".agents/guard.toml", 'disable = ["self"]\n')
        self.assertIn("feedback add", brevity.session_prompt(str(self.repo)))
        for args in (("add", "--as", "codex"), ("list",), ("show", 1), ("close", 1)):
            command = allow.guard_command("feedback", *args)
            self.assertEqual(decide(Event("bash", command=command, cwd=str(self.repo))).action, "allow", command)
