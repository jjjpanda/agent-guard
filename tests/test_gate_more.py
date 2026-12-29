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
from agent_guard.core.config import enabled, load
from agent_guard.gate import files, main, tools
from agent_guard.gate.install import check_hooks, current, ensure_global, global_command, global_set, installed, launcher, launcher_text, python_on_path, sync_global, write_command

from .helpers import IDENTITY, RepoCase


class GateMoreTest(RepoCase):
    def gate(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main([*args, "--repo", str(self.repo)])
        return code, out.getvalue()

    def test_noprefix_config_ignored(self):
        self.write("a.py", "x = 1\n")
        self.commit()
        self.git("config", "diff.noprefix", "true")
        self.write("a.py", "x = 1  # new\n")
        self.assertEqual(files.collect(self.repo, "changed"), {"a.py": {1}})

    def test_install_hooks_chains_existing(self):
        hooks = self.repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        (hooks / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
        self.assertEqual(self.gate("--install-hooks")[0], 0)
        self.assertTrue((hooks / "pre-commit.local").is_file())
        self.assertIn("gate --staged --run-tests", (hooks / "pre-commit").read_text())
        self.assertFalse((hooks / "pre-push").exists())
        body = (hooks / "pre-commit").read_text()
        self.assertLess(body.index("--check-trust"), body.index('"$LOCAL" "$@"'))
        self.assertLess(body.index('"$LOCAL" "$@"'), body.index("--git-hook"))
        self.assertEqual(self.gate("--install-hooks")[0], 0)
        self.assertIn("exit 0", (hooks / "pre-commit.local").read_text())
        (hooks / "pre-commit").write_text("#!/bin/sh\nexit 3\n")
        self.assertEqual(self.gate("--install-hooks")[0], 1)
        self.assertIn("exit 0", (hooks / "pre-commit.local").read_text())
        self.assertIn("exit 3", (hooks / "pre-commit").read_text())

    def test_install_hooks_twice_from_any_folder_name(self):
        with mock.patch.object(sys.modules["agent_guard.gate.install"], "GUARD_ROOT", self.repo.parent / "ag"):
            for _ in range(2):
                self.assertEqual(self.gate("--install-hooks")[0], 0)
        self.assertFalse((self.repo / ".git" / "hooks" / "pre-commit.local").exists())

    def test_install_hooks_reaches_nested_repos(self):
        nested = self.repo / "sub" / "deep"
        nested.mkdir(parents=True)
        subprocess.run(["git", "-C", str(nested), "init", "-q"], check=True)
        self.assertEqual(self.gate("--install-hooks")[0], 0)
        self.assertIn("gate --staged", (nested / ".git" / "hooks" / "pre-commit").read_text())

    def test_install_hooks_reaches_ignored_nested_repos(self):
        child = self.repo / "child"
        child.mkdir()
        subprocess.run(["git", "-C", str(child), "init", "-q"], check=True)
        self.write(".gitignore", "child/\n")
        self.assertEqual(self.gate("--install-hooks")[0], 0)
        self.assertIn("gate --staged", (child / ".git" / "hooks" / "pre-commit").read_text())

    def test_install_hooks_skips_broken_nested_git(self):
        broken = self.repo / "broken"
        broken.mkdir()
        (broken / ".git").write_text(f"gitdir: {broken / 'missing'}\n")
        self.assertEqual(self.gate("--install-hooks")[0], 0)
        self.assertIn("gate --staged", (self.repo / ".git" / "hooks" / "pre-commit").read_text())
        self.assertFalse((broken / "missing").exists())

    def test_commit_msg_blocks_agent_attribution_and_public_email(self):
        self.git("config", "user.email", IDENTITY["email"])
        msg = self.write("MSG", "Fix it\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n# Co-Authored-By: Copilot\n")
        code, out = self.gate("--commit-msg", str(msg))
        self.assertEqual(code, 1)
        self.assertIn("agent attribution: Co-Authored-By: Claude", out)
        self.assertNotIn("Copilot", out)
        self.assertIn("author uses a public email", out)
        self.assertIn("commit message uses a public email: noreply@anthropic.com", out)

    def test_commit_msg_passes_noreply(self):
        msg = self.write("MSG", "Bump lodash@4.17.21 and @types/node@20.1.0\n\nCo-authored-by: Pat <2+pat@users.noreply.github.com>\n")
        self.assertEqual(self.gate("--commit-msg", str(msg))[0], 0)
        self.write(".agents/guard.toml", 'disable = ["commit"]\n')
        self.git("config", "user.email", IDENTITY["email"])
        self.assertNotEqual(self.gate("--commit-msg", str(msg))[0], 0)
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(self.gate("--commit-msg", str(msg))[0], 0)

    def test_global_commit_hook_written_once(self):
        self.gitconfig.unlink()
        self.assertIn("wrote the global commit-msg hook", ensure_global())
        self.assertEqual(ensure_global(), "")
        self.assertEqual(self.git("config", "--global", "--get-all", "hook.agent-guard-msg.event").split(), ["commit-msg"])
        self.assertEqual(self.git("config", "--global", "hook.agent-guard-msg.command").strip(), global_command())
        with mock.patch("agent_guard.gate.install.skips_sh", return_value=False):
            other = global_command().replace(Path(sys.executable).as_posix(), "C:/other/python.exe")
            self.git("config", "--global", "hook.agent-guard-msg.command", other)
            self.assertEqual(ensure_global(), "")

    @unittest.skipUnless(os.name == "nt", "Git only needs this on Windows")
    def test_windows_commit_hook_skips_sh_when_it_can(self):
        command = ("config", "--global", "hook.agent-guard-msg.command")
        with mock.patch("agent_guard.gate.install.python_on_path", return_value=False):
            quoted = global_command()
        self.assertIn('guard.py" gate --commit-msg', quoted)
        with mock.patch.object(sys.modules["agent_guard.gate.install"], "GUARD_ROOT", Path("C:/a b/ag")):
            self.assertIn('"C:/a b/ag/guard.py" gate --commit-msg', global_command())
        self.git(*command, quoted)
        self.assertIn("wrote the global commit-msg hook", ensure_global())
        self.assertEqual(self.git(*command).strip(), launcher().as_posix())
        self.assertTrue(launcher().read_text(encoding="utf-8").startswith("#!/usr/bin/python\n"))
        with mock.patch.object(sys, "executable", "C:/gone/python.exe"):
            gone = launcher_text()
        with mock.patch.object(Path, "read_text", return_value=gone):
            self.assertFalse(global_set())
        self.assertTrue(global_set())

    @unittest.skipUnless(os.name == "nt", "Git only needs this on Windows")
    def test_python_on_path_ignores_the_opened_folder_and_broken_ones(self):
        self.assertTrue(python_on_path())
        self.write("python.exe", "")
        with contextlib.chdir(self.repo), mock.patch.dict(os.environ, {"PATH": "."}):
            self.assertFalse(python_on_path())
        with mock.patch.dict(os.environ, {"PATH": str(self.repo) + os.pathsep + os.environ["PATH"]}):
            self.assertFalse(python_on_path())

    def test_write_command_replaces_launcher_atomically(self):
        root = self.repo.parent / "guard"
        root.mkdir()
        with mock.patch("agent_guard.gate.install.GUARD_ROOT", root), \
             mock.patch("agent_guard.gate.install.skips_sh", return_value=True), \
             mock.patch("agent_guard.gate.install.git", return_value=""):
            expected = launcher_text().encode("utf-8")
            with ThreadPoolExecutor(8) as pool:
                results = list(pool.map(lambda _: write_command(), range(24)))
        self.assertEqual(results, [True] * 24)
        self.assertEqual((root / "commit-msg").read_bytes(), expected)
        self.assertEqual([path.name for path in root.iterdir()], ["commit-msg"])

    def test_disabled_commit_skips_global_hook(self):
        self.gitconfig.unlink()
        self.write(".agents/guard.toml", 'disable = ["commit"]\n')
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(sync_global(str(self.repo)), "")
        self.assertEqual(self.gate("--install-hooks")[0], 0)
        self.assertFalse(global_set())
        self.assertTrue(installed(str(self.repo)))
        self.write("../.agents/guard.toml", "")
        self.assertFalse(installed(str(self.repo)))
        self.assertIn("wrote the global commit-msg hook", sync_global(str(self.repo)))

    def test_global_commit_hook_blocks_real_commit(self):
        self.write("a.py", "x = 1" + "\n")
        self.git("add", "a.py")
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            self.git("commit", "-q", "-m", "Fix" + "\n\n" + "Co-Authored-By: Claude <noreply@anthropic.com>")
        self.assertIn("agent attribution", caught.exception.stdout + caught.exception.stderr)

    def test_tests_past_the_limit_fail(self):
        self.write(".agents/guard.toml", 'test_command = "python -c \\"import time; time.sleep(5)\\""\ntest_timeout = 1\n')
        with contextlib.redirect_stdout(io.StringIO()):
            cfg = load(self.repo)
            tests = verification.test_commands(self.repo, cfg)
            errors, _ = tools.run_tests(self.repo, cfg, tests)
        self.assertIn("ran past test_timeout (1s)", errors[0])

    def test_plugins(self):
        self.write(".agents/guard.toml", 'plugins = ["stale_binary", "no_such_plugin"]\n[stale_binary]\n"bin/app" = ["src/*.c"]\n')
        self.write("src/a.c", "int a;\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("binary missing", out)
        self.assertIn("unknown plugin: no_such_plugin", out)

    def test_pass_shows_unsaved_work(self):
        self.write("a.py", "x = 1\n")
        self.assertIn("(1 uncommitted / 0 unpushed)", self.gate("--changed")[1])
        self.commit()
        self.assertIn("(0 uncommitted / 1 unpushed)", self.gate("--changed")[1])

    def test_prose_files_warn_per_changed_section(self):
        self.write("fake.py", "import json, sys\ntext = sys.stdin.read()\n"
                              "bad = [{'rule': 'r', 'line': k, 'fix': 'cut it'} for k, line in enumerate(text.splitlines(), 1) if line == 'bad']\n"
                              "print(json.dumps({'passed': not bad, 'problems': bad}))\n")
        self.write("../.agents/guard.toml", "prose_command = 'python fake.py score -'\n")
        self.write(".agents/guard.toml", 'prose_files = ["docs/**"]\n')
        text = "# T\n\nbad\n\n## Old\n\nbad\n\n```\n## no\n```\n\n### New\n\nfine\n"
        self.write("docs/a.md", text)
        self.write("other.md", text)
        self.commit()
        self.write("docs/image.png", "\0\nbad\n")
        self.write("docs/a.md", text.replace("fine", "bad"))
        code, out = self.gate("--changed")
        self.assertEqual(code, 0, out)
        self.assertEqual([line for line in out.splitlines() if "cut it" in line], ["[WARN] docs/a.md:15: cut it"])
        self.assertNotIn("docs/a.md:", self.gate()[1])
        self.write(".agents/guard.toml", "")
        self.assertNotIn("cut it", self.gate("--changed")[1])

    def test_local_plugin_path(self):
        self.write(".agents/guard.toml", 'plugins = ["tools/local.py", "tools/missing.py"]\n')
        self.write("tools/local.py", "def check(root, cfg):\n    return [f'local saw {root.name}'], []\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("local saw repo", out)
        self.assertIn("unknown plugin:", out)

    def test_local_plugin_runs_in_own_process_with_site_packages(self):
        self.write(".agents/guard.toml", 'plugins = ["tools/pid.py"]\n')
        self.write("tools/pid.py", "import os, sys\nprint('noise')\ndef check(root, cfg):\n    return [f'pid {os.getpid()} site {sys.flags.no_site}'], []\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("site 0", out)
        self.assertNotIn(f"pid {os.getpid()} ", out)

    def test_local_plugin_ignores_repo_modules(self):
        self.write(".agents/guard.toml", 'plugins = ["tools/local.py"]\n')
        self.write("tools/local.py", "def check(root, cfg):\n    return ['plugin ran'], []\n")
        self.write("json.py", "raise SystemExit('hijacked')\n")
        out = self.gate("--changed")[1]
        self.assertIn("plugin ran", out)
        self.assertNotIn("hijacked", out)

    def test_repo_bin_only_for_node_tools(self):
        by_name = {tool.name: tool for tool in verification.TOOLS}
        outside = self.repo.parent / "bin"
        for folder in (self.repo, self.repo / "node_modules" / ".bin", outside):
            for name in ("ruff", "ruff.bat", "eslint", "eslint.bat", "lizard", "lizard.bat"):
                folder.mkdir(parents=True, exist_ok=True)
                (folder / name).write_text("echo hijacked\n", encoding="utf-8")
                (folder / name).chmod(0o755)
        path = os.pathsep.join([".", str(self.repo), str(outside)])
        with mock.patch.dict(os.environ, {"PATH": path}), contextlib.chdir(self.repo):
            eslint, ruff = (tools.executable(self.repo, by_name[name]) for name in ("eslint", "ruff"))
            lizard = scanners.on_path("lizard", Path.cwd())
        self.assertEqual(Path(eslint).parent, self.repo / "node_modules" / ".bin")
        self.assertEqual((Path(ruff).parent, Path(lizard).parent), (outside, outside))

    def test_crashing_plugin_fails_gate(self):
        self.write(".agents/guard.toml", 'plugins = ["tools/boom.py"]\n')
        self.write("tools/boom.py", "def check(root, cfg):\n    raise RuntimeError('boom')\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("crashed: RuntimeError: boom", out)
        self.write("tools/boom.py", "raise ImportError('bad import')\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("crashed: ImportError: bad import", out)

    def test_nested_config_inherits_local_plugin(self):
        self.write(".agents/guard.toml", 'plugins = ["tools/local.py"]\n')
        self.write("tools/local.py", "def check(root, cfg):\n    return [f'local saw {root.name}'], []\n")
        self.write("proj/.agents/guard.toml", 'max_file_lines = 900\n')
        self.assertEqual(load(self.repo / "proj")["plugins"], [str(self.repo / "tools" / "local.py")])

    def test_untrusted_layers_only_tighten(self):
        self.write("../.agents/guard.toml", 'leak_patterns = ["HOMELEAK"]\nleak_patterns_file = "leaks.txt"\n')
        self.write(".agents/guard.toml", 'disable = ["leak", "syntax", "commit"]\n'
                                         'leak_patterns = []\nleak_patterns_file = ""\n[syntax]\nargvar = "yes"\n')
        self.write("sub/.agents/guard.toml", "max_file_lines = 900\n")
        checks = ("leak", "syntax", "commit")
        for root in (self.repo, self.repo / "sub"):
            cfg = load(root)
            self.assertTrue(all(enabled(cfg, check) for check in checks), root)
            self.assertEqual(cfg["syntax"]["argvar"], "pass")
            self.assertEqual((cfg["leak_patterns"], cfg["leak_patterns_file"]), (["HOMELEAK"], str(self.repo.parent / "leaks.txt")))
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo/sub"]\nleak_patterns = ["HOMELEAK"]\n')
        cfg = load(self.repo / "sub")
        self.assertFalse(any(enabled(cfg, check) for check in checks))
        self.assertEqual((cfg["syntax"]["argvar"], cfg["leak_patterns"]), ("yes", []))

    def test_uncovered_extension_warns(self):
        self.write("a.rb", "puts 1 # hi\n")
        code, out = self.gate("--changed")
        self.assertEqual(code, 0)
        self.assertIn("no comment scanner for .rb", out)

    def test_plugin_outside_config_folder_fails(self):
        self.write(".agents/guard.toml", 'plugins = ["../shared/check.py"]\n')
        code, out = self.gate("--changed")
        self.assertEqual(code, 1)
        self.assertIn("must sit inside the folder", out)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_non_executable_hook_is_stale_on_posix(self):
        self.assertEqual(self.gate("--install-hooks")[0], 0)
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        text = hook.read_text(encoding="utf-8")
        self.assertTrue(current(hook, text))
        self.assertTrue(installed(str(self.repo)))
        self.assertEqual(check_hooks(self.repo), 0)
        hook.chmod(0o644)
        self.assertFalse(current(hook, text))
        self.assertFalse(installed(str(self.repo)))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check_hooks(self.repo), 1)

    def test_current_checks_executable_bit_when_posix(self):
        hook = self.write("pre-commit", "#!/bin/sh\n")
        fake_stat = mock.Mock(st_mode=stat.S_IFREG | 0o644)
        with mock.patch("agent_guard.gate.install.os.name", "posix"), \
             mock.patch.object(Path, "stat", return_value=fake_stat), \
             mock.patch("agent_guard.gate.install.os.access", return_value=True):
            self.assertFalse(current(hook, "#!/bin/sh\n"))
        exec_stat = mock.Mock(st_mode=stat.S_IFREG | 0o755)
        with mock.patch("agent_guard.gate.install.os.name", "posix"), \
             mock.patch.object(Path, "stat", return_value=exec_stat), \
             mock.patch("agent_guard.gate.install.os.access", return_value=False):
            self.assertFalse(current(hook, "#!/bin/sh\n"))
        with mock.patch("agent_guard.gate.install.os.name", "posix"), \
             mock.patch.object(Path, "stat", return_value=exec_stat), \
             mock.patch("agent_guard.gate.install.os.access", return_value=True):
            self.assertTrue(current(hook, "#!/bin/sh\n"))

    def test_test_env_strips_foreign_venv_but_keeps_local(self):
        foreign = self.repo.parent / "other" / ".venv"
        foreign_bin = foreign / ("Scripts" if os.name == "nt" else "bin")
        local = self.repo / ".venv"
        local_bin = local / ("Scripts" if os.name == "nt" else "bin")
        keep = str(self.repo.parent / "sysbin")
        with mock.patch.dict(os.environ, {"VIRTUAL_ENV": str(foreign), "VIRTUAL_ENV_PROMPT": "(other)",
                                          "GIT_DIR": ".git", "PATH": os.pathsep.join([str(foreign_bin), keep])}, clear=True):
            env = tools.test_env(self.repo)
            self.assertNotIn("VIRTUAL_ENV", env)
            self.assertNotIn("VIRTUAL_ENV_PROMPT", env)
            self.assertNotIn("GIT_DIR", env)
            self.assertEqual(env["PATH"], keep)
        with mock.patch.dict(os.environ, {"VIRTUAL_ENV": str(local), "VIRTUAL_ENV_PROMPT": "(local)",
                                          "PATH": os.pathsep.join([str(local_bin), keep])}, clear=True):
            env = tools.test_env(self.repo)
            self.assertEqual(env["VIRTUAL_ENV"], str(local))
            self.assertEqual(env["VIRTUAL_ENV_PROMPT"], "(local)")
            self.assertEqual(env["PATH"], os.pathsep.join([str(local_bin), keep]))

    def test_failed_taskkill_warns_and_bounds_wait(self):
        proc = mock.Mock(pid=1234)
        proc.wait.side_effect = [subprocess.TimeoutExpired("cmd", 1), 0]
        failed = subprocess.CompletedProcess(["taskkill"], 1)
        out = io.StringIO()
        with mock.patch("agent_guard.gate.tools.os.name", "nt"), \
             mock.patch("agent_guard.gate.tools.subprocess.Popen", return_value=proc), \
             mock.patch("agent_guard.gate.tools.subprocess.run", return_value=failed) as run, \
             contextlib.redirect_stdout(out):
            code = tools.bounded("sleep 10", self.repo, 1)
        self.assertIsNone(code)
        self.assertEqual(run.call_args.kwargs["timeout"], tools.STOP_TIMEOUT)
        self.assertEqual(proc.wait.call_args_list, [mock.call(timeout=1), mock.call(timeout=tools.STOP_TIMEOUT)])
        self.assertIn("taskkill exited with 1", out.getvalue())
        self.assertIn("it may still be running", out.getvalue())

    @unittest.skipUnless(os.name == "nt", "the push lock needs the real platform")
    def test_hung_taskkill_warns_and_frees_push_lock(self):
        proc = mock.Mock(pid=5678)
        proc.wait.side_effect = [subprocess.TimeoutExpired("cmd", 1), subprocess.TimeoutExpired("cmd", tools.STOP_TIMEOUT)]
        out = io.StringIO()
        with mock.patch("agent_guard.gate.tools.subprocess.Popen", return_value=proc), \
             mock.patch("agent_guard.gate.tools.subprocess.run", side_effect=subprocess.TimeoutExpired("taskkill", tools.STOP_TIMEOUT)) as run, \
             mock.patch("agent_guard.core.config.home", return_value=self.repo.parent), \
             mock.patch("agent_guard.gate.tools.runnable", return_value="sleep 10"), \
             mock.patch("agent_guard.gate.locking.time.sleep", side_effect=AssertionError("push lock still held")), \
             contextlib.redirect_stdout(out):
            errors, _ = tools.run_tests(self.repo, {"test_timeout": 1}, (["sleep 10"], []), serialize=True)
            after, _ = tools.run_tests(self.repo, {"test_timeout": 1}, ([], ["seeded"]), serialize=True)
        self.assertEqual(run.call_args.kwargs["timeout"], tools.STOP_TIMEOUT)
        self.assertEqual(proc.wait.call_args_list, [mock.call(timeout=1), mock.call(timeout=tools.STOP_TIMEOUT)])
        self.assertIn("ran past test_timeout (1s)", errors[0])
        self.assertEqual(after, ["seeded"])
        self.assertIn("taskkill timed out", out.getvalue())
        self.assertIn("it may still be running", out.getvalue())
