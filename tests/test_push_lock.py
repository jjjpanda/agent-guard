import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from .push_cases import PASSING, PushCase

ROOT = Path(__file__).resolve().parents[1]
CHECK = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_guard.core import config
from agent_guard.gate.tools import run_tests
config.home = lambda: Path(sys.argv[2])
errors, warnings = run_tests(Path(sys.argv[3]), {"test_timeout": float(sys.argv[4])}, ([sys.argv[5]], []), serialize=True)
print(json.dumps(errors), flush=True)
sys.exit(bool(errors))
"""
SUITE = """
import sys, time
from pathlib import Path
root, name, code = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
(root / (name + '.start')).touch()
if name == 'first':
    until = time.monotonic() + 5
    while not (root / 'release').exists() and time.monotonic() < until:
        time.sleep(0.01)
(root / (name + '.end')).touch()
sys.exit(code)
"""
HOLDER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_guard.core import config
from agent_guard.gate.locking import test_slot
config.home = lambda: Path(sys.argv[2])
with test_slot():
    (Path(sys.argv[2]) / 'held').touch()
    time.sleep(60)
"""


class PushLockTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.script = self.home / "suite.py"
        self.script.write_text(SUITE, encoding="utf-8")

    def process(self, program, *args):
        proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", program, str(ROOT), str(self.home), *map(str, args)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop, proc)
        return proc

    def stop(self, proc):
        (self.home / "release").touch()
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)

    def check(self, name, budget=5, code=0):
        repo = self.home / name
        repo.mkdir()
        command = f'"{sys.executable}" "{self.script}" "{self.home}" {name} {code}'
        return self.process(CHECK, repo, budget, command)

    def wait_for(self, name, proc):
        until = time.monotonic() + 10
        while not (self.home / name).exists():
            if proc.poll() is not None or time.monotonic() > until:
                self.fail(f"{name} was not written; process exit: {proc.poll()}")
            time.sleep(0.01)

    def result(self, proc, code=0):
        out, _ = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, code, out)
        return out

    def test_two_repos_wait_outside_the_test_budget(self):
        first = self.check("first")
        self.wait_for("first.start", first)
        second = self.check("second", budget=1)
        self.wait_for_waiter(second)
        time.sleep(1.2)
        self.assertFalse((self.home / "second.start").exists())
        (self.home / "release").touch()
        self.result(first)
        self.assertEqual(json.loads(self.result(second).splitlines()[-1]), [])
        self.assertTrue((self.home / "second.end").exists())

    def wait_for_waiter(self, proc):
        self.assertIn("waiting for another push check", proc.stdout.readline())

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
        holder.communicate(timeout=10)
        self.result(second)

    def test_timeout_releases_the_lock(self):
        first = self.check("first", budget=1)
        self.wait_for("first.start", first)
        second = self.check("second")
        self.wait_for_waiter(second)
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
