import json
from pathlib import Path
from unittest import mock

from agent_guard import squash
from agent_guard.core import config, db
from agent_guard.core.config import repo_key

from .review_cases import FOUND, ReviewCase


class ReviewLoopTest(ReviewCase):
    def test_review_loop_defaults_on_and_sample_matches(self):
        self.assertTrue(config.DEFAULTS["review_loop"])
        sample = (Path(__file__).resolve().parents[1] / "guard.sample.toml").read_text(encoding="utf-8")
        self.assertIn("review_loop = true", sample)

    def test_ask_prefers_different_app_both_cases(self):
        out = self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("goal"))
        self.assertIn("prefer a reviewer from a different app", out)
        self.assertIn("Suggest that the user opens one", out)
        self.assertIn("still use the same app", out)
        number = db.newest_review(repo_key(self.repo), "origin", self.head())["id"]
        self.assertIn("You are claude-", self.ok("take", number, "--as", "claude-0002"))

        db.rows("INSERT INTO agents (name, app, repo) VALUES ('codex-0005', 'codex', ?)", repo_key(self.repo))
        out = self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("goal"))
        self.assertIn("prefer a reviewer from a different app", out)
        self.assertIn("in another app: codex-0005", out)
        self.assertNotIn("Suggest that the user opens one", out)

    def test_loop_off_works_as_before(self):
        self.save(".agents/guard.toml", "review_loop = false\n")
        self.assertEqual(self.gate("--push", "origin")[0], 0)
        number = self.ask()
        out = self.ok("take", number, "--as", "codex-7f3a")
        self.assertNotIn("standing yes", out)
        self.assertIn("every problem at once", out)
        self.ok("answer", number, "--as", "codex-7f3a", "pass")
        self.assertEqual(db.rounds(number), [])

    def test_loop_on_prints_steps_and_standing_yes(self):
        number = self.ask()
        out = self.ok("take", number, "--as", "codex-7f3a")
        for text in ("standing yes", "every problem at once", "up to 3 rounds", "local commits on `main`",
                     "Nobody checks their own fix", "review round", "pass` needs passing checks"):
            self.assertIn(text, out)

    def test_round_permissions_and_fourth_round_refused(self):
        number = self.ask()
        self.refused("round", number, "--as", "codex-7f3a")
        self.ok("take", number, "--as", "codex-7f3a")
        self.refused("round", number, "--as", "codex-0002")

        for i in range(1, 4):
            f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
            out = self.ok("round", number, "--as", "codex-7f3a", "--findings", f)
            self.assertIn(f"round {i}", out)
        self.assertIn("already has 3 rounds", self.refused("round", number, "--as", "codex-7f3a"))

        saved = db.rounds(number)
        self.assertEqual([r["number"] for r in saved], [1, 2, 3])
        shown = self.ok("show", number)
        self.assertIn("Round 1", shown)
        self.assertIn("Round 3", shown)

        f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        self.ok("answer", number, "--as", "codex-7f3a", "findings", "--findings", f)
        self.refused("round", number, "--as", "codex-7f3a")

    def test_pass_needs_clean_last_round_and_passing_checks_and_moves_commit(self):
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.assertIn("save at least one round", self.refused("answer", number, "--as", "codex-7f3a", "pass"))

        f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        self.ok("round", number, "--as", "codex-7f3a", "--findings", f)
        self.assertIn("clean last round", self.refused("answer", number, "--as", "codex-7f3a", "pass"))

        self.save("a.py", "x = 2\n")
        fix_sha = self.head()
        self.ok("round", number, "--as", "codex-7f3a")
        self.assertIsNone(db.rounds(number)[-1]["findings"])
        self.assertIn("no passing checks", self.refused("answer", number, "--as", "codex-7f3a", "pass"))

        self.assertEqual(self.gate("--push", "origin")[0], 0)
        self.ok("answer", number, "--as", "codex-7f3a", "pass")
        self.assertEqual(db.review(number)["commit_sha"], fix_sha)
        self.assertEqual(self.kind("git push"), "ask")

    def test_pass_refuses_round_on_older_commit(self):
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.ok("round", number, "--as", "codex-7f3a")
        self.change(2)
        self.assertIn("not", self.refused("answer", number, "--as", "codex-7f3a", "pass"))

    def test_findings_moves_commit_to_last_round(self):
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.save("a.py", "x = 2\n")
        round_sha = self.head()
        f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        self.ok("round", number, "--as", "codex-7f3a", "--findings", f)
        self.save("a.py", "x = 3\n")
        f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        self.ok("answer", number, "--as", "codex-7f3a", "findings", "--findings", f)
        row = db.review(number)
        self.assertEqual(row["commit_sha"], round_sha)
        self.assertEqual(json.loads(row["findings"]), FOUND)

    def test_findings_without_rounds_keeps_own_commit(self):
        number = self.ask()
        own_sha = db.review(number)["commit_sha"]
        self.ok("take", number, "--as", "codex-7f3a")
        self.save("a.py", "x = 2\n")
        f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        self.ok("answer", number, "--as", "codex-7f3a", "findings", "--findings", f)
        row = db.review(number)
        self.assertEqual(row["commit_sha"], own_sha)
        self.assertEqual(json.loads(row["findings"]), FOUND)

    def test_skip_and_second_keep_own_commit(self):
        for answer_kind in ("skip", "second"):
            with self.subTest(answer_kind):
                number = self.ask()
                own_sha = db.review(number)["commit_sha"]
                self.ok("take", number, "--as", "codex-7f3a")
                self.save("a.py", f"x = '{answer_kind}'\n")
                self.ok("answer", number, "--as", "codex-7f3a", answer_kind)
                self.assertEqual(db.review(number)["commit_sha"], own_sha)
                self.assertEqual(self.gate("--push", "origin")[0], 0)

    def _add_goal(self, needs_review=None):
        with db.opened() as con:
            return con.execute("INSERT INTO goals (title, done_when, repo, head, needs_review) VALUES ('g', 'd', ?, 'claude-0001', ?)",
                               (repo_key(self.repo), needs_review)).lastrowid

    def _loop_findings(self, rounds=1):
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        for _ in range(rounds):
            f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
            self.ok("round", number, "--as", "codex-7f3a", "--findings", f)
        f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        out = self.ok("answer", number, "--as", "codex-7f3a", "findings", "--findings", f)
        return number, out

    def test_ask_after_loop_findings_requires_approval_or_needs_review(self):
        goal_id = self._add_goal()
        self.git("checkout", "-q", "-b", f"goal-{goal_id}")
        self.change(2)
        self._loop_findings(rounds=1)

        out = self.refused("ask", "origin", "--as", "claude-0001", "--brief", self.note("again"))
        self.assertIn("Ask the user", out)
        self.assertIn("--approved", out)

        out = self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("again"), "--approved")
        self.assertIn("is saved", out)

        # With needs_review set, --approved is not needed and needs_review is cleared.
        number = db.newest_review(repo_key(self.repo), "origin", self.head())["id"]
        self.ok("take", number, "--as", "codex-0002")
        f = self.note(json.dumps(FOUND), "draft-codex-0002.json")
        self.ok("round", number, "--as", "codex-0002", "--findings", f)
        f = self.note(json.dumps(FOUND), "draft-codex-0002.json")
        self.ok("answer", number, "--as", "codex-0002", "findings", "--findings", f)

        with db.opened() as con:
            con.execute("UPDATE goals SET needs_review = '2026-01-01T00:00:00Z' WHERE id = ?", (goal_id,))
        out = self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("user asked"))
        self.assertIn("is saved", out)
        self.assertIsNone(db.goal_state(goal_id, repo_key(self.repo))["needs_review"])

    def test_ask_clears_needs_review_on_goal_branch_without_findings(self):
        goal_id = self._add_goal(needs_review="pr comment")
        self.git("checkout", "-q", "-b", f"goal-{goal_id}")
        self.change(2)
        self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("pr fix"))
        self.assertIsNone(db.goal_state(goal_id, repo_key(self.repo))["needs_review"])

    def test_goal_branch_end_messages_pass_before_and_after_push_and_findings(self):
        goal_id = self._add_goal()
        self.git("checkout", "-q", "-b", f"goal-{goal_id}")
        self.change(2)

        # Pass before first push: squash, run checks again, then ask the user.
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.ok("round", number, "--as", "codex-7f3a")
        with mock.patch.object(squash, "remote_branch", return_value=False):
            ans = self.ok("answer", number, "--as", "codex-7f3a", "pass")
            shown = self.ok("show", number)
        for text in (ans, shown):
            self.assertIn("squash", text)
            self.assertIn("gate --push origin", text)
            self.assertIn("ask the user", text)

        # If the remote already has the branch, a pass must say no squash.
        self.change(3)
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.ok("round", number, "--as", "codex-7f3a")
        with mock.patch.object(squash, "remote_branch", return_value=True):
            ans = self.ok("answer", number, "--as", "codex-7f3a", "pass")
            shown = self.ok("show", number)
        for text in (ans, shown):
            self.assertIn("no squash", text)
            self.assertIn("already on the remote", text)

        # Findings left on a goal branch: tell the user what they are.
        self.change(4)
        number, ans = self._loop_findings(rounds=1)
        shown = self.ok("show", number)
        for text in (ans, shown):
            self.assertIn("Problems are left", text)
            self.assertIn("x is wrong", text)

    def test_push_loop_rounds_used_up_at_three_and_blocks_under_three(self):
        goal_id = self._add_goal()
        self.git("checkout", "-q", "-b", f"goal-{goal_id}")
        self.change(2)

        with mock.patch.object(squash, "remote_branch", return_value=True):
            self._loop_findings(rounds=2)
            found = self.push("git push origin " + f"goal-{goal_id}")
            self.assertEqual((found.action, found.fix), ("deny", True))
            self.assertIn("2 of 3 rounds", found.reason)
            self.assertIn("Ask the user before starting another reviewer", found.reason)
            self.assertIn("--approved", found.reason)

            self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("approved"), "--approved")
            number = db.newest_review(repo_key(self.repo), "origin", self.head())["id"]
            self.ok("take", number, "--as", "codex-0002")
            for _ in range(3):
                f = self.note(json.dumps(FOUND), "draft-codex-0002.json")
                self.ok("round", number, "--as", "codex-0002", "--findings", f)
            f = self.note(json.dumps(FOUND), "draft-codex-0002.json")
            self.ok("answer", number, "--as", "codex-0002", "findings", "--findings", f)

            found = self.push("git push origin " + f"goal-{goal_id}")
            self.assertEqual(found.action, "ask")
            self.assertIn("x is wrong", found.reason)

    def test_loop_off_keeps_old_ask_and_end_messages(self):
        goal_id = self._add_goal(needs_review="pr comment")
        self.git("checkout", "-q", "-b", f"goal-{goal_id}")
        self.save(".agents/guard.toml", "review_loop = false\n")
        self.assertEqual(self.gate("--push", "origin")[0], 0)

        number, ans = self._loop_findings(rounds=1)
        shown = self.ok("show", number)
        self.assertNotIn("Problems are left", ans)
        self.assertNotIn("Problems are left", shown)

        # No --approved needed, and needs_review is untouched.
        self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("again"))
        self.assertEqual(db.goal_state(goal_id, repo_key(self.repo))["needs_review"], "pr comment")

        # Pass on goal branch prints no squash advice.
        number = db.newest_review(repo_key(self.repo), "origin", self.head())["id"]
        self.ok("take", number, "--as", "codex-0002")
        ans = self.ok("answer", number, "--as", "codex-0002", "pass")
        self.assertNotIn("squash", ans)
        self.assertNotIn("squash", self.ok("show", number))

        # Push with fewer than 3 saved rounds uses old message.
        self.change(3)
        self._loop_findings(rounds=1)
        with mock.patch.object(squash, "remote_branch", return_value=True):
            found = self.push("git push origin " + f"goal-{goal_id}")
        self.assertEqual((found.action, found.fix), ("deny", True))
        self.assertNotIn("rounds with findings open", found.reason)
        self.assertIn("Fix them in a new commit", found.reason)
