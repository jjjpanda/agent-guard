import contextlib
import io
import subprocess
from concurrent.futures import ThreadPoolExecutor

from agent_guard import review
from agent_guard.core import allow, db, mail
from agent_guard.core.config import repo_key
from agent_guard.core.event import Event

from .helpers import require_git_sh
from .review_cases import ReviewCase


class ReviewTest(ReviewCase):
    def test_review_helpers_require_user_approval(self):
        out = self.ok("ask", "origin", "--as", "claude-0001", "--brief", self.note("goal"))
        self.assertIn("Give the user this line to paste in a fresh chat", out)
        self.assertIn("Only as a last resort, with the user's approval", out)
        self.assertIn("Start a fresh helper", review.PASS_ON)
        self.assertIn("If you can't start one", review.PASS_ON)

    def test_push_follows_the_newest_review(self):
        self.assertIn("review ask origin --as claude --brief", self.push("git push").reason)
        number = self.ask()
        self.assertIn(f"review take {number} --as claude", self.push("git push").reason)
        self.assertIn("goal", self.ok("take", number, "--as", "codex-7f3a").lower())
        self.assertIn("codex-7f3a has not answered", self.push("git push").reason)
        self.assertEqual(self.kind("git push"), "fix")
        self.ok("round", number, "--as", "codex-7f3a")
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
        require_git_sh()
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
        self.ok("round", number, "--as", "codex-0002")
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

    def test_ask_names_a_parent_folder_worker(self):
        parent, near = self.repo.parent.resolve().as_posix(), repo_key(self.repo) + "-near"
        db.rows("INSERT INTO agents (name, app, repo) VALUES ('codex-0005', 'codex', ?), ('codex-0006', 'codex', ?)", parent, near)
        ask = ("ask", "origin", "--as", "claude-0001", "--brief")
        self.assertIn("in another app: codex-0005. One", self.ok(*ask, self.note("goal")))
        db.rows("INSERT INTO goals (title, done_when, repo, head) VALUES ('g', 'g', ?, 'claude-0001')", repo_key(self.repo))
        db.rows("INSERT INTO tasks (goal_id, title, done_when, past) VALUES (1, 't', 't', 'codex-0005')")
        self.assertNotIn("in another app", self.ok(*ask, self.note("goal")))

    def test_second_is_gone_but_old_rows_still_show(self):
        number = self.ask()
        self.assertNotIn("second", self.ok("take", number, "--as", "codex-7f3a"))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            review.parse(["answer", str(number), "--as", "codex-7f3a", "second"])
        db.rows("UPDATE reviews SET result = 'second' WHERE id = ?", number)
        self.assertIn(f"Review {number}: second", self.ok("show", number))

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

    def test_reviewer_hears_repo_broadcasts_without_joining_a_team(self):
        from agent_guard import team

        number, name = self.ask(), "codex-7f3a"
        event = Event("bash", command=allow.guard_command("review", "take", number, "--as", name, "--repo", str(self.repo)),
                      cwd=str(self.repo.parent), app="codex", session_id="reviewer")
        mail.learn(event)
        self.ok("take", number, "--as", name)
        db.rows("INSERT INTO messages (repo, author, text) VALUES (?, 'user', 'Pause the review.')", repo_key(self.repo))
        self.assertEqual(len(mail.for_caller(event)), 1)
        self.assertEqual(mail.for_caller(event), [])
        self.assertEqual(db.rows(review.READY, repo_key(self.repo), "claude", "claude-1234", "feature"), [])
        row = db.rows("SELECT team_seen, last_seen FROM agents WHERE name = ?", name)[0]
        self.assertEqual(row["team_seen"], "")
        self.assertTrue(row["last_seen"])
        team.sign_in("claude", repo_key(self.repo))
        self.assertEqual(len(db.rows("SELECT 1 FROM agents WHERE name = ?", name)), 1)

    def test_only_the_reviewer_answers_and_only_once(self):
        number = self.ask()
        self.refused("answer", number, "--as", "codex-7f3a", "pass")
        self.ok("take", number, "--as", "codex-7f3a")
        self.refused("answer", number, "--as", "codex-0002", "pass")
        for text in ("not json", "[]", "{}", '["x"]', ""):
            self.refused("answer", number, "--as", "codex-7f3a", "findings", "--findings", self.note(text, "bad.json"))
        self.refused("answer", number, "--as", "codex-7f3a", "findings")
        self.ok("round", number, "--as", "codex-7f3a")
        self.ok("answer", number, "--as", "codex-7f3a", "pass")
        self.refused("answer", number, "--as", "codex-7f3a", "skip")

    def test_a_replaced_review_no_longer_counts(self):
        old = self.ask()
        self.ok("take", old, "--as", "codex-7f3a")
        self.ask()
        self.refused("answer", old, "--as", "codex-7f3a", "pass")

