import os
from unittest import mock

from agent_guard import review, team
from agent_guard.core import db
from agent_guard.core.config import linked_roots, repo_key

from .team_cases import CommandCase


class TeamLinksTest(CommandCase):
    def link_dir(self, target, link):
        if os.name == "nt":
            import _winapi

            try:
                _winapi.CreateJunction(str(target), str(link))
            except PermissionError:
                self.skipTest("junctions not permitted")
        else:
            link.symlink_to(target, target_is_directory=True)

    def goal_at(self, repo):
        return db.rows("INSERT INTO goals (title, done_when, repo, head) VALUES ('g', 'd', ?, ?) RETURNING id",
                       repo_key(repo), self.HEAD)[0]["id"]

    def task_at(self, repo):
        goal = self.goal_at(repo)
        return db.rows("INSERT INTO tasks (goal_id, title, done_when) VALUES (?, 't', 'd') RETURNING id", goal)[0]["id"]

    def test_take_finds_tasks_reviews_and_goals_through_links(self):
        parent = self.repo.parent / "plain"
        nested = parent / "nested"
        nested.mkdir(parents=True)
        outside = self.repo.parent / "outside"
        outside.mkdir()
        self.task_at(outside)
        outside_review = db.add_review(repo_key(outside), "origin", "main", "0" * 40, "1" * 40, "outside", self.HEAD)
        for depth, folder in enumerate((parent, nested), 1):
            with self.subTest(depth=depth):
                target = self.repo.parent / f"target-{depth}"
                target.mkdir()
                self.link_dir(target, folder / "link")
                task = self.task_at(target)
                scope = linked_roots(parent)
                self.assertTrue(team.active(repo_key(parent), watch=scope))
                with mock.patch.object(team, "hand_over") as handed:
                    self.ok(self.ONE, "take", repo=parent)
                self.assertEqual(handed.call_args.args[0]["id"], task)
                self.assertTrue(team.worked(repo_key(parent), self.ONE, watch=scope))
                team.change(team.holding(self.ONE), state="done")
                number = db.add_review(repo_key(target), "origin", "main", "0" * 40, "2" * 40, "linked", self.HEAD)
                with mock.patch.object(team, "give_review") as handed:
                    self.ok(self.TWO, "take", repo=parent)
                self.assertEqual(handed.call_args.args[2], number)
                db.answer_review(number, self.TWO, "pass", None)
                db.rows("UPDATE goals SET state = 'stopped' WHERE repo = ?", repo_key(target))
        self.assertFalse(team.active(repo_key(parent), watch=linked_roots(parent)))
        self.assertEqual(db.review(outside_review)["reviewer"], None)
        self.assertEqual(db.rows("SELECT state FROM tasks WHERE id = 1")[0]["state"], "open")

    def test_scan_stops_at_two_levels_and_handles_broken_links_and_loops(self):
        parent = self.repo.parent / "plain"
        deep = parent / "one" / "two"
        deep.mkdir(parents=True)
        self.link_dir(parent, parent / "loop")
        target = self.repo.parent / "target"
        target.mkdir()
        self.link_dir(target, deep / "too-deep")
        doomed = self.repo.parent / "doomed"
        doomed.mkdir()
        self.link_dir(doomed, parent / "broken")
        doomed.rmdir()
        self.task_at(target)
        scope = linked_roots(parent)
        self.assertFalse(team.active(repo_key(parent), watch=scope))
        self.assertIsNone(team.claim(repo_key(parent), self.ONE, watch=scope))

    def test_a_worker_behind_a_link_is_seen_from_the_repo(self):
        parent = self.repo.parent / "plain"
        parent.mkdir()
        self.link_dir(self.repo, parent / "link")
        db.rows("INSERT INTO agents (name, app, repo) VALUES (?, 'opencode', ?)", self.TWO, repo_key(parent))
        ready = db.rows(review.READY, repo_key(self.repo), "claude", self.HEAD, "main")
        self.assertEqual([row["name"] for row in ready], [self.TWO])
        repos, here = team.nearby(repo_key(self.repo), [])
        self.assertEqual([row["name"] for row in db.rows(f"SELECT name FROM agents WHERE {here}", *repos)], [self.TWO])

    def test_take_scans_once_while_waiting(self):
        parent = self.repo.parent
        with mock.patch.object(team, "linked_roots", wraps=linked_roots) as scanned, \
                mock.patch.object(team, "pause", side_effect=lambda *args: self.task_at(self.repo)) as paused, \
                mock.patch.object(team, "hand_over"):
            self.ok(self.ONE, "take", "--wait", 1, repo=parent)
        scanned.assert_called_once_with(parent)
        paused.assert_called_once()
        self.assertIsNotNone(team.holding(self.ONE))

    def test_link_scope_filters_tasks_reviews_and_goals(self):
        parent = self.repo.parent / "plain"
        parent.mkdir()
        scope = (str(parent), str(self.repo))
        task = self.task_at(self.repo)
        self.assertFalse(team.active(str(parent), watch=(str(parent),)))
        self.assertTrue(team.active(str(parent), watch=scope))
        self.assertEqual(team.claim(str(parent), self.ONE, watch=scope)["id"], task)
        self.assertTrue(team.worked(str(parent), self.ONE, watch=scope))
        number = db.add_review(repo_key(self.repo), "origin", "main", "0" * 40, "1" * 40, "linked", self.HEAD)
        self.assertIsNone(team.claim_review(str(parent), self.TWO, watch=(str(parent),)))
        self.assertEqual(team.claim_review(str(parent), self.TWO, watch=scope), number)
        self.assertEqual(team.claim_review(str(parent), self.TWO, watch=scope), number)
