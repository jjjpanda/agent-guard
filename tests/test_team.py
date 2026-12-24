import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agent_guard import team
from agent_guard.adapters import antigravity, claude, codex, opencode
from agent_guard.core import db, prose
from agent_guard.core.allow import guard_command
from agent_guard.core.config import draft, repo_key
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase

ROOT = Path(__file__).resolve().parents[1]
KILLED = """
import sys, time
sys.path.insert(0, sys.argv[1])
from agent_guard import team
team.hand_over = lambda *args: print("claimed", flush=True) or time.sleep(60)
team.main(sys.argv[2:])
"""
RACE = """
import sys
sys.path.insert(0, sys.argv[1])
from agent_guard import team
while task := team.claim(*sys.argv[2:]):
    print(task["id"])
    team.change(task, state="done")
"""


class TeamCase(RepoCase):
    def verdicts(self, command, cwd=""):
        cwd = str(cwd or self.repo)
        shell = {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}}
        found = {app.__name__.rsplit(".", 1)[1]: app.handle(shell).get("hookSpecificOutput", {}).get("permissionDecision", "pass")
                 for app in (claude, codex)}
        out = antigravity.handle({"hookEventName": "PreToolUse", "conversationId": "s1", "cwd": cwd,
                                  "toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
        found["antigravity"] = "pass" if out == antigravity.NEUTRAL else out["decision"].removeprefix("force_")
        out = opencode.handle({"event": "pre", "session": "s1", "cwd": cwd, "tool": "shell", "args": {"command": command}})
        return found | {"opencode": out["decision"].removeprefix("force_")}

    def every(self, action):
        return dict.fromkeys(("claude", "antigravity", "opencode"), action) | {"codex": {"ask": "deny", "allow": "pass"}.get(action, action)}


class FullPathTest(TeamCase):
    def test_allow_rules_see_past_a_named_folder(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git add *"]\ndeny = ["git -C * fetch"]\n')
        folder = self.repo.as_posix()
        cases = {f"git -C {folder} status": "allow", f'git -C "{folder}" status -s && git -C sub add a.py': "allow",
                 "git -C a -C b status": "allow", f"git -C {folder} -c core.fsmonitor=x status": "pass",
                 f"git -C {folder} log": "pass", f"git -C {folder} push": "ask", f"git -C {folder} clean -fd": "ask",
                 "git -C a fetch": "deny", "git -C": "pass", "git -C a": "pass"}
        self.assertEqual({c: self.verdicts(c) for c in cases}, {c: self.every(action) for c, action in cases.items()})

    def test_a_trusted_repo_can_allow_it_too(self):
        self.write(".agents/guard.toml", 'allow = ["git status *"]\n')
        self.assertEqual(self.verdicts("git -C sub status"), self.every("pass"))
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(self.verdicts("git -C sub status"), self.every("allow"))

    def test_a_named_folder_is_judged_like_running_there(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git diff *", "git log *", "git add *"]\n')
        self.write(".agents/guard.toml", 'firewall = ["data", "deep/sealed"]\nprotected = ["plan.txt"]\n')
        for rel in ("data/x.csv", "deep/sealed/x.csv", "sub/data/x.csv", "a.py", "plan.txt"):
            self.write(rel, "x")
        away = self.repo.parent / "away"
        (away / "data").mkdir(parents=True)
        cases = {"diff -- data": "deny", "diff -- data/x.csv": "deny", "diff -- deep": "ask", "diff -- .env": "ask", "diff -- a.py": "allow",
                 "status": "allow", "checkout -- plan.txt": "ask", "log | head data": "deny"}
        for rest, action in cases.items():
            self.assertEqual(self.verdicts(f"git {rest}"), self.every(action), rest)
            if "|" not in rest:
                for cwd in (away, self.repo / "sub"):
                    self.assertEqual(self.verdicts(f"git -C {self.repo.as_posix()} {rest}", cwd), self.every(action), (rest, cwd))
        self.assertEqual(self.verdicts("git -C ../repo -C deep diff -- sealed", away), self.every("deny"))
        self.assertEqual(self.verdicts("git -C ../repo/sub diff -- ../data", away), self.every("deny"))
        self.assertEqual(self.verdicts(f"git -C {self.repo.as_posix()}/data status", away), self.every("deny"))
        self.assertEqual(self.verdicts(f"git -C {away.as_posix()} diff -- data"), self.every("allow"))
        for command in ("log > data/x", "log | head data", "apply < data/x.csv"):
            self.assertEqual(self.verdicts(f"git -C {away.as_posix()} {command}"), self.every("deny"), command)


class UndoTest(TeamCase):
    UNDO = ("git {}reset --hard", "git {}reset --hard HEAD~1", "git {}restore a.py", "git {}restore --staged .",
            "git {}checkout -- a.py", "git {}checkout HEAD -- a.py", "git {}clean -fdx", "git {}checkout .",
            "git {}checkout -f", "git {}switch -f task-1")

    def setUp(self):
        super().setUp()
        self.write("a.py", "x = 1\n")
        self.write("AGENTS.md", "x\n")
        self.commit()
        self.task = self.repo / ".worktrees" / "task-1"
        self.git("worktree", "add", "-q", "-b", "task-1", str(self.task))

    def check(self, commands, action, cwd=""):
        self.assertEqual({c: self.verdicts(c, cwd) for c in commands}, dict.fromkeys(commands, self.every(action)))

    def test_undoing_work_in_a_task_folder_does_not_ask(self):
        there = f"-C {self.task.as_posix()} "
        self.check([c.format(there) for c in self.UNDO], "pass")
        self.check([c.format("") for c in self.UNDO[:2]], "pass", self.task)
        (self.task / "sub").mkdir()
        self.check([f"cd {self.task.as_posix()} && git reset --hard", f'cd "{self.task / "sub"}"; git clean -fd',
                    "git -C .worktrees/task-1 restore a.py && git -C .worktrees/task-1 status"], "pass")

    def test_undoing_work_elsewhere_still_asks(self):
        self.check([c.format("") for c in self.UNDO], "ask")
        self.check(["git -C ../.. reset --hard", "git -C $MAIN reset --hard", "cd $MAIN && git clean -fd", "cd && git clean -fd",
                    "cd - && git clean -fd", "cd ../.. && git reset --hard", "git --work-tree=../.. reset --hard",
                    "git -c core.worktree=../.. clean -fd"], "ask", self.task)
        self.check(["(cd .worktrees/task-1 && ls); git reset --hard", "cd .worktrees/task-1 && ls; cd ../..; git reset --hard",
                    "git reset --hard && cd .worktrees/task-1 && git status",
                    "git -C .worktrees/task-1 clean -fd && git clean -fd", "git -C .worktrees/task-9 clean -fd"], "ask")

    def test_only_a_real_task_worktree_counts(self):
        self.git("worktree", "add", "-q", "-b", "other", str(self.repo / ".worktrees" / "other"))
        self.git("worktree", "add", "-q", "-b", "task-2", str(self.repo.parent / "task-2"))
        plain, forged = self.repo / ".worktrees" / "task-3", self.repo / ".worktrees" / "task-4"
        plain.mkdir()
        forged.mkdir()
        (forged / ".git").write_text((self.task / ".git").read_text(encoding="utf-8"), encoding="utf-8")
        nested = self.task / "nested"
        self.git("init", "-q", str(nested))
        for folder in (self.repo / ".worktrees" / "other", self.repo.parent / "task-2", plain, forged, nested):
            self.check([f"git -C {folder.as_posix()} reset --hard"], "ask")

    def test_other_rules_still_hold_in_a_task_folder(self):
        self.check(["rm a.py", "git push", "git branch -D x", "git clean -fd && rm a.py", "git checkout -- .env",
                    "git restore AGENTS.md", "git stash drop"], "ask", self.task)
        self.write("../.agents/guard.toml", 'ask = ["git switch *"]\n')
        self.check(["git switch task-1"], "ask", self.task)
        self.write("../.agents/guard.toml", 'deny = ["git clean *"]\n')
        self.check(["git clean -fd"], "deny", self.task)


class CommandCase(TeamCase):
    HEAD, ONE, TWO = "claude-0001", "codex-0001", "opencode-0001"

    def setUp(self):
        super().setUp()
        self.write("a.py", "x = 1\n")
        self.commit()
        self.enterContext(mock.patch.object(team, "POLL", 0.05))
        self.score = self.enterContext(mock.patch.object(prose, "score", return_value={"passed": True}))

    def file(self, text, name="draft-claude-0001.md"):
        draft().parent.mkdir(parents=True, exist_ok=True)
        path = draft().parent / name
        path.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")
        return path

    def call(self, name, *args, repo=None):
        out, err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8"), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = team.main([*map(str, args), *(["--as", name] if name else []), "--repo", str(repo or self.repo)])
        out.seek(0)
        return code, out.read() + err.getvalue()

    def ok(self, name, *args, **more):
        code, out = self.call(name, *args, **more)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, name, *args, **more):
        code, out = self.call(name, *args, **more)
        self.assertEqual(code, 1, out)
        return out

    def start(self, *titles):
        self.ok(self.HEAD, "goal", self.file("Ship it\nAll parts work"))
        goal = db.rows("SELECT max(id) AS id FROM goals")[0]["id"]
        if titles:
            self.ok(self.HEAD, "tasks", goal, self.file([{"title": t, "done_when": f"{t} works"} for t in titles]))
        return goal

    def folder(self, name):
        return self.repo / ".worktrees" / name

    def take_and_prepare(self, name, number):
        self.ok(name, "take")
        return self.ok(name, "folder", number)

    def work(self, name, number, text="y = 1\n"):
        folder = self.folder(f"task-{number}")
        (folder / f"t{number}.py").write_text(text, encoding="utf-8")
        self.git("-C", str(folder), "add", "-A")
        self.git("-C", str(folder), "commit", "-q", "--no-verify", "-m", "work")

    def hand_in(self, name, number):
        self.work(name, number)
        return self.ok(name, "done", number, self.file("Did it → fine"))

    def merge(self, goal, number):
        self.git("-C", str(self.folder(f"goal-{goal}")), "merge", "-q", "--no-edit", f"task-{number}")

    def states(self):
        return {row["id"]: (row["state"], row["worker"]) for row in db.rows("SELECT id, state, worker FROM tasks")}


class TeamTest(CommandCase):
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
        self.assertIn("Task 1 is handed in. Stop here.", out)
        self.assertNotIn("team take", out)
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
        self.assertIn("do this one task yourself with that line", out)
        self.assertIn("stop, and ask the user for a new chat. Don't take another task.", out)
        self.assertIn("check that the task is handed in or handed back", out)
        self.assertIn(team.command(self.repo, "status", "--as", self.ONE), out)
        self.assertIn(f"Only then take the next task: `{team.command(self.repo, 'take', '--as', self.ONE)}`", out)
        self.assertNotIn("one works", out)
        self.assertEqual(self.ok(self.ONE, "take"), out)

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

    def test_a_task_handed_back_waits_for_the_head(self):
        self.start("one")
        self.take_and_prepare(self.ONE, 1)
        self.work(self.ONE, 1)
        self.assertIn("still yours", self.ok(self.ONE, "note", 1, self.file("needs a key")))
        self.assertIn("Note: needs a key", self.ok(self.HEAD, "status"))
        out = self.ok(self.ONE, "back", 1, self.file("too big: a, then b"))
        self.assertIn("Task 1 is handed back. Stop here.", out)
        self.assertNotIn("team take", out)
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

    def names(self):
        return {row["name"] for row in db.rows("SELECT name FROM agents")}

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
        db.rows("UPDATE agents SET last_seen = datetime('now', '-23 hours')")
        self.ok(self.TWO, "status")
        self.assertEqual(self.names(), everyone)
        db.rows("UPDATE agents SET last_seen = datetime('now', '-25 hours')")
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

    def test_a_dead_head_is_replaced(self):
        goal = self.start("one")
        self.ok("", "head", goal, self.TWO)
        self.assertIn("is the head of goal 1", self.refused(self.HEAD, "stop", goal))
        self.ok(self.TWO, "stop", goal)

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
        with mock.patch.object(team, "bounded", return_value=3):
            self.assertIn("failed with exit code 3", self.take_and_prepare("codex-0003", 3))
        self.assertEqual(self.states()[3], ("claimed", "codex-0003"))

    def test_waiting(self):
        self.assertIn("--wait 90 ", self.ok(self.ONE, "take"))
        self.assertIn("--wait 300 ", team.wait_command("r", self.ONE, "take", 180))
        self.assertIn("background", self.ok(self.TWO, "take"))
        goal = self.start()
        with ThreadPoolExecutor(1) as pool:
            timer = pool.submit(lambda: (time.sleep(0.4), db.rows("UPDATE goals SET state = 'stopped' WHERE id = ?", goal)))
            began = time.monotonic()
            out = self.ok(self.ONE, "take", "--wait", 30)
            self.assertIn("The goal has ended. Stop here", out)
            self.assertNotIn("--wait", out)
            self.assertLess(time.monotonic() - began, 10)
            timer.result()

    def test_a_worker_that_joins_before_the_head_keeps_waiting(self):
        for wait in (0, 1):
            out = self.ok(self.ONE, "take", "--wait", wait)
            self.assertIn("No goal is active here yet", out)
            self.assertIn("--wait 90 ", out)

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
            with ThreadPoolExecutor(1) as pool:
                began = time.monotonic()
                pool.submit(lambda act=act: (time.sleep(0.4), act()))
                self.ok(self.HEAD, "status", "--wait", 30)
                self.assertLess(time.monotonic() - began, 10)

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


class GuardedTeamTest(CommandCase):
    def test_team_commands_run_and_the_users_own_always_ask(self):
        guard = guard_command
        note = f'"{draft("codex-0001").as_posix()}"'
        cases = {guard("team", "take", "--as", "codex"): "allow", guard("team", "done", 1, note, "--as", "codex-0001", "--repo", '"C:/a b"'): "allow",
                 guard("team", "take", "--as", "codex", "--wait", 90): "allow", guard("team", "goal", "--as", "codex"): "allow", guard("team"): "pass",
                 guard("team", "start", 1): "ask", guard("team", "head", 1, "codex-0001"): "ask",
                 guard("team", "clear", "codex-0001", "--as", "user"): "ask", guard("team", "stop", 1, "--as=user"): "ask"}
        for extra in ("", '[syntax]\ngate = "yes"\n', 'disable = ["syntax", "ask"]\n'):
            self.write("../.agents/guard.toml", 'allow = ["python *"]\n' + extra)
            for command, action in cases.items():
                if extra.startswith("disable") and action != "ask":
                    continue
                self.assertEqual(self.verdicts(command), self.every(action), (extra, command))
        self.write("../.agents/guard.toml", '[syntax]\ngate = "no"\n')
        self.assertEqual(self.verdicts(guard("team", "start", 1)), self.every("deny"))

    def test_calls_to_the_users_board_ask(self):
        as_user = guard_command("team", "free", 1, "--as", "user")
        calls = ("curl -s http://localhost:47821/api", "curl 127.0.0.1:47821", "git status && curl http://LOCALHOST:47821/",
                 '$r = Invoke-RestMethod -Uri "http://localhost:47821/x"', "Test-NetConnection localhost -Port 47821",
                 "python -c \"import http.client\nhttp.client.HTTPConnection('localhost', 47821)\"",
                 "python - <<'EOF'\nurlopen('http://localhost:47821')\nEOF", 'echo "$(curl localhost:47821)"',
                 "curl localhost:47821 | grep x", f'echo "$({as_user})"', f"cd sub && {as_user}")
        safe = ("curl http://localhost:47822/api", "curl localhost:478210", "curl example.com:47821",
                "git commit -m 'Call localhost:47821'", 'git commit -m "Board\n\nIt\'s on localhost:47821; see $HOME"',
                "git commit -m \"$(cat <<'EOF'\nBoard; don't\nlocalhost:47821\nEOF\n)\" && python -m tests",
                "git commit -m @'\nBoard; don't\nlocalhost:47821\n'@", "rg localhost:47821 | head", "find . | xargs grep -n 127.0.0.1:47821",
                "# localhost:47821\nls", f'git commit -m "Free it\n{as_user}"', f"git commit -F - <<'EOF'\n{as_user}\nEOF",
                f"git log --grep='{as_user}'", f"rg '{as_user}'")
        for extra in ("", 'disable = ["syntax", "ask"]\n'):
            self.write("../.agents/guard.toml", 'allow = ["curl *"]\n' + extra)
            for command in calls:
                self.assertEqual(self.verdicts(command), self.every("ask"), command)
            for command in safe:
                self.assertFalse({"ask", "deny"} & set(self.verdicts(command).values()), command)

    def test_guard_calls_show_where_a_worker_is(self):
        self.start("one", "two")
        self.take_and_prepare(self.ONE, 1)
        folder = self.folder("task-1")

        def fresh():
            found = [row["fresh"] for row in db.rows("SELECT last_seen > '2001' AS fresh FROM tasks ORDER BY id")]
            db.rows("UPDATE tasks SET last_seen = '2000-01-01 00:00:00'")
            return found

        fresh()
        self.verdicts("git status")
        self.assertEqual(fresh(), [0, 0])
        for command, cwd in ((f"git -C {folder.as_posix()} status", ""), (f'type "{folder}\\a.py"', ""), ("git status", folder)):
            self.verdicts(command, cwd)
            self.assertEqual(fresh(), [1, 0], command)
        decide(Event("edit", path=str(folder / "a.py"), cwd=str(self.repo)))
        self.assertEqual(fresh(), [1, 0])

    def test_a_busy_database_is_skipped(self):
        self.start("one")
        with db.opened() as con:
            con.execute("BEGIN IMMEDIATE")
            began = time.monotonic()
            db.seen([Event("read", path=".worktrees/task-1/a.py")])
            self.assertLess(time.monotonic() - began, 2)
