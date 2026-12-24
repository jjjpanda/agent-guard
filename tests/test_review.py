import contextlib
import io
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from agent_guard import review
from agent_guard.core import allow, db, prose
from agent_guard.core.config import draft, repo_key
from agent_guard.gate import files

from . import test_push
from .test_push import PASSING

FOUND = [{"path": "a.py", "line": 1, "kind": "bug", "summary": "x is wrong", "evidence": "b.py expects 2"}]


class ReviewTest(test_push.PushCase):
    push, kind = test_push.PushCheckTest.push, test_push.PushCheckTest.kind

    def setUp(self):
        super().setUp()
        self.score = self.enterContext(mock.patch.object(prose, "score", return_value={"passed": True}))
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
        self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note(brief))
        return db.newest_review(repo_key(self.repo), "origin", self.head())["id"]

    def reviewed(self, result, name="codex-7f3a", found=FOUND):
        number = self.ask()
        self.ok("take", number, "--as", name)
        extra = ["--findings", self.note(json.dumps(found), "draft-codex-7f3a.json")] if result == "findings" else []
        self.ok("answer", number, "--as", name, result, *extra)
        return number

    def test_push_follows_the_newest_review(self):
        self.assertIn("review ask origin --as claude --brief", self.push("git push").reason)
        number = self.ask()
        self.assertIn(f"review take {number} --as claude", self.push("git push").reason)
        self.assertIn("goal", self.ok("take", number, "--as", "codex-7f3a").lower())
        self.assertIn("codex-7f3a has not answered", self.push("git push").reason)
        self.assertEqual(self.kind("git push"), "fix")
        self.ok("answer", number, "--as", "codex-7f3a", "pass")
        found = self.push("git push")
        self.assertEqual(found.action, "ask")
        self.assertIn("Tests: none in this project. Review 1 by codex-7f3a: pass, round 1. Force: no.", found.reason)
        self.ask()
        self.assertEqual(self.kind("git push"), "fix")
        self.reviewed("skip", "codex-0002")
        self.assertIn("skip", self.push("git push").reason)
        self.assertEqual(self.kind("git push"), "ask")

    def test_findings_block_until_the_third_round(self):
        for value in (1, 2):
            self.change(value + 1)
            self.reviewed("findings")
            found = self.push("git push")
            self.assertEqual((found.action, found.fix), ("deny", True))
            self.assertIn(f"findings, round {value}.\n- a.py:1 [bug] x is wrong", found.reason)
        self.change(9)
        self.reviewed("findings")
        found = self.push("git push")
        self.assertEqual(found.action, "ask")
        self.assertIn("findings, round 3.\n- a.py:1 [bug] x is wrong", found.reason)
        self.send()
        self.change(10)
        self.reviewed("pass")
        self.assertIn("pass, round 1.", self.push("git push").reason)

    def test_disputed_finding_goes_to_a_new_reviewer(self):
        self.reviewed("findings")
        self.assertRegex(self.push("git push").reason, r"review ask origin --as claude --brief .*draft-claude-\w+\.md")
        number = self.ask("x is right, because y")
        self.refused("take", number, "--as", "codex-7f3a")
        out = self.ok("take", number, "--as", "codex-0002")
        self.assertIn("An earlier reviewer of these commits found:\n- a.py:1 [bug] x is wrong", out)
        self.ok("answer", number, "--as", "codex-0002", "pass")
        self.assertIn("pass, round 2.", self.push("git push").reason)

    def test_ask_names_agents_waiting_in_other_apps(self):
        repo = repo_key(self.repo)
        for name, app, place in (("codex-0005", "codex", repo), ("claude-0005", "claude", repo), ("codex-0006", "codex", "other"),
                                 ("codex-0007", "codex", repo)):
            db.rows("INSERT INTO agents (name, app, repo) VALUES (?, ?, ?)", name, app, place)
        db.rows("UPDATE agents SET last_seen = datetime('now', '-5 minutes') WHERE name = 'codex-0007'")
        out = self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("goal"))
        self.assertIn("in another app: codex-0005. One", out)
        db.rows("DELETE FROM agents WHERE name = 'codex-0005'")
        self.assertNotIn("in another app", self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("goal")))

    def test_second_opens_one_more_review(self):
        number = self.ask()
        self.assertIn("answer `second`", self.ok("take", number, "--as", "codex-7f3a"))
        self.assertIn(f"take {number + 1} --as claude", self.ok("answer", number, "--as", "codex-7f3a", "second"))
        self.assertIn(f"review take {number + 1}", self.push("git push").reason)
        self.assertNotIn("answer `second`", self.ok("take", number + 1, "--as", "codex-0002"))
        self.assertIn("already had a second", self.refused("answer", number + 1, "--as", "codex-0002", "second"))
        self.assertEqual(self.kind("git push"), "fix")
        self.ok("answer", number + 1, "--as", "codex-0002", "pass")
        self.assertEqual(self.kind("git push"), "ask")

    def test_only_a_fresh_reviewer_in_this_repo_can_take_it(self):
        number = self.ask()
        self.refused("take", number, "--as", "claude-0001")
        other = self.repo.parent / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.assertIn("name that folder with --repo", self.refused("take", number, "--as", "codex", repo=other))
        self.assertIn("You are codex-", self.ok("take", number, "--as", "codex"))
        self.refused("take", number, "--as", "codex-0002")
        self.refused("take", 99, "--as", "codex")

    def test_one_of_many_gets_it(self):
        number = self.ask()
        with ThreadPoolExecutor(8) as pool:
            took = list(pool.map(lambda i: db.take_review(number, f"codex-000{i}"), range(8)))
        self.assertEqual(took.count(True), 1)

    def test_only_the_reviewer_answers_and_only_once(self):
        number = self.ask()
        self.refused("answer", number, "--as", "codex-7f3a", "pass")
        self.ok("take", number, "--as", "codex-7f3a")
        self.refused("answer", number, "--as", "codex-0002", "pass")
        for text in ("not json", "[]", "{}", '["x"]', ""):
            self.refused("answer", number, "--as", "codex-7f3a", "findings", "--findings", self.note(text, "bad.json"))
        self.refused("answer", number, "--as", "codex-7f3a", "findings")
        self.ok("answer", number, "--as", "codex-7f3a", "pass")
        self.refused("answer", number, "--as", "codex-7f3a", "skip")

    def test_a_replaced_review_no_longer_counts(self):
        old = self.ask()
        self.ok("take", old, "--as", "codex-7f3a")
        self.ask()
        self.refused("answer", old, "--as", "codex-7f3a", "pass")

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
        self.assertIn(f"`{files.EMPTY}..{self.head()}`", out)

    def test_a_finding_may_have_no_line(self):
        self.reviewed("findings", found=[FOUND[0] | {"line": None}])
        self.assertIn("- a.py [bug] x is wrong", self.push("git push").reason)

    def test_reviewer_gets_only_new_work_after_a_merge(self):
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
                scope = re.search(r"scope `(\w+)\.\.(\w+)`", self.ok("take", self.ask(), "--as", "codex-7f3a"))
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

    def test_text_that_misses_strata_is_not_saved(self):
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
        self.assertIn("Finding 1:\n- All of it: Cut it.", self.refused("answer", 1, "--as", "codex-7f3a", "findings", "--findings", found))
        self.assertIsNone(db.review(1)["result"])
        self.assertTrue(draft("codex-7f3a", "json").exists())

    def test_each_ask_names_its_own_draft(self):
        drafts = [re.search(r"--brief \"(\S+)\"", self.push("git push").reason)[1] for _ in range(2)]
        self.assertEqual(len(set(drafts)), 2)
        self.assertRegex(drafts[0], r"/draft-claude-[0-9a-f]{8}\.md$")

    def test_commands_run_without_a_prompt(self):
        for command in (("ask", "origin", "--as", "claude", "--brief", f'"{draft("claude-0001").as_posix()}"', "--repo", f'"{self.repo.as_posix()}"'),
                        ("take", 1, "--as", "codex"), ("answer", 1, "--as", "codex-7f3a", "pass"), ("show", 1)):
            self.assertEqual(self.kind(allow.guard_command("review", *command)), "allow", command)
        self.assertEqual(self.kind(allow.guard_command("review", "ask", "origin", "--brief", "~/.ssh/id")), "ask")
