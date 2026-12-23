from agent_guard.adapters import antigravity, claude, codex, opencode

from .helpers import RepoCase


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
        self.write("../.agents/guard.toml", 'deny = ["git clean *"]\n')
        self.check(["git clean -fd"], "deny", self.task)
