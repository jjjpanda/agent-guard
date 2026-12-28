import json
import re
import subprocess

from agent_guard.core import allow, db
from agent_guard.core.config import draft, repo_key
from agent_guard.gate import files

from .helpers import require_git_sh
from .push_cases import PASSING
from .review_cases import FOUND, ReviewCase


class ReviewMoreTest(ReviewCase):
    def test_ask_needs_passing_checks_and_a_goal(self):
        self.refused("ask", "origin", "--as", "claude", "--brief", self.note(""))
        self.save("b.py", "y = 1\n")
        self.assertIn("no passing checks", self.refused("ask", "origin", "--as", "claude", "--brief", self.note("goal")))
        self.assertIn("no passing checks", self.refused("ask", "nowhere", "--as", "claude", "--brief", self.note("goal")))

    def test_base_off_the_remote_needs_a_new_review(self):
        db.add_review(repo_key(self.repo), "origin", "main", self.head(), self.head(), "goal", "claude-0001")
        self.assertIn("needs a review", self.push("git push").reason)

    def test_reviewer_hears_about_missing_tests_only_when_there_are_none(self):
        self.assertIn("This project has no tests.", self.ok("take", self.ask(), "--as", "codex"))
        self.save(".agents/guard.toml", PASSING)
        self.assertEqual(self.gate("--push", "origin")[0], 0)
        out = self.ok("take", self.ask(), "--as", "codex")
        self.assertNotIn("no tests", out)
        self.assertIn(f"`{files.EMPTY}..HEAD`", out)

    def test_a_finding_may_have_no_line(self):
        self.reviewed("findings", found=[FOUND[0] | {"line": None}])
        self.assertIn("- a.py [bug] x is wrong", self.push("git push").reason)

    def test_reviewer_gets_only_new_work_after_a_merge(self):
        require_git_sh()
        for theirs in ("other.py", "a.py"):
            with self.subTest(theirs):
                self.git("checkout", "-q", "main")
                self.save("a.py", f"x = '{theirs}'\n")
                self.send()
                self.git("checkout", "-q", "-B", "topic")
                self.save("old.py", f"old = '{theirs}'\n")
                self.save("a.py", "x = 4\n")
                self.git("push", "-q", "-f", "--no-verify", "origin", "topic")
                self.git("checkout", "-q", "main")
                self.save(theirs, "x = 5\n")
                self.send()
                self.git("checkout", "-q", "topic")
                subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "main"], capture_output=True)
                self.save("a.py", "x = 6\n")
                self.save("new.py", "new = 1\n")
                self.assertEqual(self.gate("--push", "origin")[0], 0)
                scope = re.search(r"(?:scope|on) `(\w+)\.\.(\w+)`", self.ok("take", self.ask(), "--as", "codex-7f3a"))
                self.assertEqual(self.git("diff", "--name-only", *scope.groups()).split(), ["a.py", "new.py"])
                self.assertEqual(self.git("rev-list", "..".join(scope.groups())), self.git("rev-list", "HEAD", "--not", "--remotes=origin"))

    def test_show_prints_the_goal_and_findings(self):
        out = self.ok("show", self.reviewed("findings"))
        for text in ("findings, round 1", "Make x right → done", "codex-7f3a", "- a.py:1 [bug] x is wrong\n  b.py expects 2"):
            self.assertIn(text, out)

    def test_saved_text_leaves_no_draft(self):
        number = self.reviewed("findings")
        self.assertEqual(list(draft().parent.glob("draft*")), [])
        self.assertEqual(json.loads(db.review(number)["findings"]), FOUND)
        self.assertEqual([call.args[0] for call in self.score.call_args_list], ["Make x right → done", "x is wrong\n\nb.py expects 2"])

    def test_a_miss_refuses_the_brief_and_only_warns_on_findings(self):
        miss = {"passed": False, "problems": [{"rule": "r", "line": None, "fix": "Cut it."}]}
        self.score.return_value = miss
        brief = self.note("goal")
        out = self.refused("ask", "origin", "--as", "claude", "--brief", brief)
        name = re.search(r"--as (claude-[0-9a-f]{4}) --brief", out)[1]
        self.assertIn("From line 1:\n- All of it: Cut it.", out)
        self.assertIsNone(db.newest_review(repo_key(self.repo), "origin", self.head()))
        self.score.return_value = {"passed": True}
        self.ok("ask", "origin", "--as", name, "--brief", brief)
        self.ok("take", 1, "--as", "codex-7f3a")
        self.score.return_value = miss
        found = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        self.assertIn("Finding 1:\n- All of it: Cut it.", self.ok("round", 1, "--as", "codex-7f3a", "--findings", found))
        self.assertIn("Finding 1:\n- All of it: Cut it.", self.ok("answer", 1, "--as", "codex-7f3a", "findings", "--findings", found))
        self.assertEqual(db.review(1)["result"], "findings")
        self.assertFalse(draft("codex-7f3a", "json").exists())

    def test_each_ask_names_its_own_draft(self):
        drafts = [re.search(r"--brief \"(\S+)\"", self.push("git push").reason)[1] for _ in range(2)]
        self.assertEqual(len(set(drafts)), 2)
        self.assertRegex(drafts[0], r"/draft-claude-[0-9a-f]{8}\.md$")

    def test_commands_run_without_a_prompt(self):
        for command in (("ask", "origin", "--as", "claude", "--brief", f'"{draft("claude-0001").as_posix()}"', "--repo", f'"{self.repo.as_posix()}"'),
                        ("take", 1, "--as", "codex"), ("answer", 1, "--as", "codex-7f3a", "pass"), ("show", 1)):
            self.assertEqual(self.kind(allow.guard_command("review", *command)), "allow", command)
        self.assertEqual(self.kind(allow.guard_command("review", "ask", "origin", "--brief", "~/.ssh/id")), "ask")
