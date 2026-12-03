import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

IDENTITY = {"home": "/home/zed-tester", "user": "zed-tester", "email": "zed@example.invalid"}


class RepoCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "repo"
        self.repo.mkdir()
        self.state = Path(temp.name) / "state"
        self.git("init", "-q")
        self.git("config", "user.email", IDENTITY["email"])
        self.git("config", "user.name", "tester")
        for target in ("agent_guard.core.state.STATE_DIR", "agent_guard.core.rules.STATE_DIR"):
            patcher = mock.patch(target, self.state)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("agent_guard.core.leak.identity", return_value=IDENTITY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True).stdout

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
