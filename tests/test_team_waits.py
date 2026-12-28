import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from agent_guard import team, worktrees
from agent_guard.core import db
from agent_guard.core.config import repo_key, state_dir, user

from .team_cases import CommandCase, KILLED, ROOT


class TeamWaitsTest(CommandCase):
    def test_old_branches_do_not_clash_with_new_numbers(self):
        self.git("branch", "goal-7")
        self.git("branch", "task-40")
        self.assertEqual(self.start("one"), 8)
        self.assertEqual(list(self.states()), [41])

    def test_the_guard_folder_and_bad_files_are_refused(self):
        with mock.patch.object(team, "GUARD_ROOT", self.repo):
            self.assertIn("separate clone", self.refused(self.HEAD, "goal", self.file("a\nb")))
        self.assertIn("what done means", self.refused(self.HEAD, "goal", self.file("only a title")))
        self.start()
        for bad in ("{}", "[]", '[{"title": "x"}]', "nope"):
            self.refused(self.HEAD, "tasks", 1, self.file(bad))
        self.assertEqual(self.states(), {})

    def test_setup_runs_once_in_trusted_repos_only(self):
        self.write(".agents/guard.toml", 'setup_command = "python -c \\"open(\'made\', \'w\')\\""\n')
        self.write(".env", "K=1")
        self.write(".gitignore", ".env\nmade\n")
        self.commit()
        self.start("one", "two", "three")
        out = self.take_and_prepare(self.ONE, 1)
        self.assertIn("isn't trusted", out)
        self.assertIn("The main folder has a .env", out)
        self.assertFalse((self.folder("task-1") / "made").exists())
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertIn("Setup is done", self.take_and_prepare(self.TWO, 2))
        self.assertTrue((self.folder("task-2") / "made").exists())
        out = self.ok(self.TWO, "folder", 2)
        self.assertIn("Work only in that folder", out)
        self.assertNotIn("Setup is done", out)
        with mock.patch.object(worktrees, "bounded", return_value=3):
            self.assertIn("failed with exit code 3", self.take_and_prepare("codex-0003", 3))
        self.assertEqual(self.states()[3], ("claimed", "codex-0003"))

    def test_waiting(self):
        self.assertIn("--wait 1500 ", self.ok(self.ONE, "take"))
        out = team.wait_command("r", self.ONE, "take")
        self.assertIn("--wait 1500 ", out)
        self.assertIn("give it 1500 seconds or more", out)
        self.assertNotIn("background", out)
        self.assertIn("background", self.ok(self.TWO, "take"))
        self.assertEqual(team.WAKES["antigravity"], 1500)
        self.assertIn("background", self.ok("antigravity-0001", "take"))
        self.assertIn("--wait 1500", team.wait_command("r", "antigravity-0001", "status"))
        goal = self.start()
        waiting = threading.Event()
        real_pause = team.pause

        def signal_pause(end, me, repo):
            waiting.set()
            real_pause(end, me, repo)

        def stop_goal():
            waiting.wait(5)
            db.rows("UPDATE goals SET state = 'stopped' WHERE id = ?", goal)

        with mock.patch.object(team, "pause", side_effect=signal_pause), ThreadPoolExecutor(1) as pool:
            timer = pool.submit(stop_goal)
            began = time.monotonic()
            out = self.ok(self.ONE, "take", "--wait", 30)
            self.assertIn("The goal has ended. Stop here", out)
            self.assertEqual(db.rows("SELECT name FROM agents WHERE name = ?", self.ONE), [])
            self.assertNotIn("--wait", out)
            self.assertLess(time.monotonic() - began, 10)
            timer.result()

    def test_a_worker_that_joins_before_the_head_keeps_waiting(self):
        for wait in (0, 1):
            out = self.ok(self.ONE, "take", "--wait", wait)
            self.assertIn("No goal is active here yet", out)
            self.assertIn("--wait 1500 ", out)

    def test_a_worker_that_asks_after_the_end_is_told_to_stop(self):
        goal = self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.hand_in(self.ONE, 1)
        self.merge(goal, 1)
        self.ok(self.HEAD, "merged", 1)
        self.ok(self.HEAD, "finish", goal)
        out = self.ok(self.ONE, "take")
        self.assertIn("The goal has ended. Stop here", out)
        self.assertNotIn("--wait", out)

    def idle_for(self, seconds):
        db.rows("UPDATE agents SET idle_since = datetime('now', ?) WHERE name = ?", f"-{seconds} seconds", self.ONE)

    def idle_since(self):
        return db.rows("SELECT idle_since FROM agents WHERE name = ?", self.ONE)[0]["idle_since"]

    def test_an_idle_worker_stops_at_the_limit_and_can_start_again(self):
        self.start("one")
        self.ok(self.TWO, "take")
        self.assertIn("--wait", self.ok(self.ONE, "take"))
        self.idle_for(5000)
        self.assertIn("--wait", self.ok(self.ONE, "take"))
        self.idle_for(5400)
        out = self.ok(self.ONE, "take", "--wait", 30)
        self.assertIn("nothing to do for 90 min", out)
        self.assertEqual(db.rows("SELECT name FROM agents WHERE name = ?", self.ONE), [])
        self.assertNotIn("--wait", out)
        self.assertIn("--wait", self.ok(self.ONE, "take"))

    def test_the_idle_limit_can_be_set_and_ends_a_wait_early(self):
        self.start("one")
        self.ok(self.TWO, "take")
        self.write("../.agents/guard.toml", "worker_idle_limit = 1\n")
        began = time.monotonic()
        self.assertIn("your time is up", self.ok(self.ONE, "take", "--wait", 30))
        self.assertLess(time.monotonic() - began, 10)

    def test_work_starts_the_idle_time_again(self):
        self.write("../.agents/guard.toml", "review_loop = false\n")
        self.ok(self.ONE, "take")
        self.assertTrue(self.idle_since())
        goal = self.start("one")
        self.ok(self.ONE, "take")
        self.assertEqual(self.idle_since(), None)
        self.idle_for(9000)
        db.rows("UPDATE tasks SET worker = ?", self.TWO)
        db.add_review(self.repo.as_posix(), "origin", f"goal-{goal + 1}", "0" * 40, "1" * 40, "brief", self.HEAD)
        self.assertIn("You hold review 1", self.ok(self.ONE, "take"))
        self.assertEqual(self.idle_since(), None)

    def test_a_waiting_head_has_no_idle_limit(self):
        self.start("one")
        self.ok(self.ONE, "take")
        self.write("../.agents/guard.toml", "worker_idle_limit = 0\n")
        self.assertIn("To wait for news", self.ok(self.HEAD, "status", "--wait", 1))

    def test_a_stopped_wait_loses_nothing(self):
        self.start()
        args = [sys.executable, "-c", KILLED, str(ROOT), "take", "--as", self.ONE, "--wait", "30", "--repo", str(self.repo)]
        waiting = subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
        self.ok(self.HEAD, "tasks", 1, self.file([{"title": "one", "done_when": "x"}]))
        self.assertEqual(waiting.stdout.readline().strip(), "claimed")
        waiting.kill()
        waiting.wait()
        waiting.stdout.close()
        self.assertEqual(self.states(), {1: ("claimed", self.ONE)})
        self.assertIn("Task 1 of", self.take_and_prepare(self.ONE, 1))
        self.assertTrue(self.folder("task-1").exists())

    def test_the_head_waits_for_news(self):
        self.start("one")
        self.ok(self.ONE, "take")
        for act in (lambda: db.rows("UPDATE tasks SET note = 'stuck'"), lambda: db.rows("UPDATE tasks SET state = 'back'"),
                    lambda: db.rows("UPDATE tasks SET state = 'done'")):
            db.rows("UPDATE tasks SET state = 'claimed', note = NULL")
            waiting = threading.Event()
            real_pause = team.pause

            def signal_pause(end, me, repo, waiting=waiting, real_pause=real_pause):
                waiting.set()
                real_pause(end, me, repo)

            def act_when_waiting(act=act, waiting=waiting):
                if not waiting.wait(5):
                    raise AssertionError("status never entered pause")
                act()

            with mock.patch.object(team, "pause", side_effect=signal_pause), ThreadPoolExecutor(1) as pool:
                timer = pool.submit(act_when_waiting)
                began = time.monotonic()
                self.ok(self.HEAD, "status", "--wait", 30)
                self.assertLess(time.monotonic() - began, 10)
                timer.result()

    def test_two_helpers_in_one_session_each_hold_a_task(self):
        self.start("one", "two")
        names = [re.search(r"You are (claude-\w+)", self.ok("claude", "take"))[1] for _ in range(2)]
        self.assertEqual(self.states(), {1: ("claimed", names[0]), 2: ("claimed", names[1])})

    def test_reviews_come_after_tasks_and_never_to_someone_who_worked_on_it(self):
        goal = self.start("one", "two")
        for name in (self.ONE, self.TWO):
            self.ok(name, "take")
        self.ok(self.HEAD, "free", 1)
        number = db.add_review(self.repo.as_posix(), "origin", f"goal-{goal}", "0" * 40, "1" * 40, "brief", self.HEAD)
        repo = self.repo.as_posix()
        self.assertEqual([team.claim_review(repo, name) for name in (self.HEAD, self.ONE, self.TWO)], [None] * 3)
        fresh = "codex-0009"
        self.assertIn("Task 1 of", self.ok(fresh, "take"))
        self.assertIsNone(team.claim_review(repo, fresh))
        self.assertEqual([team.claim_review(repo, "codex-0010") for _ in range(2)], [number] * 2)

    def test_a_review_replaced_on_its_branch_is_not_offered(self):
        repo = repo_key(self.repo)
        old = db.add_review(repo, "origin", "main", "b", "c1", "x", self.HEAD)
        self.assertEqual(team.claim_review(repo, self.ONE), old)
        new = db.add_review(repo, "origin", "main", "b", "c2", "x", self.HEAD)
        other = db.add_review(repo, "origin", "side", "b", "c3", "x", self.HEAD)
        self.assertEqual([team.claim_review(repo, name) for name in (self.ONE, self.TWO, "codex-0002")], [new, other, None])

    def test_printed_file_paths_survive_a_space(self):
        with mock.patch.object(team, "draft", return_value=self.repo.parent / "a b" / "draft.md"):
            self.start("one")
            out = self.take_and_prepare(self.ONE, 1)
        self.assertEqual(out.count(f'"{(self.repo.parent / "a b").as_posix()}/draft.md"'), 4)

    def test_lead_stops_after_pr_create(self):
        goal = self.start()
        out = self.ok(self.HEAD, "status")
        self.assertIn("open a PR, stop there", out)
        self.assertIn("Don't chain merge or `team finish`", out)
        self.git("-C", str(self.folder(f"goal-{goal}")), "commit", "-q", "--allow-empty", "--no-verify", "-m", "work")
        out = self.ok(self.HEAD, "finish", goal)
        self.assertIn("Open a PR from there, then stop", out)
        self.assertIn("Don't chain merge or `team finish`", out)

    def test_direct_worker_stops_and_low_context_stops_looping(self):
        self.write("../.agents/guard.toml", "review_loop = false\n")
        goal = self.start("one")
        out = self.ok(self.ONE, "take")
        self.assertIn("such as `/team-worker keep going`", out)
        self.ok(self.TWO, "status")
        folder = state_dir().parent / f"agent-events-{user()}"
        folder.mkdir(exist_ok=True)
        db.rows("UPDATE agents SET caller = 's1' WHERE name = ?", self.TWO)
        (folder / "opencode.s1.context").write_text("50", encoding="utf-8")
        db.add_review(self.repo.as_posix(), "origin", f"goal-{goal + 1}", "0" * 40, "1" * 40, "brief", self.HEAD)
        out = self.ok(self.TWO, "take")
        self.assertIn("After this review:\nTell the user the result, run `" + team.command(self.repo, "leave", "--as", self.TWO) + "`, and stop.", out)
        self.assertIn(f"instead of leaving, run `{team.command(self.repo, 'take', '--as', self.TWO)}`.", out)
        self.ok(self.HEAD, "free", 1)
        (folder / "opencode.s1.context").write_text("49", encoding="utf-8")
        out = self.ok(self.TWO, "take")
        self.assertIn("After this review:", out)
        self.assertEqual(db.rows("SELECT reviewer FROM reviews"), [{"reviewer": self.TWO}])
        db.rows("UPDATE reviews SET result = 'pass'")
        out = self.ok(self.TWO, "take")
        self.assertIn("Only 49% of your context is left. Stop here", out)
        self.assertEqual(db.rows("SELECT name FROM agents WHERE name = ?", self.TWO), [])
        self.assertEqual(self.states()[1], ("open", None))
        db.rows("UPDATE tasks SET state = 'claimed', worker = ?", self.TWO)
        self.assertIn("Task 1 of", self.ok(self.TWO, "take"))

    def wait_and_act(self, act):
        waiting = threading.Event()
        real_pause = team.pause

        def signal_pause(end, me, repo):
            waiting.set()
            real_pause(end, me, repo)

        def trigger():
            if not waiting.wait(5):
                raise AssertionError("status never entered pause")
            act()

        with mock.patch.object(team, "pause", side_effect=signal_pause), ThreadPoolExecutor(1) as pool:
            timer = pool.submit(trigger)
            began = time.monotonic()
            out = self.ok(self.HEAD, "status", "--wait", 30)
            elapsed = time.monotonic() - began
            timer.result()
        return out, elapsed

    def test_status_waits_for_an_open_review_and_wakes_on_answer(self):
        goal = self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.hand_in(self.ONE, 1)
        self.merge(goal, 1)
        self.ok(self.HEAD, "merged", 1)
        number = db.add_review(repo_key(self.repo), "origin", f"goal-{goal}", "b", "c1", "brief", self.HEAD)
        out = self.ok(self.HEAD, "status")
        self.assertIn("To wait for news", out)
        self.assertNotIn("No task is left", out)

        def answer():
            db.take_review(number, self.TWO)
            db.answer_review(number, self.TWO, "pass", None)

        out, elapsed = self.wait_and_act(answer)
        self.assertLess(elapsed, 10)
        self.assertNotIn("To wait for news", out)
        self.assertIn("No task is left", out)

    def test_status_waits_for_a_review_in_a_second_repo(self):
        other = self.repo.parent / "other"
        other.mkdir()
        self.git("-C", str(other), "init", "-q")
        self.git("-C", str(other), "config", "user.name", "Test")
        self.git("-C", str(other), "config", "user.email", "test@users.noreply.github.com")
        (other / "b.py").write_text("z = 1\n", encoding="utf-8")
        self.git("-C", str(other), "add", "-A")
        self.git("-C", str(other), "commit", "-q", "--no-verify", "-m", "init")
        goal = self.start()
        self.ok(self.HEAD, "tasks", goal, self.file([{"title": "other", "done_when": "ok", "repo": str(other)}]))
        self.ok(self.ONE, "take", repo=other)
        self.ok(self.HEAD, "free", 1, repo=other)
        db.rows("UPDATE tasks SET state = 'merged', worker = ?", self.ONE)
        number = db.add_review(repo_key(other), "origin", f"goal-{goal}", "b", "c1", "brief", self.HEAD)
        out = self.ok(self.HEAD, "status")
        self.assertIn("To wait for news", out)
        self.assertNotIn("No task is left", out)

        def answer():
            db.take_review(number, self.TWO)
            db.answer_review(number, self.TWO, "pass", None)

        out, elapsed = self.wait_and_act(answer)
        self.assertLess(elapsed, 10)
        self.assertNotIn("To wait for news", out)
        self.assertIn("No task is left", out)

    def test_status_ignores_a_replaced_review(self):
        goal = self.start()
        repo = repo_key(self.repo)
        db.add_review(repo, "origin", f"goal-{goal}", "b", "c1", "old", self.HEAD)
        new = db.add_review(repo, "origin", f"goal-{goal}", "b", "c2", "new", self.HEAD)
        db.take_review(new, self.TWO)
        db.answer_review(new, self.TWO, "pass", None)
        with mock.patch.object(team, "pause", side_effect=AssertionError("should not wait")):
            out = self.ok(self.HEAD, "status", "--wait", 30)
        self.assertNotIn("To wait for news", out)
        self.assertIn("No task is left", out)

