import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from agent_guard import team
from agent_guard.core import db
from agent_guard.core.allow import guard_command
from agent_guard.core.config import repo_key
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .team_cases import CommandCase, KILLED, RACE, ROOT, TeamCase


class TeamReposTest(CommandCase):
    def test_eight_agents_race_for_300_tasks(self):
        goal = self.start()
        db.rows("INSERT INTO goals (title, done_when, repo, head, state) VALUES ('s', 's', ?, 'x', 'stopped'), ('o', 'o', 'other', 'x', 'active')",
                self.repo.as_posix())
        team.add_tasks(2, [("s", "s", None)])
        team.add_tasks(3, [("o", "o", None)])
        with db.opened() as con:
            con.executemany("INSERT INTO tasks (goal_id, title, done_when) VALUES (?, 't', 't')", [(goal,)] * 300)
        runs = [subprocess.Popen([sys.executable, "-c", RACE, str(ROOT), self.repo.as_posix(), f"codex-000{i}"], stdout=subprocess.PIPE, text=True)
                for i in range(8)]
        taken = [number for run in runs for number in run.communicate()[0].split()]
        self.assertEqual((len(taken), len(set(taken))), (300, 300))
        self.assertEqual({row["state"] for row in db.rows("SELECT state FROM tasks WHERE goal_id <> ?", goal)}, {"open"})

    def make_other_repo(self, name="other"):
        other = self.repo.parent / name
        other.mkdir()
        self.git("-C", str(other), "init", "-q")
        self.git("-C", str(other), "config", "user.name", "Test")
        self.git("-C", str(other), "config", "user.email", "test@users.noreply.github.com")
        (other / "b.py").write_text("z = 1\n", encoding="utf-8")
        self.git("-C", str(other), "add", "-A")
        self.git("-C", str(other), "commit", "-q", "--no-verify", "-m", "init")
        return other

    def test_two_repos_under_one_goal_from_start_to_finish(self):
        other = self.make_other_repo()
        goal = self.start()
        out = self.ok(self.HEAD, "tasks", goal, self.file([
            {"title": "main work", "done_when": "a works"},
            {"title": "other work", "done_when": "b works", "repo": str(other)},
        ]))
        for repo in (self.repo, other):
            self.assertIn(team.command(repo_key(repo), "take", "--as", "<app>"), out)
        self.assertTrue((other / ".worktrees" / f"goal-{goal}").exists())
        self.assertIn("Task 1 of goal 1: main work", self.ok(self.ONE, "take"))
        self.assertIn("Task 2 of goal 1: other work", self.ok(self.TWO, "take", repo=other))
        self.assertIn(f"folder 2 --as {self.TWO}", self.ok(self.TWO, "take", repo=other))
        self.ok(self.ONE, "folder", 1)
        self.ok(self.TWO, "folder", 2, repo=other)
        other_task = other / ".worktrees" / "task-2"
        self.assertTrue(other_task.exists())
        self.work(self.ONE, 1)
        (other_task / "t2.py").write_text("z = 2\n", encoding="utf-8")
        self.git("-C", str(other_task), "add", "-A")
        self.git("-C", str(other_task), "commit", "-q", "--no-verify", "-m", "work")
        self.ok(self.ONE, "done", 1, self.file("done one"))
        self.ok(self.TWO, "done", 2, self.file("done two"), repo=other)
        status_here = self.ok(self.HEAD, "status")
        status_there = self.ok(self.HEAD, "status", repo=other)
        self.assertIn(f"(in {other.as_posix()})", status_here)
        self.assertIn(f'git -C "{self.folder("goal-1").as_posix()}" merge --no-edit task-<number>', status_here)
        self.assertIn(f'git -C "{(other / ".worktrees" / "goal-1").as_posix()}" merge --no-edit task-<number>', status_here)
        self.assertIn("main work", status_there)
        self.assertIn("other work", status_there)
        self.merge(goal, 1)
        self.ok(self.HEAD, "merged", 1)
        self.git("-C", str(other / ".worktrees" / "goal-1"), "merge", "-q", "--no-edit", "task-2")
        self.ok(self.HEAD, "merged", 2, repo=other)
        self.assertFalse(other_task.exists())
        self.git("merge", "-q", "goal-1")
        out = self.ok(self.HEAD, "finish", goal)
        self.assertIn(f"in {(other / '.worktrees' / 'goal-1').as_posix()}", out)
        self.assertFalse(self.folder("goal-1").exists())
        self.assertTrue((other / ".worktrees" / "goal-1").exists())
        self.git("-C", str(other), "merge", "-q", "goal-1")
        self.ok(self.HEAD, "finish", goal)
        self.assertFalse((other / ".worktrees" / "goal-1").exists())

    def test_split_tasks_stay_in_the_repo_of_the_old_one(self):
        other, goal = self.make_other_repo(), self.start()
        self.ok(self.HEAD, "tasks", goal, self.file([{"title": "other", "done_when": "works", "repo": str(other)}]))
        self.ok(self.ONE, "take", repo=other)
        self.ok(self.ONE, "back", 1, self.file("too big"), repo=other)
        self.ok(self.HEAD, "split", 1, self.file([{"title": "a", "done_when": "a"},
                                                {"title": "b", "done_when": "b", "repo": str(self.repo)}]))
        self.assertIn("Task 2 of goal 1: a", self.ok(self.ONE, "take", repo=other))
        self.assertIn("Task 3 of goal 1: b", self.ok(self.TWO, "take"))

    def test_clear_reaches_the_goals_own_repo(self):
        other, goal = self.make_other_repo(), self.start()
        self.ok(self.HEAD, "tasks", goal, self.file([{"title": "other", "done_when": "works", "repo": str(other)}]))
        self.ok(self.ONE, "status")
        self.ok(self.HEAD, "clear", self.ONE, repo=other)
        self.assertEqual(db.rows("SELECT 1 FROM agents WHERE name = ?", self.ONE), [])

    def test_the_user_clears_an_agent_from_a_repo_with_no_goal(self):
        other = self.make_other_repo()
        self.start("one")
        self.ok(self.ONE, "take")
        self.ok(self.ONE, "status", repo=other)
        self.assertIn("Task 1 is open again", self.ok("user", "clear", self.ONE, repo=other))
        self.assertEqual((self.states(), self.names()), ({1: ("open", None)}, {self.HEAD}))

    def test_a_bad_repo_in_the_list_saves_nothing(self):
        plain = self.repo.parent / "plain"
        plain.mkdir()
        empty = self.repo.parent / "empty"
        empty.mkdir()
        self.git("-C", str(empty), "init", "-q")
        goal = self.start()
        for bad in (plain, empty):
            out = self.refused(self.HEAD, "tasks", goal, self.file([
                {"title": "good", "done_when": "works"},
                {"title": "bad", "done_when": "fails", "repo": str(bad)},
            ]))
            self.assertIn(str(bad), out)
            self.assertEqual(self.states(), {})
        with mock.patch.object(team, "GUARD_ROOT", self.repo):
            out = self.refused(self.HEAD, "tasks", goal, self.file([
                {"title": "guard", "done_when": "fails", "repo": str(self.repo)},
            ]))
            self.assertIn("separate clone", out)
        other = self.make_other_repo()
        self.git("-C", str(other), "worktree", "add", "-q", str(self.repo.parent / "linked"))
        with mock.patch.object(team, "GUARD_ROOT", other):
            linked = [{"title": "guard", "done_when": "fails", "repo": str(self.repo.parent / "linked")}]
            self.assertIn("separate clone", self.refused(self.HEAD, "tasks", goal, self.file(linked)))
        self.git("-C", str(other), "branch", f"goal-{goal}")
        taken = [{"title": "other", "done_when": "fails", "repo": str(other)}]
        self.assertIn("from other work", self.refused(self.HEAD, "tasks", goal, self.file(taken)))
        self.assertEqual(self.states(), {})

    def test_failed_goal_folder_creation_saves_no_tasks(self):
        other = self.make_other_repo("blocked")
        blocker = other / ".worktrees" / "goal-1"
        blocker.mkdir(parents=True)
        (blocker / "x").write_text("x", encoding="utf-8")
        goal = self.start()
        self.refused(self.HEAD, "tasks", goal, self.file([
            {"title": "main", "done_when": "works"},
            {"title": "other", "done_when": "fails", "repo": str(other)},
        ]))
        self.assertEqual(self.states(), {})

    def test_a_failed_checkout_leaves_no_branch_behind(self):
        other, goal = self.make_other_repo(), self.start()
        (other / ".gitattributes").write_text("*.py filter=bad\n", encoding="utf-8")
        self.git("-C", str(other), "add", ".gitattributes")
        self.git("-C", str(other), "commit", "-q", "--no-verify", "-m", "filter")
        self.git("-C", str(other), "config", "filter.bad.smudge", "false")
        self.git("-C", str(other), "config", "filter.bad.required", "true")
        items = [{"title": "other", "done_when": "works", "repo": str(other)}]
        self.refused(self.HEAD, "tasks", goal, self.file(items))
        self.git("-C", str(other), "config", "filter.bad.smudge", "cat")
        self.assertIn("Added task 1", self.ok(self.HEAD, "tasks", goal, self.file(items)))

    def test_a_worker_passes_its_review_to_a_helper(self):
        from agent_guard import review as rev
        repo, name = repo_key(self.repo), "codex-0009"
        number = db.add_review(repo, "origin", "main", "0" * 40, "1" * 40, "the goal", self.HEAD)
        for _ in range(2):
            out = self.ok(name, "take")
            self.assertIn(f"review take {number} --as {name}", out)
            self.assertIn("team take", out)
            self.assertNotIn("the goal", out)
        row = [number, "--as", name, "--repo", str(self.repo)]
        with mock.patch.object(rev, "hand_over") as handed:
            self.assertEqual(rev.main(["take", *map(str, row)]), 0)
            handed.assert_called_once()
            db.answer_review(number, name, "pass", None)
            self.assertEqual(rev.main(["take", *map(str, row)]), 1)

    def test_branch_clash_and_review_exclusion_across_repos(self):
        other = self.make_other_repo("second")
        self.git("-C", str(other), "branch", "task-40")
        goal = self.start()
        self.ok(self.HEAD, "tasks", goal, self.file([
            {"title": "first", "done_when": "works"},
            {"title": "second", "done_when": "works", "repo": str(other)},
        ]))
        self.assertEqual(sorted(self.states()), [41, 42])
        self.ok(self.ONE, "take")
        self.ok(self.TWO, "take", repo=other)
        number = db.add_review(repo_key(other), "origin", f"goal-{goal}", "0" * 40, "1" * 40, "brief", self.HEAD)
        self.assertEqual([team.claim_review(repo_key(other), name) for name in (self.HEAD, self.ONE, self.TWO)], [None] * 3)
        self.assertEqual(team.claim_review(repo_key(other), "codex-0009"), number)
        from agent_guard import review as rev
        db.rows("INSERT OR REPLACE INTO agents (name, app, repo) VALUES (?, 'codex', ?), ('codex-0009', 'codex', ?)",
                self.ONE, repo_key(other), repo_key(other))
        ready = [row["name"] for row in db.rows(rev.READY, repo_key(other), "claude", self.HEAD, f"goal-{goal}")]
        self.assertNotIn(self.ONE, ready)
        self.assertIn("codex-0009", ready)


