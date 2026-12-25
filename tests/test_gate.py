import contextlib
import io
import os
import stat
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agent_guard import scanners
from agent_guard.core import verification
from agent_guard.core.config import GUARD_ROOT, enabled, load
from agent_guard.gate import files, main, tools
from agent_guard.gate.install import check_hooks, current, ensure_global, global_command, global_set, installed, launcher, launcher_text, python_on_path, sync_global, write_command

from .helpers import IDENTITY, RepoCase


class GateTest(RepoCase):
    def gate(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main([*args, "--repo", str(self.repo)])
        return code, out.getvalue()

    def test_sample_home_config_allows_new_repo_hooks(self):
        self.write("../.agents/guard.toml", (GUARD_ROOT / "guard.sample.toml").read_text(encoding="utf-8"))
        self.write("README.md", "Project\n")
        self.git("add", "README.md")
        code, out = self.gate("--git-hook", "--staged", "--run-tests")
        self.assertEqual(code, 0, out)

    def test_changed_ignores_legacy_comments(self):
        self.write("a.py", "# legacy\nx = 1\n")
        self.commit()
        self.write("a.py", "# legacy\nx = 2\n")
        self.assertEqual(self.gate("--changed")[0], 0)
        self.assertEqual(self.gate()[0], 1)

    def test_changed_flags_new_comment_ratchet_and_leak(self):
        self.write("a.py", "x = 1\n")
        self.commit()
        self.write("a.py", f"x = 1  # new\nbreakpoint()\ny = '{IDENTITY['email']}'\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        for needle in ("comment is banned", "debug leftover", "leaks"):
            self.assertIn(needle, out)

    def test_byte_order_mark_keeps_pragmas_and_lines(self):
        self.write("a.py", "\ufeffx = 1  # noqa\n")
        self.write("a.ps1", "\ufeff# requires -Version 5.1\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 0, out)
        self.write("a.py", "\ufeffx = 1\n# old\n")
        self.assertIn("a.py:2: ", self.gate("--changed")[1])

    def test_placement_flags_new_files_at_commit(self):
        self.write(".agents/guard.toml", 'placement = { ".md" = ["notes/**", "README.md"] }\n')
        self.write("src/old.md", "x\n")
        self.commit()
        self.write("src/old.md", "y\n")
        self.write("notes/a.md", "x\n")
        self.write("README.md", "x\n")
        self.git("add", "-A")
        self.assertEqual(self.gate("--staged")[0], 0)
        self.write("src/new.md", "x\n")
        self.assertEqual(self.gate("--changed")[0], 0)
        self.git("add", "-A")
        code, out = self.gate("--staged")
        self.assertEqual(code, 1)
        self.assertIn("src/new.md: outside the folders", out)

    def test_staged_paths_with_spaces_checked(self):
        self.write(".agents/guard.toml", 'leak_patterns = ["SECRETX"]\nplacement = { ".md" = ["docs/**"] }\n')
        self.commit()
        self.write("my notes.md", "SECRETX\n")
        self.git("add", "-A")
        code, out = self.gate("--staged")
        self.assertEqual(code, 1)
        self.assertIn("my notes.md:1: leaks", out)
        self.assertIn("my notes.md: outside the folders", out)

    def test_staged_rename_checks_placement(self):
        self.write(".agents/guard.toml", 'placement = { ".md" = ["docs/**"] }\n')
        self.write("docs/a.md", "x\n")
        self.commit()
        self.git("mv", "docs/a.md", "other.md")
        code, out = self.gate("--staged")
        self.assertEqual(code, 1)
        self.assertIn("other.md: outside the folders", out)

    def test_binary_files_scanned_for_leaks(self):
        self.write("data.bin", f"\0{IDENTITY['email']}\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("data.bin:1: leaks", out)
        self.write("data.bin", "\0clean\n")
        self.commit()
        self.write("data.bin", f"\0{IDENTITY['email']}\n")
        self.write("new.bin", f"\0{IDENTITY['email']}\n")
        self.assertIn("data.bin:1: leaks", self.gate("--changed")[1])
        self.git("add", "-A")
        out = self.gate("--staged")[1]
        self.assertIn("data.bin:1: leaks", out)
        self.assertIn("new.bin:1: leaks", out)

    def test_staged_empty_file_checks_placement(self):
        self.write(".agents/guard.toml", 'placement = { ".md" = ["docs/**"] }\n')
        self.commit()
        self.write("src/empty.md", "")
        self.git("add", "-A")
        self.assertIn("src/empty.md: outside the folders", self.gate("--staged")[1])

    def test_leak_kinds_and_pattern_file(self):
        self.write(".agents/guard.toml", 'leak_patterns_file = ".agents/leaks.txt"\nleak_patterns = ["SECRETX"]\n')
        self.write(".agents/leaks.txt", "TICKR\n")
        self.commit()
        for secret in ("/home/zed-tester/x", "C:\\Users\\zed-tester\\x", "TICKR", "SECRETX"):
            self.write("a.txt", f"see {secret}\n")
            code, out = self.gate("--changed")
            self.assertEqual(code, 1, secret)
            self.assertIn("a.txt:1: leaks", out, secret)

    def test_ratchet_ignores_strings(self):
        self.write("a.py", "MARKERS = ('TODO', 'debugger;')\n")
        self.assertEqual(self.gate("--changed")[0], 0)

    def test_length_ratchet_and_test_exemption(self):
        self.write(".agents/guard.toml", "max_file_lines = 3\n")
        self.write("a.py", "a = 1\nb = 2\nc = 3\nd = 4\n")
        self.write("tests/test_a.py", "a = 1\nb = 2\nc = 3\nd = 4\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("a.py: 4 lines", out)
        self.assertNotIn("test_a.py", out)

    def test_length_ratchet_spares_legacy(self):
        self.write(".agents/guard.toml", "max_file_lines = 3\nmax_block_lines = 2\n")
        legacy = "def f():\n    a = 1\n    b = 2\n    return a + b\n\n\nx = 1\n"
        self.write("a.py", legacy)
        self.commit()
        self.write("a.py", legacy.replace("x = 1", "x = 2"))
        for args in (("--changed",), ("--staged",)):
            self.git("add", "a.py")
            self.assertEqual(self.gate(*args)[0], 0, args)
        self.write("a.py", legacy.replace("a = 1", "a = 2"))
        self.git("add", "a.py")
        for args in (("--changed",), ("--staged",)):
            code, out = self.gate(*args)
            self.assertEqual(code, 1, args)
            self.assertIn("a.py:1: block is 4 lines", out)
            self.assertNotIn("a.py: 7 lines", out)
        self.write("a.py", legacy + "y = 1\n")
        self.git("add", "a.py")
        for args in (("--changed",), ("--staged",)):
            self.assertIn("a.py: 8 lines (max 3)", self.gate(*args)[1], args)

    def test_failed_git_diff_fails_the_gate(self):
        self.write("a.py", "x = 1\n")
        self.commit()
        with mock.patch.object(files, "git", side_effect=lambda root, *args: None if args[0] == "diff" else "HEAD"):
            code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("no files were checked", out)

    def test_complexity_ratchet_forces_split_on_touch(self):
        self.write(".agents/guard.toml", "max_complexity = 2\nmax_nesting = 1\n")
        legacy = "def f(a):\n    if a:\n        for b in a:\n            return b\n    return 2\n\n\nx = 1\n"
        self.write("a.py", legacy)
        self.commit()
        self.write("a.py", legacy.replace("x = 1", "x = 2"))
        self.assertEqual(self.gate("--changed")[0], 0)
        self.write("a.py", legacy.replace("return 2", "return 3"))
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("a.py:1: f has complexity 3 (max 2)", out)
        self.assertIn("a.py:1: f has nesting 2 (max 1)", out)

    def test_complexity_limits_and_opt_out(self):
        self.write("a.py", "def f(a):\n    if a:\n        if a:\n            return 1\n    return 2\n")
        self.write(".agents/guard.toml", "max_complexity = 0\nmax_nesting = 1\n")
        out = self.gate("--changed")[1]
        self.assertNotIn("complexity", out)
        self.assertIn("nesting 2", out)
        self.write(".agents/guard.toml", 'max_nesting = 1\ndisable = ["complexity"]\n')
        self.assertNotIn("nesting", self.gate("--changed")[1])

    def test_length_ratchet_new_staged_file(self):
        self.write(".agents/guard.toml", "max_file_lines = 3\n")
        self.commit()
        self.write("b.py", "a = 1\nb = 2\nc = 3\nd = 4\n")
        self.git("add", "b.py")
        for args in (("--changed",), ("--staged",)):
            code, out = self.gate(*args)
            self.assertEqual(code, 1, args)
            self.assertIn("b.py: 4 lines", out)

    def test_staged(self):
        self.write("a.py", "x = 1\n")
        self.commit()
        self.write("a.py", "x = 1  # staged\n")
        self.git("add", "a.py")
        self.write("a.py", "x = 1\n")
        self.assertEqual(self.gate("--staged")[0], 1)

    def test_git_hooks_fail_before_running_repository_code(self):
        self.write(".agents/guard.toml", 'plugins = ["check.py"]\ntest_command = "python test.py"\n')
        self.write("check.py", 'def check(root, cfg):\n    (root / "plugin-ran").touch()\n    return [], []\n')
        self.write("test.py", 'from pathlib import Path\nPath("tests-ran").touch()\n')
        for name in ("--staged", "--changed"):
            self.assertEqual(self.gate("--git-hook", name, "--run-tests")[0], 1)
        self.assertEqual(self.gate("--check-trust")[0], 1)
        self.assertFalse((self.repo / "plugin-ran").exists())
        self.assertFalse((self.repo / "tests-ran").exists())
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(self.gate("--check-trust")[0], 0)
        self.assertFalse((self.repo / "plugin-ran").exists())
        self.assertEqual(self.gate("--git-hook", "--run-tests")[0], 0)
        self.assertTrue((self.repo / "plugin-ran").exists())
        self.assertTrue((self.repo / "tests-ran").exists())

    def test_git_hook_checks_automatic_tests_but_allows_static_only(self):
        self.write("package.json", '{"scripts":{"test":"node test.js"}}')
        self.assertEqual(self.gate("--git-hook", "--run-tests")[0], 1)
        self.assertEqual(self.gate("--git-hook", "--staged")[0], 0)
        self.assertEqual(self.gate("--check-trust")[0], 1)

    def test_git_hook_checks_repo_tools_before_launch(self):
        self.write("eslint.config.js", "")
        self.write("app.js", "const x = 1\n")
        with mock.patch.object(tools, "executable", return_value=None) as executable:
            self.assertEqual(self.gate("--git-hook", "--changed")[0], 1)
            executable.assert_not_called()
            self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
            self.assertEqual(self.gate("--git-hook", "--changed")[0], 0)
            self.assertEqual(executable.call_args.args[1].name, "eslint")

    def test_lexer_failures_warn(self):
        self.write("a.mts", "const result = 0\n")
        for target in ("lexer", "run"):
            with mock.patch(f"agent_guard.scanners.{target}", return_value=None):
                self.assertIn("a.mts: lexer", self.gate("--changed")[1])

    def test_failing_tests_fail_the_gate(self):
        self.write(".agents/guard.toml", 'test_command = "python -c \\"raise SystemExit(3)\\""\n')
        self.assertEqual(self.gate("--changed", "--run-tests")[0], 1)

    def test_no_tests_passes_with_warning(self):
        code, out = self.gate("--changed", "--run-tests")
        self.assertEqual(code, 0)
        self.assertIn("no test command found", out)

    def test_explicit_test_command_must_run(self):
        self.write(".agents/guard.toml", 'test_command = "no-such-runner-xyz --all"\n')
        code, out = self.gate("--changed", "--run-tests")
        self.assertEqual(code, 1)
        self.assertIn("cannot run", out)

    def test_runner_probing(self):
        self.write("run.sh", "exit 0\n")
        self.assertIsNotNone(tools.runnable(self.repo, "FOO=1 python -c x"))
        self.assertIsNotNone(tools.runnable(self.repo, "./run.sh --x"))
        self.assertIsNone(tools.runnable(self.repo, "./missing.sh"))
        self.assertIsNone(tools.runnable(self.repo, '"C:/no such/x.exe" -q'))
        with mock.patch("shutil.which", side_effect=lambda name, **_: name if name == "python3" else None):
            self.assertEqual(tools.runnable(self.repo, "python -m pytest"), "python3 -m pytest")

    def test_rust_edition(self):
        self.assertEqual(tools.rust_edition(self.repo), [])
        self.write("Cargo.toml", '[package]\nname = "x"\nedition = "2018"\n')
        self.assertEqual(tools.rust_edition(self.repo), ["--edition", "2018"])

    def test_diff_body_cannot_hijack_header(self):
        diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,2 @@\n+x = 1\n+++ evil\n@@ -9,0 +10 @@\n+y\n"
        self.assertEqual(files.parse_diff(diff), {"a.py": {1, 2, 10}})

    def test_renamed_file_counts_old_lines(self):
        self.write("old.py", "x = 1\ny = 2\n")
        self.commit()
        self.git("mv", "old.py", "new.py")
        self.assertEqual(files.head_lines(self.repo, "new.py"), 2)
        self.write("new.py", "".join(f"z{k} = {k}\n" for k in range(40)))
        self.assertEqual(files.head_lines(self.repo, "new.py", True), 2)

