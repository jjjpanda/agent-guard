import contextlib
import io
import re
import shutil
import subprocess

from agent_guard import review, team
from agent_guard.adapters import antigravity, claude, opencode
from agent_guard.core import db, mail
from agent_guard.core.config import repo_key
from agent_guard.core.event import Event

from .helpers import require_git_sh
from .team_cases import ROOT, CommandCase


class TeamTest(CommandCase):
    def test_status_shows_how_to_reopen_each_chat(self):
        self.start("one")
        self.assertIn(f"Reopen {self.HEAD}: no saved chat", self.ok(self.HEAD, "status"))
        start = self.repo.as_posix()
        for app, command in team.REOPEN.items():
            name = f"{app}-00aa"
            line = f'python "{(ROOT / "guard.py").as_posix()}" team status --as {name}'
            for chat, helper in (("helper", "h1"), ("first", ""), ("forked", ""), ("helper", "h1")):
                mail.learn(Event("bash", command=line, cwd=start, session_id=chat, app=app, agent_id=helper,
                                 chat="" if helper else chat, home=start))
            db.rows("UPDATE goals SET head = ?", name)
            self.assertIn(f"Reopen {name} from {start}: `{command} forked`", self.ok(name, "status"))
        self.ok(self.ONE, "take")
        self.assertIn(f"Reopen {self.ONE}: no saved chat", self.ok(name, "status"))

    def test_each_app_saves_only_its_own_chat(self):
        base = {"session_id": "s1", "cwd": "here"}
        for app in ("claude", "codex"):
            self.assertEqual(claude.to_event(base, app).chat, "s1")
            self.assertEqual(claude.to_event(base | {"agent_id": "h1"}, app).chat, "")
        payload = {"conversationId": "c1", "rootConversationId": "c1", "cwd": "here"}
        self.assertEqual(antigravity.to_event(payload).chat, "c1")
        self.assertEqual(antigravity.to_event(payload | {"rootConversationId": "c0"}).chat, "")
        self.assertEqual(opencode.to_event({"session": "s1"}).chat, "s1")
        self.assertEqual(opencode.to_event({"session": "s1", "agent_id": "h1"}).chat, "")

    def test_a_goal_from_start_to_end(self):
        goal = self.start("one", "two")
        out = self.ok("codex", "take")
        name = re.search(r"You are (codex-[0-9a-f]{4})", out)[1]
        self.assertIn("Task 1 of goal 1: one", out)
        self.assertIn(team.command(self.repo, "folder", 1, "--as", name), out)
        out = self.ok(name, "folder", 1)
        self.assertIn((self.folder("task-1")).as_posix(), out)
        self.assertEqual(self.git("status", "--porcelain"), "")
        out = self.hand_in(name, 1)
        self.assert_stops(out, "Task 1 is handed in.", name)
        self.assertIn("Did it → fine", self.ok(self.HEAD, "status"))
        self.assertIn("is not merged into goal-1", self.refused(self.HEAD, "merged", 1))
        self.assertTrue(self.folder("task-1").exists())
        self.merge(goal, 1)
        self.assertIn("Task 1 is merged", self.ok(self.HEAD, "merged", 1))
        self.assertFalse(self.folder("task-1").exists())
        self.assertNotIn("task-1", self.git("branch"))
        self.take_and_prepare(name, 2)
        self.assertTrue((self.folder("task-2") / "t1.py").exists())
        self.assertIn("task 2 is claimed", self.refused(self.HEAD, "finish", goal))
        self.hand_in(name, 2)
        self.merge(goal, 2)
        self.assertNotIn("finish", self.ok(self.HEAD, "status"))
        self.ok(self.HEAD, "merged", 2)
        out = self.ok(self.HEAD, "status", "--wait", 30)
        self.assertIn("finish <goal>", out)
        self.assertNotIn("--wait", out)
        self.assertIn("branch goal-1", self.ok(self.HEAD, "finish", goal))
        self.assertTrue(self.folder("goal-1").exists())
        self.git("merge", "-q", "goal-1")
        self.ok(self.HEAD, "finish", goal)
        self.assertFalse(self.folder("goal-1").exists())
        self.assertNotIn("goal-1", self.git("branch"))

    def assert_stops(self, out, start, name):
        self.assertIn(start, out)
        self.assertRegex(out, rf'run `[^`]*team leave --as {name} --repo [^`]*`, and stop\.')
        self.assertIn("such as `/team-worker keep going`", out)
        self.assertIn(f"run your last `team take` command with `--as {name}`.", out)

    def test_a_worker_keeps_one_task_and_gets_it_printed_again(self):
        self.start("one", "two")
        out = self.ok(self.ONE, "take")
        self.assertIn("Task 1 of goal 1: one", out)
        self.assertIn(team.command(self.repo, "folder", 1, "--as", self.ONE), out)
        self.assertEqual(self.ok(self.ONE, "take"), out)
        self.assertIn("You already hold task 1", self.ok(self.ONE, "take", 2))
        self.assertIn("Task 2 of", self.ok(self.TWO, "take", 2))
        self.assertEqual(self.states(), {1: ("claimed", self.ONE), 2: ("claimed", self.TWO)})
        self.assertIn("Task 1, claimed by codex-0001", self.ok("claude", "status"))

    def test_a_worker_passes_its_task_to_a_fresh_helper(self):
        self.start("one")
        out = self.ok(self.ONE, "take")
        self.assertIn("a shell that sees none of this chat", out)
        self.assertIn(f"Run `{team.command(self.repo, 'folder', 1, '--as', self.ONE)}` and do what it says.", out)
        self.assertIn("Do this task yourself", out)
        self.assertIn("Only as a last resort, with the user's approval", out)
        self.assertIn(team.command(self.repo, "leave", "--as", self.ONE), out)
        self.assertIn("run `" + team.command(self.repo, "leave", "--as", self.ONE) + "`, and stop.", out)
        self.assertIn("only if the user asked for that, such as `/team-worker keep going`", out)
        self.assertIn("check that the task is handed in or handed back", out)
        self.assertIn(team.command(self.repo, "status", "--as", self.ONE), out)
        self.assertIn(f"instead of leaving, run `{team.command(self.repo, 'take', '--as', self.ONE)}`.", out)
        self.assertNotIn("subagent-only", out)
        self.assertNotIn("one works", out)
        self.assertEqual(self.ok(self.ONE, "take"), out)

    def test_a_lead_waits_for_workers_before_asking_to_spawn(self):
        goal = self.start()
        out = self.ok(self.HEAD, "tasks", goal, self.file([{"title": "one", "done_when": "works"}]))
        self.assertIn("Wait for existing workers", out)
        self.assertIn("Only as a last resort, with the user's approval, start a sub-agent", out)

    def test_a_worker_leaves_without_affecting_other_workers(self):
        self.ok(self.ONE, "take")
        self.ok(self.TWO, "take")
        out = self.ok(self.ONE, "leave")
        self.assertIn("has left the worker queue", out)
        self.assertEqual([r["name"] for r in db.rows("SELECT name FROM agents")], [self.TWO])
        self.assertNotIn(self.ONE + ": ready", self.ok(self.HEAD, "status"))
        self.assertIn("has left", self.ok(self.ONE, "leave"))

    def test_leaving_releases_work_and_preserves_the_folder_and_history(self):
        self.start("one", "two")
        self.take_and_prepare(self.ONE, 1)
        self.ok(self.ONE, "note", 1, self.file("unfinished"))
        self.ok(self.TWO, "take")
        (self.folder("task-1") / "unsaved.py").write_text("x = 2\n", encoding="utf-8")
        out = self.ok(self.ONE, "leave")
        self.assertIn("Task 1 is open again", out)
        self.assertEqual(self.states(), {1: ("open", None), 2: ("claimed", self.TWO)})
        self.assertTrue((self.folder("task-1") / "unsaved.py").exists())
        task = team.one_task(1)
        self.assertEqual((task["past"], task["note"]), (self.ONE, "unfinished"))
        self.assertIn("isn't yours", self.refused(self.ONE, "done", 1, self.file("late")))

    def test_leaving_opens_only_unanswered_reviews(self):
        repo = repo_key(self.repo)
        open_review = db.add_review(repo, "origin", "main", "b", "c", "brief", self.HEAD)
        answered = db.add_review(repo, "origin", "side", "b", "d", "brief", self.HEAD)
        other = db.add_review(repo, "origin", "other", "b", "e", "brief", self.HEAD)
        for number, name in ((open_review, self.ONE), (answered, self.ONE), (other, self.TWO)):
            self.assertTrue(db.take_review(number, name))
        db.answer_review(answered, self.ONE, "pass", None)
        self.ok(self.ONE, "leave")
        self.assertIsNone(db.review(open_review)["reviewer"])
        self.assertEqual(db.review(answered)["reviewer"], self.ONE)
        self.assertEqual(db.review(other)["reviewer"], self.TWO)
        self.assertFalse(db.answer_review(open_review, self.ONE, "pass", None))
        self.assertTrue(db.take_review(open_review, "codex-0003"))
        self.assertTrue(db.answer_review(open_review, "codex-0003", "pass", None))
        self.assertEqual(db.review(open_review)["result"], "pass")

    def test_clearing_a_dead_worker_opens_its_review_here_only(self):
        self.start("one")
        here = db.add_review(repo_key(self.repo), "origin", "main", "b", "c", "brief", self.HEAD)
        done = db.add_review(repo_key(self.repo), "origin", "side", "b", "d", "brief", self.HEAD)
        elsewhere = db.add_review("C:/elsewhere", "origin", "main", "b", "e", "brief", self.HEAD)
        for number in (here, done, elsewhere):
            self.assertTrue(db.take_review(number, self.ONE))
        db.answer_review(done, self.ONE, "pass", None)
        self.assertIn(f"Review {here} is open again", self.ok(self.HEAD, "clear", self.ONE))
        self.assertEqual([db.review(number)["reviewer"] for number in (here, done, elsewhere)], [None, self.ONE, self.ONE])

    def test_clearing_a_plain_folder_worker_opens_its_review_in_any_repo_it_covers(self):
        self.start("one")
        self.ok(self.ONE, "take", repo=self.repo.parent)
        near = db.add_review(repo_key(self.repo.parent / "near"), "origin", "main", "b", "c", "brief", self.HEAD)
        self.assertTrue(db.take_review(near, self.ONE))
        self.assertIn(f"Review {near} is open again", self.ok(self.HEAD, "clear", self.ONE))
        self.assertIsNone(db.review(near)["reviewer"])

    def test_a_worker_can_leave_from_a_watch_folder(self):
        self.ok(self.ONE, "take", repo=self.repo.parent)
        self.ok(self.ONE, "leave", repo=self.repo.parent)
        self.assertEqual(db.rows("SELECT name FROM agents WHERE name = ?", self.ONE), [])

    def test_take_leaves_the_folder_and_branch_for_the_worker_to_make(self):
        self.start("one")
        self.ok(self.ONE, "take")
        self.assertFalse(self.folder("task-1").exists())
        self.assertNotIn("task-1", self.git("branch"))
        self.assertIn("isn't yours", self.refused(self.TWO, "folder", 1))
        self.assertFalse(self.folder("task-1").exists())
        self.assertNotIn("task-1", self.git("branch"))

    def test_only_the_head_runs_head_commands(self):
        goal = self.start("one")
        for args in (("tasks", goal, self.file([])), ("stop", goal), ("finish", goal), ("free", 1), ("clear", self.TWO)):
            self.assertIn("head of", self.refused(self.ONE, *args))

    def test_unsaved_work_is_kept(self):
        goal = self.start("one")
        self.take_and_prepare(self.ONE, 1)
        (self.folder("task-1") / "new.py").write_text("x", encoding="utf-8")
        self.assertIn("unsaved work", self.refused(self.ONE, "done", 1, self.file("x")))
        self.hand_in(self.ONE, 1)
        self.merge(goal, 1)
        (self.folder("task-1") / "late.py").write_text("x", encoding="utf-8")
        self.assertIn("Kept", self.ok(self.HEAD, "merged", 1))
        self.assertTrue((self.folder("task-1") / "late.py").exists())
        (self.folder("task-1") / "late.py").unlink()
        self.assertNotIn("Kept", self.ok(self.HEAD, "merged", 1))
        self.assertFalse(self.folder("task-1").exists())

    def test_a_folder_with_a_submodule_is_dropped_unless_work_would_be_lost(self):
        require_git_sh()
        library = self.repo.parent / "library"
        shutil.copytree(self.repo, library)
        self.git("config", "--global", "protocol.file.allow", "always")
        self.git("submodule", "--quiet", "add", library.as_posix(), "library")
        self.commit()
        goal = self.start("one")
        self.take_and_prepare(self.ONE, 1)
        task = self.folder("task-1")
        self.git("-C", str(task), "submodule", "--quiet", "update", "--init")
        self.hand_in(self.ONE, 1)
        self.merge(goal, 1)
        inside = ("-C", str(task / "library"))

        def kept():
            self.assertIn("Kept", self.ok(self.HEAD, "merged", 1))
            self.assertTrue((task / "library" / "a.py").exists())

        for late in (task / "late.py", task / "library" / "late.py"):
            late.write_text("x", encoding="utf-8")
            kept()
            late.unlink()
        (task / "library" / "a.py").write_text("x = 2\n", encoding="utf-8")
        self.git(*inside, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "stash", "-q")
        self.assertEqual(self.git("-C", str(task), "status", "--porcelain"), "")
        kept()
        self.git(*inside, "stash", "drop", "-q")
        self.assertNotIn("Kept", self.ok(self.HEAD, "merged", 1))
        self.assertFalse(task.exists())
        self.assertEqual(self.git("branch", "--list", "task-1"), "")

    def test_a_task_handed_back_waits_for_the_head(self):
        self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.work(self.ONE, 1)
        self.assertIn("still yours", self.ok(self.ONE, "note", 1, self.file("needs a key")))
        self.assertIn("Note: needs a key", self.ok(self.HEAD, "status"))
        out = self.ok(self.ONE, "back", 1, self.file("too big: a, then b"))
        self.assert_stops(out, "Task 1 is handed back.", self.ONE)
        for name in (self.ONE, self.TWO):
            self.assertIn("Nothing to take yet", self.ok(name, "take"))
        self.assertIn("It is back", self.refused(self.TWO, "take", 1))
        self.ok(self.HEAD, "free", 1)
        out = self.take_and_prepare(self.TWO, 1)
        self.assertIn("too big: a, then b", out)
        self.assertIn("merge --no-edit goal-1", out)
        self.assertTrue((self.folder("task-1") / "t1.py").exists())
        self.ok(self.TWO, "back", 1, self.file("still too big"))
        self.ok(self.HEAD, "split", 1, self.file([{"title": "a", "done_when": "a"}, {"title": "b", "done_when": "b"}]))
        self.assertEqual({n: s for n, (s, _) in self.states().items()}, {1: "split", 2: "open", 3: "open"})

    def test_a_dead_worker_is_cleared_and_its_late_result_refused(self):
        self.start("one")
        self.take_and_prepare(self.ONE, 1)
        db.rows("UPDATE tasks SET last_seen = datetime('now', '-3 hours'), changed_at = datetime('now', '-3 hours')")
        db.rows("UPDATE agents SET last_seen = datetime('now', '-3 hours')")
        self.assertIn("Quiet for 3 h", self.ok(self.HEAD, "status"))
        self.assertIn("Task 1 is open again", self.ok(self.HEAD, "clear", self.ONE))
        self.work(self.ONE, 1)
        self.assertIn("isn't yours any more", self.refused(self.ONE, "done", 1, self.file("x")))
        self.assertIn("Task 1 of", self.ok(self.TWO, "take"))
        self.assertIn("isn't yours any more", self.refused(self.ONE, "done", 1, self.file("x")))

    def test_old_names_without_work_go_when_an_agent_signs_in(self):
        goal = self.start("one")
        self.ok(self.ONE, "take")
        reviewer, author, gone, replaced = "codex-000a", "codex-000b", "codex-000c", "codex-000d"
        repo = repo_key(self.repo)
        for name in (self.TWO, reviewer, author, gone, replaced):
            self.ok(name, "status")
        db.add_review(repo, "origin", "side", "b", "c0", "x", replaced)
        db.take_review(db.add_review(repo, "origin", "side", "b", "c1", "x", author), reviewer)
        db.add_review(repo, "origin", "old", "b", "c2", "x", gone)
        db.rows("UPDATE reviews SET reviewer = ?, result = 'pass' WHERE author = ?", self.TWO, gone)
        everyone = {self.HEAD, self.ONE, self.TWO, reviewer, author, gone, replaced}
        db.rows("UPDATE agents SET last_seen = datetime('now', '-119 minutes')")
        self.assertIn(f"{gone}: ready", self.ok(self.TWO, "status"))
        self.assertEqual(self.names(), everyone)
        db.rows("UPDATE agents SET last_seen = datetime('now', '-121 minutes')")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            team.show(repo, self.TWO)
        self.assertNotIn(f"{gone}: ready", out.getvalue())
        self.assertEqual(self.names(), everyone)
        self.ok(self.TWO, "status")
        self.assertEqual(self.names(), everyone - {gone, replaced})
        db.rows("UPDATE goals SET state = 'done' WHERE id = ?", goal)
        db.rows("UPDATE tasks SET state = 'done'")
        self.ok(gone, "status")
        self.assertEqual(self.names(), {self.TWO, reviewer, author, gone})

    def test_the_user_runs_the_heads_commands_on_any_goal(self):
        goal = self.start("one")
        out = self.ok("user", "tasks", goal, self.file([{"title": "two", "done_when": "works"}]))
        self.assertIn("Added task 2", out)
        self.assertNotIn("--as user", out)
        self.ok(self.ONE, "take")
        self.assertEqual(self.ok("user", "free", 1), "Task 1 is open again. The next worker gets its folder as it is.\n")
        self.ok(self.ONE, "take")
        self.assertIn("still has work", self.refused("user", "finish", goal))
        self.assertEqual(self.ok("user", "clear", self.ONE), f"Task 1 is open again.\n{self.ONE} is cleared.\n")
        self.assertIn("no agent", self.refused("user", "clear", self.ONE))
        self.ok("user", "stop", goal)
        self.git("-C", str(self.folder("goal-1")), "commit", "-q", "--allow-empty", "--no-verify", "-m", "work")
        self.assertIn(team.command(self.repo, "finish", goal, "--as", "user"), self.ok("user", "finish", goal))
        self.ok(self.TWO, "status")
        self.assertIn("is cleared", self.ok("user", "clear", self.TWO))
        self.assertEqual(self.names(), {self.HEAD})

    def test_the_user_name_is_refused_elsewhere(self):
        values = {"goal": "1", "task": "1", "agent": self.ONE, "file": "x"}
        for name in team.COMMANDS.keys() - team.AS_USER:
            inputs = [values[key] for key in team.COMMANDS[name][1:] if key in values]
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                team.parse([name, *inputs, "--as", "user"])

    def test_flag_abbreviations_are_refused(self):
        from agent_guard import feedback, message
        cases = (
            (team.parse, ["clear", self.ONE, "--a", "user"]),
            (team.parse, ["status", "--a", self.ONE]),
            (review.parse, ["show", "1", "--r", "."]),
            (message.parse, ["send", "--a", self.ONE]),
            (feedback.parse, ["add", "--a", self.ONE]),
        )
        for parse, argv in cases:
            with self.assertRaises(SystemExit, msg=str(argv)), contextlib.redirect_stderr(io.StringIO()):
                parse(argv)

    def test_split_is_atomic_when_task_changes(self):
        self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.ok(self.ONE, "back", 1, self.file("too big"))
        real_used = team.used

        def change_first(*args, **kwargs):
            db.rows("UPDATE tasks SET state = 'open', worker = NULL WHERE id = 1")
            return real_used(*args, **kwargs)

        from unittest import mock
        with mock.patch.object(team, "used", side_effect=change_first):
            self.assertIn("just changed", self.refused(self.HEAD, "split", 1, self.file([{"title": "a", "done_when": "a"}])))
        self.assertEqual(self.states(), {1: ("open", None)})

    def test_finish_when_goal_folder_is_gone(self):
        goal = self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.hand_in(self.ONE, 1)
        self.merge(goal, 1)
        self.ok(self.HEAD, "merged", 1)
        shutil.rmtree(self.folder(f"goal-{goal}"))
        out = self.ok(self.HEAD, "finish", goal)
        self.assertIn("Its work is on branch goal-1.", out)
        self.assertNotIn(", in ", out.splitlines()[1])
        self.assertNotIn("cannot change to", out)
        self.git("merge", "-q", "goal-1")
        out = self.ok(self.HEAD, "finish", goal)
        self.assertEqual(out, "Goal 1 is done.\n")
        self.assertNotIn("goal-1", self.git("branch"))

    def test_a_dead_head_is_replaced(self):
        goal = self.start("one")
        self.ok("", "head", goal, self.TWO)
        self.assertIn("is the head of goal 1", self.refused(self.HEAD, "stop", goal))
        self.ok(self.TWO, "stop", goal)

    def test_a_lead_hands_off_and_the_user_assigns_its_replacement(self):
        goal = self.start("one", "two")
        self.take_and_prepare(self.ONE, 1)
        folder = self.folder("goal-1")
        file = self.file("Merge task 1 after review.\nThen finish task 2.")
        out = self.ok(self.HEAD, "handoff", goal, file)
        self.assertIn("Needs lead", out)
        self.assertFalse(file.exists())
        found = team.one_goal(goal, repo_key(self.repo))
        self.assertEqual((found["head"], found["state"]), ("", "active"))
        self.assertTrue(folder.exists())
        self.assertEqual(self.states(), {1: ("claimed", self.ONE), 2: ("open", None)})
        out = self.ok(self.TWO, "status")
        self.assertIn("Needs lead", out)
        self.assertIn("Handoff: Merge task 1 after review.\nThen finish task 2.", out)
        self.assertIn("head of", self.refused(self.HEAD, "stop", goal))
        self.hand_in(self.ONE, 1)
        self.ok("", "head", goal, self.TWO)
        out = self.ok(self.TWO, "status")
        self.assertIn(f"head {self.TWO}", out)
        self.assertNotIn("Needs lead", out)
        self.assertIn("Merge task 1 after review.", out)
        self.ok(self.TWO, "stop", goal)

    def test_handoff_requires_the_lead_and_a_valid_note(self):
        goal = self.start()
        file = self.file("Next steps")
        self.assertIn("head of", self.refused(self.ONE, "handoff", goal, file))
        self.assertTrue(file.exists())
        self.assertIn("empty", self.refused(self.HEAD, "handoff", goal, self.file("")))
        self.assertEqual(team.one_goal(goal, repo_key(self.repo))["head"], self.HEAD)
        self.ok(self.HEAD, "finish", goal)
        self.assertIn("is done", self.refused(self.HEAD, "handoff", goal, self.file("Too late")))

    def test_handoff_notes_belong_to_each_goal_and_can_be_replaced(self):
        first = self.start()
        second = self.start()
        self.ok(self.HEAD, "handoff", first, self.file("First goal only"))
        self.assertIsNone(team.one_goal(second, repo_key(self.repo))["handoff"])
        self.ok("", "head", first, self.TWO)
        self.ok(self.TWO, "handoff", first, self.file("Updated next steps"))
        self.assertEqual(team.one_goal(first, repo_key(self.repo))["handoff"], "Updated next steps")

    def test_a_stopped_goal_only_takes_results(self):
        goal = self.start("one", "two")
        self.take_and_prepare(self.ONE, 1)
        self.ok(self.HEAD, "stop", goal)
        self.assertIn("No goal is active here", self.ok(self.TWO, "take"))
        self.assertIn("its goal is stopped", self.refused(self.TWO, "take", 2))
        self.hand_in(self.ONE, 1)
        self.ok("", "start", goal)
        self.assertIn("Task 2 of", self.ok(self.TWO, "take"))

    def test_other_repos_are_left_alone(self):
        self.start("one")
        other = self.repo.parent / "other"
        shutil.copytree(self.repo, other, ignore=shutil.ignore_patterns(".worktrees", "worktrees"))
        self.assertIn("No goal is active here", self.ok(self.ONE, "take", repo=other))
        self.assertIn("in " + self.repo.as_posix(), self.refused(self.ONE, "take", 1, repo=other))
        self.assertIn("no goal 1 in", self.refused(self.HEAD, "stop", 1, repo=other))
        self.assertIn("Task 1 of", self.ok(self.ONE, "take", repo=self.folder("goal-1")))
        self.ok(self.HEAD, "goal", self.file("Other goal\nAll good"), repo=other)
        out = self.ok(self.HEAD, "status", repo=other)
        self.assertIn("finish <goal>", out)
        self.assertNotIn("--wait", out)
        db.rows("UPDATE tasks SET state = 'done' WHERE id = 1")
        self.assertIn("finish <goal>", self.ok(self.HEAD, "status", repo=other))
        other_out = io.StringIO()
        with contextlib.redirect_stdout(other_out):
            team.tell_head(repo_key(other), self.HEAD)
        self.assertNotIn("task 1 was handed", other_out.getvalue())
        self.assertEqual(team.news(repo_key(other), self.HEAD), {})
        self.assertIn("no agent " + self.ONE, self.refused(self.HEAD, "clear", self.ONE, repo=other))
        self.assertIn(self.ONE, self.ok(self.HEAD, "status"))

    def test_a_worker_keeps_the_task_and_can_retry_a_failed_folder(self):
        self.start("one")
        self.ok(self.ONE, "take")
        self.folder("task-1").mkdir()
        blocker = self.folder("task-1") / "x"
        blocker.write_text("x", encoding="utf-8")
        out = self.refused(self.ONE, "folder", 1)
        self.assertIn("git worktree add failed", out)
        self.assertIn("still yours", out)
        self.assertIn(team.command(self.repo, "folder", 1, "--as", self.ONE), out)
        self.assertIn("team back 1", out)
        self.assertEqual(self.states(), {1: ("claimed", self.ONE)})
        blocker.unlink()
        self.assertIn("Branch: task-1", self.ok(self.ONE, "folder", 1))
        self.assertTrue((self.folder("task-1") / "a.py").exists())

    def test_a_merge_conflict_can_go_back_to_a_worker(self):
        goal = self.start("one", "two")
        for name, number in ((self.ONE, 1), (self.TWO, 2)):
            self.take_and_prepare(name, number)
            (self.folder(f"task-{number}") / "a.py").write_text(f"x = {name!r}\n", encoding="utf-8")
            self.hand_in(name, number)
        self.merge(goal, 1)
        with self.assertRaises(subprocess.CalledProcessError):
            self.merge(goal, 2)
        self.git("-C", str(self.folder("goal-1")), "merge", "--abort")
        self.ok(self.HEAD, "free", 2, self.file("clashes with task 1"))
        self.assertIn("clashes with task 1", self.take_and_prepare(self.TWO, 2))


    def test_done_keeps_the_task_when_added_lines_fail_the_file_checks(self):
        self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.work(self.ONE, 1, "home = '/home/zed-tester'\n")
        file = self.file("Did it")
        out = self.refused(self.ONE, "done", 1, file)
        self.assertIn("t1.py:1: leaks", out)
        self.assertIn("Task 1 is still yours", out)
        self.assertTrue(file.exists())
        self.assertEqual(self.states(), {1: ("claimed", self.ONE)})
        self.work(self.ONE, 1, "home = None\n")
        self.ok(self.ONE, "done", 1, file)
        self.assertEqual(self.states(), {1: ("done", self.ONE)})

    def test_done_checks_only_the_lines_the_task_added(self):
        goal = self.start("one")
        folder = self.folder(f"goal-{goal}")
        self.commit_in(folder, "old.py", "a = '/home/zed-tester'\nb = 1\n")
        self.take_and_prepare(self.ONE, 1)
        self.commit_in(folder, "old.py", "a = 1\nb = 1\n")
        self.work(self.ONE, 1)
        self.commit_in(self.folder("task-1"), "old.py", "a = '/home/zed-tester'\nb = 2\n")
        self.ok(self.ONE, "done", 1, self.file("Did it"))

    def test_done_leaves_the_tests_to_the_push_gate(self):
        self.write(".agents/guard.toml", 'test_command = "exit 1"\n')
        self.commit()
        self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.assertIn("handed in", self.hand_in(self.ONE, 1))

    def commit_in(self, folder, name, text):
        (folder / name).write_text(text, encoding="utf-8", newline="\n")
        self.git("-C", str(folder), "add", "-A")
        self.git("-C", str(folder), "commit", "-q", "--no-verify", "-m", "work")

    def other_repo(self):
        other = self.repo.parent / "other"
        shutil.copytree(self.repo, other, ignore=shutil.ignore_patterns(".worktrees"))
        return other

    def test_tasks_added_from_a_linked_worktree_use_the_main_folders(self):
        other, goal = self.other_repo(), self.start()
        linked, far = self.repo.parent / "linked", self.repo.parent / "far"
        self.git("worktree", "add", "-q", str(linked))
        self.git("-C", str(other), "worktree", "add", "-q", str(far))
        items = [{"title": t, "done_when": "works", **where}
                 for t, where in (("a", {}), ("b", {"repo": "."}), ("c", {"repo": str(far)}))]
        self.ok(self.HEAD, "tasks", goal, self.file(items), repo=linked)
        self.assertEqual([row["task_repo"] for row in db.rows("SELECT task_repo FROM tasks ORDER BY id")],
                         [None, None, repo_key(other)])
        self.assertTrue((other / ".worktrees" / f"goal-{goal}").exists())
        self.assertFalse((linked / ".worktrees").exists())
        self.assertFalse((far / ".worktrees").exists())

    def test_a_goal_reaches_its_task_repo_when_picking_reviewers(self):
        other, goal = self.other_repo(), self.start()
        self.ok(self.HEAD, "tasks", goal, self.file([{"title": "a", "done_when": "works", "repo": str(other)}]))
        self.ok(self.ONE, "take", repo=other)
        self.ok(self.ONE, "back", 1, self.file("too big"), repo=other)
        self.ok(self.ONE, "status", repo=other)
        self.ok(self.TWO, "status", repo=other)
        repo, branch = repo_key(other), f"goal-{goal}"
        ready = [row["name"] for row in db.rows(review.READY, repo, "claude", self.HEAD, branch)]
        self.assertEqual(ready, [self.TWO])
        number = db.add_review(repo, "origin", branch, "b", "c", "brief", self.HEAD)
        self.assertIsNone(team.claim_review(repo, self.ONE))
        self.assertEqual(team.claim_review(repo, self.TWO), number)
