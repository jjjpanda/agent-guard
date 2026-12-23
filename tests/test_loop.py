import os
import time
from concurrent.futures import ThreadPoolExecutor

from agent_guard.adapters import antigravity, claude, codex, opencode
from agent_guard.core import loop, state

from .helpers import RepoCase


class LoopTest(RepoCase):
    def test_unfinished_work_never_blocks_a_stop(self):
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.write(".agents/guard.toml", 'test_command = "python -c 1/0"\n')
        cwd = str(self.repo)
        self.assertEqual(claude.handle({"hook_event_name": "Stop", "session_id": "s1", "cwd": cwd}), {})
        self.assertEqual(codex.handle({"hook_event_name": "Stop", "session_id": "s1", "cwd": cwd}), {})
        self.assertEqual(opencode.handle({"event": "stop", "session": "s1", "cwd": cwd}), {})
        stop = {"hookEventName": "Stop", "conversationId": "s1", "cwd": cwd, "terminationReason": "NO_TOOL_CALL"}
        self.assertEqual(antigravity.handle(stop), {})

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

    def test_warning_queue(self):
        loop.queue_warnings("conv", ["w1"])
        loop.queue_warnings("conv", ["w2"])
        self.assertEqual(loop.take_warnings("conv"), ["w1", "w2"])
        self.assertEqual(loop.take_warnings("conv"), [])
