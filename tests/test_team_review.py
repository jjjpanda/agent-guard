import json

from agent_guard.core import db
from agent_guard.core.config import repo_key

from .review_cases import FOUND
from .team_cases import CommandCase


class TeamReviewTest(CommandCase):
    def goal(self):
        return db.rows("SELECT state, needs_review FROM goals")[0]

    def ask(self, goal):
        return db.add_review(repo_key(self.repo), "origin", f"goal-{goal}", "b", self.git("rev-parse", "HEAD").strip(), "brief", self.HEAD)

    def test_review_saves_the_text_and_status_shows_it(self):
        goal = self.start()
        out = self.ok(self.HEAD, "review", goal, self.file("Check the new comments"))
        self.assertIn("review ask", out)
        self.assertEqual(self.goal(), {"state": "active", "needs_review": "Check the new comments"})
        self.assertIn("Needs review: Check the new comments", self.ok(self.HEAD, "status"))

    def test_only_the_lead_may_mark_a_goal(self):
        goal = self.start()
        self.assertIn("is the head of goal", self.refused(self.ONE, "review", goal, self.file("x")))
        self.assertIsNone(self.goal()["needs_review"])

    def test_review_makes_a_done_goal_active_without_its_old_tasks(self):
        goal = self.start("old")
        self.ok(self.HEAD, "finish", goal)
        self.ok(self.HEAD, "review", goal, self.file("Look again"))
        self.assertEqual(self.goal()["state"], "active")
        self.assertEqual(self.states(), {1: ("back", "user")})
        self.ok(self.HEAD, "finish", goal)
        self.assertEqual(self.goal(), {"state": "done", "needs_review": None})

    def test_status_shows_the_newest_review_and_each_round(self):
        goal = self.start()
        number = self.ask(goal)
        self.assertIn(f"Review {number}: not taken yet", self.ok(self.HEAD, "status"))
        db.take_review(number, self.ONE)
        self.assertIn(f"Review {number}: with {self.ONE}", self.ok(self.HEAD, "status"))
        db.save_round(number, self.ONE, 1, "c", json.dumps(FOUND * 2))
        db.save_round(number, self.ONE, 2, "c", None)
        db.answer_review(number, self.ONE, "pass", None)
        out = self.ok(self.HEAD, "status")
        self.assertIn(f"Review {number}: pass", out)
        self.assertIn(f"Review {number}, round 1: 2 problems", out)
        self.assertIn(f"Review {number}, round 2: clean", out)

    def test_a_worker_runs_the_loop_in_the_folder_of_the_branch(self):
        goal = self.start()
        self.ask(goal)
        out = self.ok(self.ONE, "take")
        self.assertIn("standing yes", out)
        self.assertIn(self.folder(f"goal-{goal}").as_posix(), out)
        self.assertNotIn("Don't review it yourself", out)

    def test_a_worker_stops_when_no_folder_has_the_branch(self):
        number = db.add_review(repo_key(self.repo), "origin", "nowhere", "b", "c", "brief", self.HEAD)
        out = self.refused(self.ONE, "take")
        self.assertIn(f"you hold review {number}, but no folder has nowhere checked out", out)

    def test_with_the_loop_off_a_worker_passes_the_review_on(self):
        self.write(".agents/guard.toml", "review_loop = false\n")
        self.commit()
        self.ask(self.start())
        out = self.ok(self.ONE, "take")
        self.assertIn("Don't review it yourself", out)
        self.assertNotIn("standing yes", out)
