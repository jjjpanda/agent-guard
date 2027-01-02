import contextlib
import io
import json
from pathlib import Path
from unittest import mock

from agent_guard import cli, squash, team
from agent_guard.core import config, db
from agent_guard.core.config import repo_key

from .helpers import require_git_sh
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
        for text in ("standing yes", "every problem at once", "round cap 3", "local branch `main`",
                     "review round", "pass` needs passing checks"):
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

    def test_pass_over_rejected_findings(self):
        number = self.ask()
        self.assertIn("took no part", self.ok("take", number, "--as", "codex-7f3a"))

        def answer(run, result, entries):
            f = self.note(json.dumps(entries), "draft-codex-7f3a.json")
            return run("answer", number, "--as", "codex-7f3a", result, "--findings", f)

        second = FOUND[0] | {"summary": "y is wrong"}
        rejected = [f | {"verdict": "rejected", "reason": "it is set above"} for f in (FOUND[0], second)]
        self.ok("round", number, "--as", "codex-7f3a")
        self.assertIn("was clean", answer(self.refused, "pass", rejected))
        f = self.note(json.dumps([FOUND[0], second]), "draft-codex-7f3a.json")
        self.ok("round", number, "--as", "codex-7f3a", "--findings", f)

        self.assertIn("leaves out", answer(self.refused, "pass", rejected[:1]))
        for bad in ({"reason": " "}, {"verdict": "skipped"}, {"verdict": "accepted"}):
            self.assertIn("needs `", answer(self.refused, "pass", [rejected[0], rejected[1] | bad]))
        self.assertIn("give --findings", answer(self.refused, "skip", rejected))

        self.assertIn("it is set above", answer(self.ok, "pass", rejected))
        shown = self.ok("show", number)
        self.assertIn("Rejected findings:", shown)
        self.assertIn("Rejected: it is set above", shown)
        self.assertEqual(db.answers(db.review(number), "findings"), [])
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

    def leave(self, name):
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="")
        with contextlib.redirect_stdout(out):
            self.assertEqual(team.main(["leave", "--as", name, "--repo", str(self.repo)]), 0)
        out.flush()
        return out.buffer.getvalue().decode()

    def test_leave_opens_the_review_for_another_worker(self):
        number = self.ask()
        self.assertIn("team leave --as codex-7f3a", self.ok("take", number, "--as", "codex-7f3a"))
        for _ in range(3):
            f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
            self.ok("round", number, "--as", "codex-7f3a", "--findings", f)
        self.assertIn(f"Review {number} is open again", self.leave("codex-7f3a"))
        self.refused("round", number, "--as", "codex-7f3a")

        out = self.ok("take", number, "--as", "codex-0002")
        self.assertIn("Rounds already saved for this review:\nRound 1", out)
        self.assertIn("Round 3", out)
        self.assertIn("save at least one round", self.refused("answer", number, "--as", "codex-0002", "pass"))
        self.ok("round", number, "--as", "codex-0002")
        self.ok("answer", number, "--as", "codex-0002", "pass")
        self.assertEqual([saved["number"] for saved in db.rounds(number)], [1, 2, 3, 4])

        before = db.review(number)
        self.leave("codex-0002")
        self.assertEqual(db.review(number), before)

    def test_only_the_last_reviewers_rounds_count_at_push(self):
        number = self.ask()
        for name, count in (("codex-7f3a", 3), ("codex-0002", 1)):
            self.ok("take", number, "--as", name)
            for _ in range(count):
                self.ok("round", number, "--as", name, "--findings", self.note(json.dumps(FOUND), f"draft-{name}.json"))
            if name == "codex-7f3a":
                self.leave(name)
        self.ok("answer", number, "--as", "codex-0002", "findings", "--findings", self.note(json.dumps(FOUND), "draft-codex-0002.json"))
        found = self.push("git push")
        self.assertEqual(found.action, "deny")
        self.assertIn("1 of 3 rounds", found.reason)

    def test_rounds_without_a_reviewer_stay_with_the_one_who_is_freed(self):
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.ok("round", number, "--as", "codex-7f3a")
        db.rows("UPDATE rounds SET reviewer = NULL")
        self.leave("codex-7f3a")
        self.ok("take", number, "--as", "codex-0002")
        self.assertEqual(db.rounds(number, "codex-0002"), [])
        self.assertEqual(len(db.rounds(number, "codex-7f3a")), 1)

    def test_skip_keeps_own_commit(self):
        number = self.ask()
        own_sha = db.review(number)["commit_sha"]
        self.ok("take", number, "--as", "codex-7f3a")
        self.save("a.py", "x = 'skip'\n")
        self.ok("answer", number, "--as", "codex-7f3a", "skip")
        self.assertEqual(db.review(number)["commit_sha"], own_sha)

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

    def test_ask_after_loop_findings_requires_approval(self):
        goal_id = self._add_goal()
        self.git("checkout", "-q", "-b", f"goal-{goal_id}")
        self.change(2)
        self._loop_findings(rounds=1)

        out = self.refused("ask", "origin", "--as", "claude-0001", "--brief", self.note("again"))
        self.assertIn("Ask the user", out)
        self.assertIn("--approved", out)

        out = self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("again"), "--approved")
        self.assertIn("is saved", out)

        number = db.newest_review(repo_key(self.repo), "origin", self.head())["id"]
        self.ok("take", number, "--as", "codex-0002")
        f = self.note(json.dumps(FOUND), "draft-codex-0002.json")
        self.ok("round", number, "--as", "codex-0002", "--findings", f)
        f = self.note(json.dumps(FOUND), "draft-codex-0002.json")
        self.ok("answer", number, "--as", "codex-0002", "findings", "--findings", f)

        with db.opened() as con:
            con.execute("UPDATE goals SET needs_review = '2026-01-01T00:00:00Z' WHERE id = ?", (goal_id,))
        out = self.refused("ask", "origin", "--as", "claude-0001", "--brief", self.note("user asked"))
        self.assertIn("Ask the user", out)
        self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("user asked"), "--approved")
        self.assertIsNone(db.goal_state(goal_id, repo_key(self.repo))["needs_review"])

    def test_findings_with_no_saved_round_still_need_the_users_yes(self):
        self.reviewed("findings")
        self.assertIn("--approved", self.push("git push origin main").reason)
        self.assertIn("Ask the user", self.refused("ask", "origin", "--as", "claude-0001", "--brief", self.note("again")))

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

        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.ok("round", number, "--as", "codex-7f3a")
        with mock.patch.object(squash, "remote_branch", return_value=False):
            ans = self.ok("answer", number, "--as", "codex-7f3a", "pass")
            shown = self.ok("show", number)
        self.assertIn("Tell whoever started you", ans)
        self.assertNotIn("squash", ans)
        for text in ("squash", "gate --push origin", "ask the user"):
            self.assertIn(text, shown)

        self.change(3)
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.ok("round", number, "--as", "codex-7f3a")
        with mock.patch.object(squash, "remote_branch", return_value=True):
            ans = self.ok("answer", number, "--as", "codex-7f3a", "pass")
            shown = self.ok("show", number)
        self.assertIn("no squash", shown)
        self.assertIn("already on the remote", shown)

        self.change(4)
        number, ans = self._loop_findings(rounds=1)
        shown = self.ok("show", number)
        self.assertIn("Problems are left", shown)
        for text in (ans, shown):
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

    def test_round_keeps_the_findings_file_and_the_answer_deletes_it(self):
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        f = self.note(json.dumps(FOUND), "draft-codex-7f3a.json")
        self.ok("round", number, "--as", "codex-7f3a", "--findings", f)
        self.assertTrue(Path(f).exists())
        self.ok("answer", number, "--as", "codex-7f3a", "findings", "--findings", f)
        self.assertFalse(Path(f).exists())

    def test_round_and_pass_need_the_reviewed_branch(self):
        number = self.ask()
        self.ok("take", number, "--as", "codex-7f3a")
        self.ok("round", number, "--as", "codex-7f3a")
        self.git("checkout", "-q", "-b", "side")
        for args in (("round", number, "--as", "codex-7f3a"), ("answer", number, "--as", "codex-7f3a", "pass")):
            self.assertIn("Check out main", self.refused(*args))
        other = self.repo.parent / "main-folder"
        self.git("worktree", "add", "-q", str(other), "main")
        self.assertIn("main-folder", self.refused("round", number, "--as", "codex-7f3a"))
        self.assertEqual(len(db.rounds(number)), 1)

    def test_loop_steps_stop_on_clean_and_end_with_a_report(self):
        out = self.ok("take", self.ask(), "--as", "codex-7f3a")
        self.assertIn("run the pr-review-loop skill", out)
        self.assertIn("Tell whoever started you the result, once", out)

    def test_approved_command_quotes_the_brief_and_a_new_base_still_asks(self):
        require_git_sh()
        self._loop_findings()
        self.git("push", "-q", "origin", "main")
        self.change(2)
        brief = self.note("again", "a brief.md")
        out = self.refused("ask", "origin", "--as", "claude-0001", "--brief", brief)
        self.assertIn(f'--brief "{Path(brief).as_posix()}"', out)

    def test_repo_config_can_turn_the_loop_off_but_not_on(self):
        self.save(".agents/guard.toml", "review_loop = true\n")
        home = config.home() / ".agents" / "guard.toml"
        home.parent.mkdir(parents=True, exist_ok=True)
        before = home.read_text(encoding="utf-8") if home.exists() else None
        self.addCleanup(lambda: home.unlink() if before is None else home.write_text(before, encoding="utf-8"))
        home.write_text("review_loop = false\n", encoding="utf-8")
        self.assertFalse(config.for_path(str(self.repo))["review_loop"])
        home.write_text(f'trusted_repos = ["{self.repo.as_posix()}"]\nreview_loop = false\n', encoding="utf-8")
        self.assertFalse(config.for_path(str(self.repo))["review_loop"])

    def test_goal_branch_without_a_goal_pushes_as_other_branches_do(self):
        self.git("checkout", "-q", "-b", "goal-5")
        self.change(2)
        self.change(3)
        self.reviewed("pass")
        self.assertEqual(self.kind("git push origin goal-5"), "ask")

    def test_usage_names_review_round(self):
        self.assertIn("review ask|take|round|answer|show", cli.USAGE)

    def test_loop_off_keeps_old_ask_and_end_messages(self):
        goal_id = self._add_goal(needs_review="pr comment")
        self.git("checkout", "-q", "-b", f"goal-{goal_id}")
        self.save(".agents/guard.toml", "review_loop = false\n")
        self.assertEqual(self.gate("--push", "origin")[0], 0)

        number, ans = self._loop_findings(rounds=1)
        shown = self.ok("show", number)
        self.assertNotIn("Problems are left", ans)
        self.assertNotIn("Problems are left", shown)

        self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("again"))
        self.assertIsNone(db.goal_state(goal_id, repo_key(self.repo))["needs_review"])

        number = db.newest_review(repo_key(self.repo), "origin", self.head())["id"]
        self.ok("take", number, "--as", "codex-0002")
        ans = self.ok("answer", number, "--as", "codex-0002", "pass")
        self.assertNotIn("squash", ans)
        self.assertNotIn("squash", self.ok("show", number))

        self.change(3)
        self._loop_findings(rounds=1)
        with mock.patch.object(squash, "remote_branch", return_value=True):
            found = self.push("git push origin " + f"goal-{goal_id}")
        self.assertEqual((found.action, found.fix), ("deny", True))
        self.assertNotIn("rounds with findings open", found.reason)
        self.assertIn("Fix them in a new commit", found.reason)
