from unittest import mock

from agent_guard import team_prs
from agent_guard.core import db

from .team_cases import CommandCase


class PrFeedbackTest(CommandCase):
    def setUp(self):
        super().setUp()
        self.times = {"issues": [], "pulls": []}
        self.numbers = ["7"]
        self.gh = self.enterContext(mock.patch.object(team_prs, "gh", side_effect=self.answer))

    def answer(self, repo, *args):
        if args[0] == "pr":
            return self.numbers
        return None if self.times is None else self.times[args[1].split("/")[3]]

    def pushed(self, *titles):
        goal = self.start(*titles)
        self.git("update-ref", f"refs/remotes/origin/goal-{goal}", f"goal-{goal}")
        return goal

    def tasks(self):
        return db.rows("SELECT title, state, done_when FROM tasks ORDER BY id")

    def test_an_unpushed_goal_does_not_ask_github(self):
        self.start()
        self.ok(self.HEAD, "status")
        self.gh.assert_not_called()

    def test_no_pr_or_no_human_comment_adds_nothing(self):
        self.pushed()
        self.ok(self.HEAD, "status")
        self.numbers = []
        self.times["issues"] = ["2026-01-01T00:00:00Z"]
        self.ok(self.HEAD, "status")
        self.assertEqual(self.tasks(), [])

    def test_a_failed_lookup_adds_nothing(self):
        self.pushed()
        self.times = None
        self.assertNotIn("PR #", self.ok(self.HEAD, "status"))
        self.assertEqual(self.tasks(), [])

    def test_feedback_adds_one_task_and_newer_feedback_waits_for_it(self):
        self.pushed()
        self.times["pulls"] = ["2026-01-01T00:00:00Z"]
        out = self.ok(self.HEAD, "status")
        self.assertIn("PR #7: human feedback up to 2026-01-01T00:00:00Z went to task 1, open", out)
        self.assertIn("address-findings skill on PR #7", self.tasks()[0]["done_when"])
        self.times["issues"] = ["2026-01-02T00:00:00Z"]
        self.ok(self.HEAD, "status")
        self.assertEqual(len(self.tasks()), 1)
        db.rows("UPDATE tasks SET state = 'merged', worker = 'codex-0001'")
        self.ok(self.HEAD, "status")
        self.assertEqual([t["state"] for t in self.tasks()], ["merged", "open"])
        db.rows("UPDATE tasks SET state = 'merged', worker = 'codex-0001'")
        self.ok(self.HEAD, "status")
        self.assertEqual(len(self.tasks()), 2)

    def test_a_new_comment_marks_the_goal_as_needing_review(self):
        self.pushed()
        self.times["issues"] = ["2026-01-01T00:00:00Z"]
        out = self.ok(self.HEAD, "status")
        self.assertIn("Needs review: New comment on PR #7, up to 2026-01-01T00:00:00Z", out)

    def test_feedback_reopens_a_done_goal_without_its_old_open_tasks(self):
        goal = self.pushed("old")
        self.git("-C", str(self.folder("goal-1")), "commit", "-q", "--allow-empty", "--no-verify", "-m", "work")
        self.git("update-ref", "refs/remotes/origin/goal-1", "goal-1")
        self.ok(self.HEAD, "finish", goal)
        self.times["issues"] = ["2026-01-01T00:00:00Z"]
        self.ok(self.HEAD, "status")
        self.assertEqual([t["state"] for t in self.tasks()], ["back", "open"])
        self.assertIn("Address feedback on PR #7", self.ok(self.ONE, "take"))

    def test_a_stopped_goal_is_left_alone(self):
        goal = self.pushed()
        self.ok(self.HEAD, "stop", goal)
        self.times["issues"] = ["2026-01-01T00:00:00Z"]
        self.ok(self.HEAD, "status")
        self.assertEqual(self.tasks(), [])

    def test_feedback_restores_a_deleted_done_goal_folder_for_merging(self):
        goal = self.pushed()
        folder = self.folder(f"goal-{goal}")
        self.git("-C", str(folder), "commit", "-q", "--allow-empty", "--no-verify", "-m", "work")
        head = self.git("rev-parse", f"goal-{goal}")
        self.ok(self.HEAD, "finish", goal)
        self.git("worktree", "remove", str(folder))
        self.assertFalse(folder.exists())
        self.times["issues"] = ["2026-01-01T00:00:00Z"]
        self.ok(self.HEAD, "status")
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.git("-C", str(folder), "rev-parse", "HEAD"), head)
        self.take_and_prepare(self.ONE, 1)
        self.hand_in(self.ONE, 1)
        self.merge(goal, 1)
        self.ok(self.HEAD, "merged", 1)
        self.assertEqual(self.states(), {1: ("merged", self.ONE)})
