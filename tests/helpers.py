import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_guard.core import config
from agent_guard.gate.install import ensure_global

IDENTITY = {"home": "/home/zed-tester", "user": "zed-tester", "email": "zed@example.invalid"}


class RepoCase(unittest.TestCase):
    def setUp(self):
        real_home, bases = Path.home(), config.bases
        patcher = mock.patch.object(config, "bases", lambda root: [b for b in bases(root) if b != real_home])
        patcher.start()
        self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(os.path.realpath(temp.name)) / "repo"
        self.repo.mkdir()
        self.state = Path(temp.name) / "agent-guard"
        self.gitconfig = Path(temp.name) / "gitconfig"
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.gitconfig), "TMPDIR": temp.name,
                                             "HOME": temp.name, "USERPROFILE": temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        ensure_global()
        self.git("init", "-q")
        self.git("config", "user.email", "1+tester@users.noreply.github.com")
        self.git("config", "user.name", "tester")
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
