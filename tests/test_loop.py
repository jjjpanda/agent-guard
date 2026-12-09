import contextlib
import io
import os
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from agent_guard.adapters import claude
from agent_guard.core import config, loop, state
from agent_guard.gate import main

from .helpers import RepoCase


def gate(argv):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return main(argv)


class StopLoopTest(RepoCase):
    def post(self, rel):
        claude.handle({"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "s1", "cwd": str(self.repo),
                       "tool_input": {"file_path": rel, "content": "x = 1\n"}})

    def stop(self, active=False):
        return claude.handle({"hook_event_name": "Stop", "session_id": "s1", "stop_hook_active": active})

    def test_clean_session_stops(self):
        self.assertEqual(self.stop(), {})

    def test_edit_blocks_until_pass(self):
        self.post("a.py")
        out = self.stop()
        self.assertEqual(out["decision"], "block")
        self.assertIn('gate --dirty "s1" --changed --run-tests', out["reason"])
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
        self.post("a.py")
        self.assertEqual(self.stop(), {})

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

    def test_pass_stamp_uses_real_path(self):
        link = self.repo.parent / "link"
        try:
            os.symlink(self.repo, link, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("symlinks not permitted")
            import _winapi

            _winapi.CreateJunction(str(self.repo), str(link))
        self.assertEqual(state.pass_file(link), state.pass_file(self.repo))

    def test_warning_queue(self):
        loop.queue_warnings("conv", ["w1"])
        loop.queue_warnings("conv", ["w2"])
        self.assertEqual(loop.take_warnings("conv"), ["w1", "w2"])
        self.assertEqual(loop.take_warnings("conv"), [])
