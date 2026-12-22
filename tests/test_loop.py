import contextlib
import io
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agent_guard.adapters import claude
from agent_guard.core import config, loop, state
from agent_guard.core.event import Event
from agent_guard.gate import main

from .helpers import RepoCase


def gate(argv):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return main(argv)


class StopLoopTest(RepoCase):
    def post(self, rel):
        if not (self.repo / rel).exists():
            self.write(rel, "x = 1\n")
        claude.handle({"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "s1", "cwd": str(self.repo),
                       "tool_input": {"file_path": rel, "content": "x = 1\n"}})

    def stop(self, active=False):
        return claude.handle({"hook_event_name": "Stop", "session_id": "s1", "stop_hook_active": active})

    def test_clean_session_stops(self):
        self.assertEqual(self.stop(), {})

    def test_deleted_repo_is_dropped_but_broken_git_still_blocks(self):
        gone, broken = str(self.repo / "gone"), self.repo.parent / "broken"
        broken.mkdir()
        loop.record_repo("s1", gone)
        self.assertEqual(self.stop(), {})
        loop.record_repo("s1", str(broken))
        self.assertEqual(self.stop()["decision"], "block")
        self.assertNotEqual(gate(["--dirty", "s1"]), 0)

    def test_shell_mutations_dirty_the_affected_repos(self):
        self.write("app.py", "")

        def post(command, code=0):
            claude.handle({"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "s1",
                           "cwd": str(self.repo), "tool_input": {"command": command}, "tool_response": {"exit_code": code}})
        post("git status")
        post(loop.verify_command("s1"))
        post("ls > /dev/null")
        post("git apply --check fix.patch")
        post('ls > "$OUT/log"')
        post('cd "$OUT" && touch a.py')
        self.assertEqual(self.stop(), {})
        post("sed -i 's/a/b/' app.py && false", 1)
        self.assertEqual(self.stop()["decision"], "block")
        child = self.repo / "child"
        self.git("init", "-q", "child")
        self.write("child/b.py", "x")
        loop.record_pass(self.repo, time.time())
        post("cd child && echo x > b.py")
        self.assertEqual(loop.dirty("s1"), [str(child)])
        post("echo x > a.py")
        self.assertEqual(set(loop.dirty("s1")), {str(self.repo), str(child)})

    def test_heredoc_text_is_not_an_edit(self):
        def edits(command):
            return {Path(p).name for p in loop.edited_paths(Event("bash", command=command, cwd=str(self.repo)))}
        body = "<h1>Suzu can't</h1>\nrm x.py\n"
        for command, expected in ((f"python - <<'E'\n{body}E", set()), (f"cat > a.py <<'E-X.1'\n{body}E-X.1", {"a.py"}),
                                  (f"cat > a.py <<EOF\n{body}EOF\ntouch b.py", {"a.py", "b.py"}),
                                  (f'cat <<-"EOF" > a.py\n{body}\tEOF\n', {"a.py"}),
                                  ("cat > a.py <<E\nE\ntouch b.py", {"a.py", "b.py"}),
                                  (f"cat <<A > a.py\n{body}A\ncat <<B > b.py\n{body}B", {"a.py", "b.py"}),
                                  ("cat <<<x\ntouch b.py\nx", {"b.py"})):
            self.assertEqual(edits(command), expected, command)

    def test_sed_script_is_not_an_edit(self):
        for command in ("""sed -i "s/a/('b','c')/" x.py""", """sed -i 's/"a": "b"/"c"/' x.py""", "sed -i '' 's/a/b/' x.py",
                        "FOO=1 perl -pi -e 's/a b/c/' x.py"):
            found = set(loop.edited_paths(Event("bash", command=command, cwd=str(self.repo))))
            self.assertEqual({Path(p).name for p in found}, {"x.py"}, command)

    def test_cross_repo_shell_edits(self):
        child = self.repo / "child"
        self.git("init", "-q", "child")
        self.write("source.txt", "original")
        self.write("child/out.txt", "changed")
        self.write("child/other.txt", "changed")
        self.write("edits.sed", "s/a/b/")
        for command in ("cp source.txt child/out.txt", "cp source.txt child/", "cp -t child source.txt",
                        "Copy-Item -LiteralPath source.txt -Destination child/out.txt",
                        "cp source.txt child/out.txt 2>/dev/null", "bash -c 'cp source.txt child/out.txt'",
                        "cp source.txt child/out.txt 2>&1", "bash -c 'cp source.txt child/out.txt 2>&1'",
                        "rsync -rt source.txt child/", "rsync -rtv source.txt child/",
                        'bash -c "cd child && touch a.py"', 'bash -c "cd child && echo x >> out.txt"',
                        'bash -c "cd child 2>&1 && touch a.py"', 'bash -c "echo x>>child/out.txt"',
                        'bash -c "echo x <> child/out.txt"', 'bash -c "echo x >>child/out.txt"',
                        "sed -i s/a/b/ child/out.txt", "sed -i -f edits.sed child/out.txt",
                        "sed -i 's/a/b/' child/out.txt child/other.txt", "perl -pi -e 's/a/b/' child/out.txt",
                        "git -C child restore out.txt", "Set-Content -Path child/out.txt -Value Hello"):
            with self.subTest(command=command):
                loop.record_edit(Event("bash", command=command, cwd=str(self.repo), session_id=command))
                self.assertEqual(loop.dirty(command), [str(child)])
        for command in ("mv source.txt child/out.txt", "Move-Item source.txt child/out.txt",
                        "cp source.txt child/out.txt > log.txt", "sed -i s/a/b/ source.txt child/out.txt"):
            with self.subTest(command=command):
                loop.record_edit(Event("bash", command=command, cwd=str(self.repo), session_id=command))
                self.assertEqual(set(loop.dirty(command)), {str(self.repo), str(child)})

    def test_powershell_and_git_edited_paths(self):
        cwd = str(self.repo)
        self.assertEqual(
            set(loop.edited_paths(Event("bash", command="New-Item -Path tests -Name demo.rs -ItemType File", cwd=cwd))),
            {str(self.repo / "tests/demo.rs")},
        )
        self.assertEqual(
            set(loop.edited_paths(Event("bash", command="Rename-Item -Path tests/a.txt -NewName demo.rs", cwd=cwd))),
            {str(self.repo / "tests/a.txt"), str(self.repo / "tests/demo.rs")},
        )
        self.assertEqual(
            set(loop.edited_paths(Event("bash", command="Set-Content -Path child/out.txt -Value Hello", cwd=cwd))),
            {str(self.repo / "child/out.txt")},
        )
        self.assertEqual(
            set(loop.edited_paths(Event("bash", command="git -C child restore out.txt", cwd=cwd))),
            {str(self.repo / "child")},
        )

    def test_common_writer_forms_find_their_paths(self):
        for command, names in {
            "patch -p1 -i fix.diff": {".", "fix.diff"},
            "patch -p1 < fix.diff": {".", "fix.diff"},
            'Set-Content -Path a.txt "hello"': {"a.txt"},
            "Rename-Item -Path a.txt b.txt": {"a.txt", "b.txt"},
            "New-Item a.txt, b.txt -ItemType File": {"a.txt", "b.txt"},
            "Remove-Item -Path a.txt, b.txt": {"a.txt", "b.txt"},
            '[IO.File]::WriteAllText("a.txt", "hi")': {"a.txt"},
            '$null = [IO.File]::WriteAllText("a.txt", "hi")': {"a.txt"},
            '[void] [IO.File]::WriteAllText("a.txt", "hi")': {"a.txt"},
        }.items():
            with self.subTest(command=command):
                event = Event("bash", command=command, cwd=str(self.repo))
                self.assertEqual(set(loop.edited_paths(event)), {str(self.repo / name) for name in names})

    def test_descriptor_redirects_are_not_paths(self):
        for command in ("cp a b 2>&1", "cp a b 2>&-", "bash -c 'cp a b > /dev/null 2>&1'"):
            event = Event("bash", command=command, cwd=str(self.repo))
            self.assertEqual(set(loop.edited_paths(event)), {str(self.repo / "b")}, command)

    def test_nested_cd_stays_in_its_shell(self):
        command = 'env bash -c "cd child && touch a.py" && touch b.py'
        event = Event("bash", command=command, cwd=str(self.repo))
        self.assertEqual(set(loop.edited_paths(event)), {str(self.repo / "child/a.py"), str(self.repo / "b.py")})

    def test_copy_to_ignored_destination_is_clean(self):
        self.write(".gitignore", "build/\n")
        self.write("build/out.txt", "copied")
        loop.record_edit(Event("bash", command="cp source.txt build/out.txt", cwd=str(self.repo), session_id="s1"))
        self.assertEqual(loop.dirty("s1"), [])

    def test_edit_blocks_until_pass(self):
        self.post("a.py")
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn('gate --dirty "s1" --changed --run-tests', out["reason"])
        self.assertIn("Do not repeat your prior reply", out["reason"])
        self.assertIn(self.repo.as_posix(), out["reason"])
        loop.record_pass(self.repo, time.time())
        self.assertEqual(self.stop(), {})

    def test_gate_dirty_runs_each_unverified_repo(self):
        self.assertEqual(gate(["--dirty", "s1"]), 0)
        self.write(".agents/guard.toml", 'test_command = "python -c \\"raise SystemExit(3)\\""\n')
        self.post("a.py")
        self.assertEqual(gate(["--dirty", "s1", "--changed", "--run-tests"]), 1)
        self.assertEqual(self.stop()["decision"], "block")
        self.write(".agents/guard.toml", 'test_command = "python -c \\"raise SystemExit(0)\\""\n')
        self.assertEqual(gate(["--dirty", "s1", "--changed", "--run-tests"]), 0)
        self.assertEqual(self.stop(), {})

    def test_edit_span_sets_test_budget(self):
        self.write(".agents/guard.toml", 'test_command = "python -c \\"import time; time.sleep(2)\\""\ntest_timeout = 1\n')
        self.post("a.py")
        state.update(state.session_file("s1", "edits"), {}, lambda edits: {k: [v[0] - 100, v[1]] for k, v in edits.items()})
        self.post("a.py")
        self.assertGreater(loop.edit_seconds("s1", self.repo), 100)
        self.assertEqual(gate(["--dirty", "s1", "--changed", "--run-tests"]), 0)
        self.post("a.py")
        self.assertLess(loop.edit_seconds("s1", self.repo), 100)

    def test_edit_after_pass_blocks_again(self):
        loop.record_pass(self.repo, time.time() - 5)
        self.post("a.py")
        self.assertEqual(self.stop()["decision"], "block")

    def test_stop_retries_block_up_to_limit(self):
        self.post("a.py")
        self.assertEqual(self.stop()["decision"], "block")
        self.assertEqual(self.stop(active=True)["decision"], "block")
        self.assertEqual(self.stop(active=True), {})
        self.assertEqual(self.stop()["decision"], "block")
        with mock.patch.dict(config.DEFAULTS, {"stop_retries": 1}):
            self.assertEqual(self.stop(active=True), {})

    def test_ignored_files_do_not_dirty(self):
        self.write(".gitignore", "build/\n")
        self.post("build/out.py")
        self.assertEqual(self.stop(), {})

    def test_uncovered_extension_dirties(self):
        self.post("script.rb")
        self.assertEqual(self.stop()["decision"], "block")

    def test_stop_check_can_be_disabled(self):
        self.write(".agents/guard.toml", 'disable = ["stop"]\n')
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.post("a.py")
        self.assertEqual(self.stop(), {})
        self.write("../.agents/guard.toml", "")
        self.post("a.py")
        self.assertNotEqual(self.stop(), {})

    def test_state_save_is_atomic(self):
        path = state.session_file("s1", "edits")
        state.save(path, {"a": 1})
        state.save(path, {"a": 2})
        self.assertEqual(state.load(path, {}), {"a": 2})
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    def test_parallel_updates_keep_every_change(self):
        path = state.session_file("s1", "warnings")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda k: state.update(path, [], lambda queued: queued + [k]), range(40)))
        self.assertEqual(sorted(state.load(path, [])), list(range(40)))
        self.assertFalse(path.with_name(path.name + ".lock").exists())

    def test_stale_lock_is_broken(self):
        path = state.session_file("s1", "edits")
        lock = path.with_name(path.name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.touch()
        os.utime(lock, (time.time() - 10, time.time() - 10))
        state.update(path, {}, lambda edits: {"a": 1})
        self.assertEqual(state.load(path, {}), {"a": 1})

    def shell(self, command):
        subprocess.run(command, shell=True, cwd=self.repo, check=True, capture_output=True)
        loop.record_edit(Event("bash", command=command, cwd=str(self.repo), session_id="s1"))

    def test_clean_undo_clears_the_repo(self):
        self.write("a.py", "x = 1\n")
        self.commit()
        self.write("a.py", "x = 2\n")
        self.post("a.py")
        self.assertEqual(self.stop()["decision"], "block")
        self.shell("git restore a.py")
        self.assertEqual(self.stop(), {})

    def test_undo_works_before_the_first_commit(self):
        self.write("a.py", "x = 1\n")
        self.post("a.py")
        self.assertEqual(self.stop()["decision"], "block")
        (self.repo / "a.py").unlink()
        self.assertEqual(self.stop(), {})

    def test_saved_work_is_not_an_undo(self):
        def keep(name, *steps):
            with self.subTest(name):
                loop.record_pass(self.repo, time.time())
                for step in steps:
                    self.shell(step)
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(loop.dirty("s1"), [str(self.repo)])
        self.write("a.py", "x = 1\n")
        self.commit()
        commit = "git commit -q --no-verify -am x"
        keep("commit", "echo 2 > a.py", commit)
        keep("one command", f"echo 3 > a.py && {commit}")
        keep("stash", "echo 4 > a.py", "git stash")
        keep("other branch", "echo 5 > a.py", f"git switch -q -c other && {commit} && git switch -q -")

    def test_stop_splits_trusted_and_untrusted_repos(self):
        child = self.repo / "child"
        self.git("init", "-q", "child")
        self.write(".gitignore", "child/\n")
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        for rel in ("a.py", "child/b.py"):
            self.write(rel, "x = 1\n")
            self.post(rel)
        self.assertIn("--trusted-only", self.stop()["reason"])
        only = ["--dirty", "s1", "--trusted-only", "--changed", "--run-tests"]
        self.assertEqual(gate(only), 0)
        self.assertEqual(loop.dirty("s1"), [str(child)])
        self.assertNotIn("--trusted-only", self.stop()["reason"])
        self.assertEqual(gate(only), 0)
        self.assertEqual(loop.dirty("s1"), [str(child)])

    def test_pass_stamp_uses_real_path(self):
        link = self.repo.parent / "link"
        self.link(self.repo, link)
        self.assertEqual(state.pass_file(link), state.pass_file(self.repo))

    def test_warning_queue(self):
        loop.queue_warnings("conv", ["w1"])
        loop.queue_warnings("conv", ["w2"])
        self.assertEqual(loop.take_warnings("conv"), ["w1", "w2"])
        self.assertEqual(loop.take_warnings("conv"), [])
