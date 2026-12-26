import time

from agent_guard.core import db
from agent_guard.core.allow import guard_command
from agent_guard.core.config import draft
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .team_cases import CommandCase, TeamCase


class FullPathTest(TeamCase):
    def test_allow_rules_see_past_a_named_folder(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git add *"]\ndeny = ["git -C * fetch"]\n')
        folder = f'"{self.repo.as_posix()}"'
        cases = {f"git -C {folder} status": "allow", f'git -C {folder} status -s && git -C sub add a.py': "allow",
                 "git -C a -C b status": "allow", f"git -C {folder} -c core.fsmonitor=x status": "pass",
                 f"git -C {folder} log": "pass", f"git -C {folder} push": "ask", f"git -C {folder} clean -fd": "ask",
                 "git -C a fetch": "deny", "git -C": "pass", "git -C a": "pass"}
        self.assertEqual({c: self.verdicts(c) for c in cases}, {c: self.every(action) for c, action in cases.items()})

    def test_quoted_braces_in_temp_path(self):
        self.repo = self.repo.rename(self.repo.with_name("repo{branch}"))
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\n')
        for rest, action in (("status", "allow"), ("reset --hard", "ask")):
            command = f'git -C "{self.repo.as_posix()}" {rest}'
            self.assertEqual(self.verdicts(command), self.every(action), command)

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
                    self.assertEqual(self.verdicts(f'git -C "{self.repo.as_posix()}" {rest}', cwd), self.every(action), (rest, cwd))
        self.assertEqual(self.verdicts("git -C ../repo -C deep diff -- sealed", away), self.every("deny"))
        self.assertEqual(self.verdicts("git -C ../repo/sub diff -- ../data", away), self.every("deny"))
        self.assertEqual(self.verdicts(f'git -C "{self.repo.as_posix()}/data" status', away), self.every("deny"))
        self.assertEqual(self.verdicts(f'git -C "{away.as_posix()}" diff -- data'), self.every("allow"))
        for command in ("log > data/x", "log | head data", "apply < data/x.csv"):
            self.assertEqual(self.verdicts(f'git -C "{away.as_posix()}" {command}'), self.every("deny"), command)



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
        there = f'-C "{self.task.as_posix()}" '
        self.check([c.format(there) for c in self.UNDO], "pass")
        self.check([c.format("") for c in self.UNDO[:2]], "pass", self.task)
        (self.task / "sub").mkdir()
        self.check([f'cd "{self.task.as_posix()}" && git reset --hard', f'cd "{self.task / "sub"}"; git clean -fd',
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
            self.check([f'git -C "{folder.as_posix()}" reset --hard'], "ask")

    def test_other_rules_still_hold_in_a_task_folder(self):
        self.check(["rm a.py", "git push", "git branch -D x", "git clean -fd && rm a.py", "git checkout -- .env",
                    "git restore AGENTS.md", "git stash drop"], "ask", self.task)
        self.write("../.agents/guard.toml", 'ask = ["git switch *"]\n')
        self.check(["git switch task-1"], "ask", self.task)
        self.write("../.agents/guard.toml", 'deny = ["git clean *"]\n')
        self.check(["git clean -fd"], "deny", self.task)



class GuardedTeamTest(CommandCase):
    def test_team_commands_run_and_the_users_own_always_ask(self):
        guard = guard_command
        note = f'"{draft("codex-0001").as_posix()}"'
        cases = {guard("team", "take", "--as", "codex"): "allow", guard("team", "done", 1, note, "--as", "codex-0001", "--repo", '"C:/a b"'): "allow",
                 guard("team", "leave", "--as", "codex-0001"): "allow",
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
        calls = ("curl -s http://localhost:47821/api", '$r = Invoke-RestMethod -Uri "http://127.0.0.1:47821/x"',
                 "git status && python board.py localhost:47821", "echo hi; curl localhost:47821 | grep x")
        safe = ("curl http://localhost:47822/api", "git commit -m 'Call localhost:47821'", "grep -rn localhost:47821 . | head")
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
        for command, cwd in ((f'git -C "{folder.as_posix()}" status', ""), (f'type "{folder}\\a.py"', ""), ("git status", folder)):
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
