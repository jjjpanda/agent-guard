import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from .push_cases import PASSING, PushCase

ROOT = Path(__file__).resolve().parents[1]
BUDGET = 30
WAIT = 28
CAP = 30
CHECK = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_guard.core import config
from agent_guard.gate import tools
home = Path(sys.argv[2])
config.home = lambda: home
mode = sys.argv[6]
enter = time.monotonic()
real_bounded = tools.bounded
if mode == "hold_until_go":
    def wrapped(command, root, budget, env=None):
        (home / "first.locked").touch()
        until = time.monotonic() + __CAP__
        while not (home / "go").exists() and time.monotonic() < until:
            time.sleep(0.01)
        return real_bounded(command, root, budget, env)
    tools.bounded = wrapped
elif mode == "record_budget":
    def wrapped(command, root, budget, env=None):
        print("BUDGET:" + json.dumps({"budget": budget, "waited": time.monotonic() - enter}), flush=True)
        return real_bounded(command, root, max(budget, 30), env)
    tools.bounded = wrapped
errors, warnings = tools.run_tests(Path(sys.argv[3]), {"test_timeout": float(sys.argv[4])}, ([sys.argv[5]], []), serialize=True)
print(json.dumps(errors), flush=True)
sys.exit(bool(errors))
""".replace("__CAP__", str(CAP))
SUITE = """
import sys, time
from pathlib import Path
root, name, code = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
(root / (name + '.start')).touch()
if name == 'first':
    until = time.monotonic() + __CAP__
    while not (root / 'release').exists() and time.monotonic() < until:
        time.sleep(0.01)
(root / (name + '.end')).touch()
sys.exit(code)
""".replace("__CAP__", str(CAP))
HOLDER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_guard.core import config
from agent_guard.gate.locking import test_slot
config.home = lambda: Path(sys.argv[2])
with test_slot():
    (Path(sys.argv[2]) / 'held').touch()
    time.sleep(__CAP__)
""".replace("__CAP__", str(CAP))


class PushLockTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.script = self.home / "suite.py"
        self.script.write_text(SUITE, encoding="utf-8")
        self._logs = {}

    def process(self, program, *args):
        proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", program, str(ROOT), str(self.home), *map(str, args)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        lines = []
        done = threading.Event()
        def read():
            try:
                for line in proc.stdout:
                    lines.append(line)
            finally:
                done.set()
        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        self._logs[proc.pid] = (lines, done, thread)
        self.addCleanup(self.stop, proc)
        return proc

    def output(self, proc):
        lines, _, _ = self._logs[proc.pid]
        return "".join(list(lines))

    def fail_step(self, step, proc, reason):
        out = self.output(proc).strip() or "(no output)"
        self.fail(f"{reason} while waiting for {step} (exit={proc.poll()}). Output so far:\n{out}")

    def stop(self, proc):
        (self.home / "release").touch()
        (self.home / "go").touch()
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=WAIT)
        except subprocess.TimeoutExpired:
            pass
        _, _, thread = self._logs[proc.pid]
        thread.join(timeout=2)
        if proc.stdout is not None and not thread.is_alive():
            proc.stdout.close()

    def check(self, name, budget=BUDGET, code=0, mode="plain"):
        repo = self.home / name
        repo.mkdir()
        command = f'"{sys.executable}" "{self.script}" "{self.home}" {name} {code}'
        return self.process(CHECK, repo, budget, command, mode)

    def wait_for(self, name, proc):
        until = time.monotonic() + WAIT
        while not (self.home / name).exists():
            if proc.poll() is not None:
                self.fail_step(name, proc, "process exited")
            if time.monotonic() > until:
                self.fail_step(name, proc, f"timed out after {WAIT}s")
            time.sleep(0.01)

    def result(self, proc, code=0):
        try:
            proc.wait(timeout=WAIT)
        except subprocess.TimeoutExpired:
            self.fail_step(f"process to exit with code {code}", proc, f"timed out after {WAIT}s")
        _, done, thread = self._logs[proc.pid]
        thread.join(timeout=WAIT)
        if not done.is_set():
            self.fail_step("process output to close", proc, f"timed out after {WAIT}s")
        out = self.output(proc)
        self.assertEqual(proc.returncode, code, out)
        return out

    def test_two_repos_wait_outside_the_test_budget(self):
        first = self.check("first")
        self.wait_for("first.start", first)
        second = self.check("second", budget=1, mode="record_budget")
        self.wait_for_waiter(second)
        time.sleep(1.2)
        self.assertFalse((self.home / "second.start").exists())
        (self.home / "release").touch()
        self.result(first)
        out = self.result(second)
        self.assertEqual(json.loads(out.splitlines()[-1]), [])
        info = json.loads(next(line[7:] for line in out.splitlines() if line.startswith("BUDGET:")))
        self.assertEqual(info["budget"], 1.0)
        self.assertGreaterEqual(info["waited"], 1.2)
        self.assertTrue((self.home / "second.end").exists())

    def wait_for_waiter(self, proc):
        _, done, _ = self._logs[proc.pid]
        until = time.monotonic() + WAIT
        while "waiting for another push check" not in self.output(proc):
            if done.is_set() and proc.poll() is not None:
                self.fail_step("waiter message", proc, "process exited")
            if time.monotonic() > until:
                self.fail_step("waiter message", proc, f"timed out after {WAIT}s")
            time.sleep(0.01)

    def test_failed_suite_releases_the_lock(self):
        first = self.check("first", code=3)
        self.wait_for("first.start", first)
        second = self.check("second")
        self.wait_for_waiter(second)
        (self.home / "release").touch()
        self.assertIn("failed with exit code 3", self.result(first, code=1))
        self.result(second)

    def test_crash_releases_the_lock(self):
        holder = self.process(HOLDER)
        self.wait_for("held", holder)
        second = self.check("second")
        self.wait_for_waiter(second)
        holder.kill()
        holder.wait(timeout=WAIT)
        self.result(second)

    def test_timeout_releases_the_lock(self):
        first = self.check("first", budget=1, mode="hold_until_go")
        self.wait_for("first.locked", first)
        second = self.check("second")
        self.wait_for_waiter(second)
        (self.home / "go").touch()
        self.assertIn("ran past test_timeout", self.result(first, code=1))
        self.result(second)


class PushLockModeTest(PushCase):
    def test_only_push_tests_take_the_lock(self):
        self.save(".agents/guard.toml", PASSING)
        with mock.patch("agent_guard.gate.tools.run_tests", return_value=([], [])) as run:
            self.assertEqual(self.gate("--push", "origin")[0], 0)
            self.assertTrue(run.call_args.kwargs["serialize"])
            self.assertEqual(self.gate("--changed", "--run-tests")[0], 0)
            self.assertFalse(run.call_args.kwargs["serialize"])
