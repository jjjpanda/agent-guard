import contextlib
import io
import shutil
import subprocess
import sys

from agent_guard.core import allow, db
from agent_guard.core.config import repo_key, store_dir
from agent_guard.core.event import Event
from agent_guard.core.guard import decide
from agent_guard.gate import files, main

from .helpers import IDENTITY, RepoCase

PASSING = f'test_command = "{sys.executable.replace(chr(92), "/")} -c pass"\n'
FAILING = PASSING.replace("-c pass", "-c 1/0")


class PushCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "-b", "main")
        self.trust()
        self.add_remote("origin")

    def trust(self, config=""):
        self.write("../.agents/guard.toml", f'trusted_repos = ["~/repo"]\n{config}')

    def add_remote(self, name):
        bare = self.repo.parent / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        self.git("remote", "add", name, str(bare))

    def send(self, remote="origin", branch="main"):
        self.git("push", "-q", "--no-verify", remote, branch)

    def save(self, rel, text):
        self.write(rel, text)
        self.commit()

    def gate(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main([*args, "--repo", str(self.repo)])
        return code, out.getvalue()

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def saved(self, remote="origin"):
        return db.saved_check(repo_key(self.repo), remote, self.head())


class PushGateTest(PushCase):
    def test_result_is_saved_for_the_commit(self):
        self.save(".agents/guard.toml", PASSING)
        code, out = self.gate("--push", "origin")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.saved(), ("pass", files.EMPTY))
        self.send()
        sent = self.head()
        self.assertIn("nothing to check", self.gate("--push", "origin")[1])
        self.save("a.py", "x = 1\n")
        self.assertEqual(self.saved(), ("", ""))
        self.gate("--push", "origin")
        self.assertEqual(self.saved(), ("pass", sent))

    def test_results_by_kind_of_tests(self):
        cases = [
            ({".agents/guard.toml": FAILING}, "fail"),
            ({".agents/guard.toml": 'test_command = "no-such-runner-xyz"\n'}, "fail"),
            ({".agents/guard.toml": 'test_command = ["no-such-runner-xyz", "git --version"]\n'}, "fail"),
            ({".agents/guard.toml": 'disable = ["tests"]\n' + FAILING}, "no_tests"),
            ({".agents/guard.toml": "", "CMakeLists.txt": "project(x)\n"}, "no_tests"),
            ({"CMakeLists.txt": "project(x)\nenable_testing()\n"}, "fail"),
            ({"CMakeLists.txt": "include(CTest)\n"}, "fail"),
        ]
        for tree, result in cases:
            for rel, text in tree.items():
                self.write(rel, text)
            self.commit()
            with self.subTest(tree):
                code, out = self.gate("--push", "origin")
                self.assertEqual((self.saved()[0], code), (result, int(result == "fail")), out)

    def test_refuses_dirty_tree_and_unknown_remote(self):
        self.save("a.py", "x = 1\n")
        self.assertIn("no remote named fork", self.gate("--push", "fork")[1])
        self.write("b.py", "y = 1\n")
        self.assertIn("not clean", self.gate("--push", "origin")[1])
        self.assertEqual(self.saved(), ("", ""))

    def test_comment_in_an_older_commit_is_caught(self):
        self.save("a.py", "x = 1\n")
        self.send()
        self.save("a.py", "x = 1\ny = 2  # new\n")
        self.save("b.py", "z = 1\n")
        code, out = self.gate("--push", "origin")
        self.assertEqual(code, 1)
        self.assertIn("a.py:2: comment is banned", out)

    def test_second_remote_checks_leaks_but_not_old_comments(self):
        self.add_remote("public")
        self.save("a.py", f"x = 1  # old\nmail = '{IDENTITY['email']}'\n")
        self.send()
        self.assertIn("nothing to check", self.gate("--push", "origin")[1])
        code, out = self.gate("--push", "public")
        self.assertEqual(code, 1)
        self.assertIn("a.py in commit", out)
        self.assertNotIn("comment is banned", out)

    def test_removed_leaks_are_caught(self):
        self.save("a.txt", "one\n")
        self.send()
        self.save("a.txt", f"one\n{IDENTITY['email']}\n")
        self.save("a.txt", "one\n")
        code, out = self.gate("--push", "origin")
        self.assertEqual(code, 1)
        self.assertIn("rewrite the unpushed commits", out)
        self.assertEqual(out.count("leaks "), 1)

    def test_leak_added_in_a_merge_then_removed_is_caught(self):
        self.save("a.txt", "one\n")
        self.send()
        self.git("checkout", "-q", "-b", "side")
        self.save("a.txt", "side\n")
        self.git("checkout", "-q", "main")
        self.save("a.txt", "main\n")
        subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "side"], capture_output=True)
        self.save("a.txt", f"{IDENTITY['email']}\n")
        self.assertEqual(len(self.git("log", "-1", "--format=%P").split()), 2)
        self.save("a.txt", "clean\n")
        self.assertIn("leaks", self.gate("--push", "origin")[1])

    def test_binary_leak_is_caught(self):
        (self.repo / "a.bin").write_bytes(b"\0" + IDENTITY["email"].encode())
        self.commit()
        self.assertIn("a.bin:1: leaks", self.gate("--push", "origin")[1])

    def test_merging_the_remote_flags_none_of_its_lines(self):
        self.save("a.py", "".join(f"v{i} = {i}\n" for i in range(9)))
        self.send()
        self.git("checkout", "-q", "-b", "topic")
        self.save("mine.py", "x = 1\n")
        self.git("checkout", "-q", "main")
        self.save("a.py", self.repo.joinpath("a.py").read_text() + "w = 1  # theirs\n")
        self.save("theirs.py", "# theirs\n")
        self.send()
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-verify", "-m", "m", "main")
        self.assertEqual(files.new_since(self.repo, files.starts(self.repo)), {"mine.py": None})
        code, out = self.gate("--push", "origin")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.saved()[1], self.git("merge-base", "topic~1", "main").strip())

    def test_worktree_saves_under_the_main_repo(self):
        self.save(".agents/guard.toml", PASSING)
        tree = self.repo.parent / "tree"
        self.git("worktree", "add", "-q", "-b", "topic", str(tree))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--push", "origin", "--repo", str(tree)]), 0)
        self.assertEqual(self.saved()[0], "pass")
        shutil.rmtree(tree)


class PushCheckTest(PushCase):
    def setUp(self):
        super().setUp()
        self.save("a.py", "x = 1\n")

    def push(self, command, cwd=None, app="claude"):
        return decide(Event("bash", command=command, cwd=str(cwd or self.repo), app=app))

    def kind(self, command, cwd=None):
        found = self.push(command, cwd)
        return "fix" if found.action == "deny" and found.fix else found.action

    def check(self):
        code, out = self.gate("--push", "origin")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.kind("git push origin HEAD"), "fix")
        key = (repo_key(self.repo), "origin", self.head())
        number = db.add_review(*key[:2], "main", db.saved_check(*key)[1], key[2], "goal", "claude-0001")
        db.take_review(number, "codex-7f3a")
        db.answer_review(number, "codex-7f3a", "pass", None)

    def test_block_names_the_command_and_a_new_commit_blocks_again(self):
        found = self.push("git push origin main")
        self.assertEqual((found.action, found.fix), ("deny", True))
        self.assertIn(f"commit {self.head()[:7]} has no passing checks. Run `", found.reason)
        self.assertIn(f'gate --push origin --repo "{self.repo.as_posix()}"`', found.reason)
        self.check()
        found = self.push("git push origin main")
        self.assertEqual(found.action, "ask")
        self.assertIn("push of 1 commit to origin/main. Tests: none in this project. Review 1 by codex-7f3a: pass, round 1. Force: no.", found.reason)
        self.assertIn("Force: yes.", self.push("git push -f origin HEAD").reason)
        self.assertIn("Ask the user to run the push.", self.push("git push", app="codex").reason)
        self.save("b.py", "y = 1\n")
        self.assertEqual(self.kind("git push"), "fix")

    def test_forms(self):
        self.check()
        self.git("branch", "topic")
        repo, parent = self.repo.as_posix(), self.repo.parent
        for command in ("git push", "git push origin", "git push -u origin main", "git push -u origin main 2>&1 | tail -3",
                        "git push --force-with-lease origin HEAD", "git push origin main && gh pr view", "time git push",
                        "timeout 60 git push origin main", "env X=1 git push origin main",
                        "timeout 60s git push origin main", "# don't wait (it's reviewed)\ngit push origin main # send it", "bash -c 'git push origin main'", "git push origin topic",
                        "git push origin --delete topic", "git push -d origin topic", "git push origin :topic",
                        "git subtree push --prefix=a origin b", "git push --dry-run --all",
                        "git push -uf origin main", "git push -fu origin main", "git push -qu origin main",
                        "git push -vu origin main", "git push --no-tags origin main", "git push -o ci.skip origin main",
                        "git push --push-option=ci.skip origin main", "git push --push-option ci.skip origin main",
                        "git push -- origin main", "git push origin main --"):
            self.assertEqual(self.kind(command), "ask", command)
        self.assertIn("Force: yes.", self.push("git push -uf origin main").reason)
        for command in (f"git -C {repo} push origin main", f"cd {repo} && git push", f"cd {repo}; git push origin main"):
            self.assertEqual(self.kind(command, parent), "ask", command)
        for command in ("git commit -m x && git push", "git commit -m 'a # b' && git push", 'git commit -m "a \\" # b" && git push',
                        "# note\ngit commit -m x && git push", "git commit -m 'don'\\''t (fix #12)' && git push","git add -A; git push origin main", "git push origin main topic",
                        "git push origin main; git push origin topic", "git push origin main:other", "git push --all origin",
                        "git push --tags", "git push origin +main", "git push --mirror", "git push origin nowhere",
                        "for b in main topic; do git push origin $b; done", "git push nowhere main",
                        "git push https://example.invalid/a.git main", "git push git@example.invalid:a.git main",
                        "git push ../origin.git main", "git --git-dir=.git push",
                        f"git --work-tree={repo} push origin main", f"git --work-tree={parent.as_posix()} push origin main"):
            self.assertEqual(self.kind(command), "fix", command)
        other = self.repo.parent / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.assertEqual(self.kind(f"git --work-tree={repo} push origin main", other), "fix")
        self.assertEqual(self.kind(f"git push origin main && cd {other.as_posix()} && git push origin main"), "fix")
        self.assertIn("git remote add", self.push("git push https://example.invalid/a.git main").reason)
        for command in ("git status", "echo 'git push'", "git commit -m 'git push later'", "git stash push"):
            self.assertEqual(self.kind(command), "pass", command)

    def test_settings_pick_the_remote_or_make_it_unclear(self):
        self.add_remote("fork")
        self.check()
        self.git("config", "branch.main.remote", "fork")
        self.assertIn("gate --push fork", self.push("git push").reason)
        self.git("config", "remote.pushDefault", "origin")
        self.assertEqual(self.kind("git push"), "ask")
        self.git("config", "--global", "remote.pushDefault", "fork")
        self.assertIn("origin/main", self.push("git push").reason)
        self.assertNotIn("\n", self.push("git push").reason)
        self.git("config", "--global", "--unset", "remote.pushDefault")
        self.git("config", "push.default", "matching")
        self.assertEqual((self.kind("git push"), self.kind("git push origin main")), ("fix", "ask"))
        self.git("config", "remote.origin.mirror", "true")
        self.assertEqual(self.kind("git push origin main"), "fix")

    def test_another_branch_needs_its_own_checks(self):
        self.check()
        self.git("checkout", "-q", "-b", "topic")
        self.save("b.py", "y = 1\n")
        self.git("checkout", "-q", "main")
        self.assertIn("Check out topic first.", self.push("git push origin topic").reason)

    def test_no_branch_checked_out(self):
        self.check()
        self.git("checkout", "-q", "--detach")
        for command in ("git push", "git push origin HEAD"):
            self.assertIn("no branch is checked out here", self.push(command).reason)
        self.assertEqual(self.kind("git push origin main"), "ask")

    def test_failed_checks_and_a_base_off_the_remote_are_refused(self):
        self.check()
        db.save_check(repo_key(self.repo), "origin", self.head(), self.head(), "pass")
        self.assertEqual(self.kind("git push"), "fix")
        db.save_check(repo_key(self.repo), "origin", self.head(), files.EMPTY, "fail")
        self.assertEqual(self.kind("git push"), "fix")

    def test_commit_already_on_the_remote_needs_no_checks(self):
        self.send()
        self.assertIn("Tests: already on the remote", self.push("git push").reason)
        self.assertIn("Nothing new to check.", self.push("git push", app="codex").reason)

    def test_tag_does_not_match_branch_name(self):
        self.send()
        self.save("b.py", "y = 1\n")
        self.git("tag", "-a", "main", "HEAD~1", "-m", "tag main")
        self.assertEqual(self.kind("git push origin main"), "fix")

    def test_tag_asks_once_its_commit_is_on_the_remote(self):
        self.send()
        self.git("tag", "-a", "v1", "-m", "v1")
        for command in ("git push origin v1", "git push origin refs/tags/v1"):
            self.assertIn("push of tag v1 to origin.", self.push(command).reason)
            self.assertEqual(self.kind(command), "ask")
        self.save("b.py", "y = 1\n")
        self.git("tag", "v2")
        self.assertIn("Push the branch that holds it first", self.push("git push origin v2").reason)
        for command in ("git push origin v2", "git push --tags", "git push nowhere v1", "git push origin v3"):
            self.assertEqual(self.kind(command), "fix", command)

    def test_untrusted_repo_asks_in_any_form(self):
        self.write("../.agents/guard.toml", "")
        for command in ("git push", "git commit -m x && git push", "git push --all"):
            self.assertEqual(self.kind(command), "ask", command)
        self.save(".agents/guard.toml", PASSING)
        gate = allow.guard_command("gate", "--push", "origin")
        self.assertEqual(self.kind(gate), "ask")
        self.trust()
        self.assertEqual(self.kind(gate), "allow")

    def test_broken_database_blocks_with_try_again(self):
        self.check()
        (store_dir() / "agent-guard.db").write_text("not a database " * 100, encoding="utf-8")
        self.assertIn("Try again.", self.push("git push").reason)

    def test_other_blocks_win_over_fix_it_yourself(self):
        self.trust('deny = ["git push *"]\n')
        found = self.push("git push origin main")
        self.assertEqual((found.action, found.fix), ("deny", False))

    def test_linked_worktree_uses_the_main_repos_trust_and_checks(self):
        self.check()
        tree = self.repo.parent / "tree"
        self.git("worktree", "add", "-q", "-b", "topic", str(tree))
        self.assertEqual(self.kind("git push origin topic", tree), "ask")
        shutil.rmtree(tree)
