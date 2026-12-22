import contextlib
import io
import shutil
import subprocess
import sys

from agent_guard.core import db
from agent_guard.core.config import repo_key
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
