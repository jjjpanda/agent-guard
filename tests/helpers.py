import functools
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_guard.core import config
from agent_guard.gate.install import ensure_global

IDENTITY = {"home": "/home/zed-tester", "user": "zed-tester", "email": "zed@example.invalid"}


def require_git_sh():
    if os.environ.get("CI"):
        return
    try:
        result = subprocess.run(["git", "-c", "alias.guard-test-sh=!exit 0", "guard-test-sh"],
                                capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        raise unittest.SkipTest("Git's sh cannot start in this environment")
    if result.returncode:
        raise unittest.SkipTest("Git's sh cannot start in this environment")


@functools.cache
def template():
    if (shared := os.environ.get("AG_TEST_TEMPLATE")) and (Path(shared) / "repo").is_dir():
        return Path(shared)
    root = Path(tempfile.mkdtemp(prefix="ag-template-"))
    unittest.addModuleCleanup(template.cache_clear)
    unittest.addModuleCleanup(shutil.rmtree, root, ignore_errors=True)
    with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(root / "gitconfig")}):
        ensure_global()
        for args in (("config", "--global", "maintenance.auto", "false"),
                     ("config", "--global", "gc.auto", "0"),
                     ("config", "--global", "receive.autogc", "false"),
                     ("init", "-q", "--template=", str(root / "repo")),
                     ("-C", str(root / "repo"), "config", "user.email", "1+tester@users.noreply.github.com"),
                     ("-C", str(root / "repo"), "config", "user.name", "tester")):
            subprocess.run(["git", *args], capture_output=True, check=True)
    return root


class GitError(subprocess.CalledProcessError):
    def __str__(self):
        detail = (self.stderr or self.stdout or "").strip()
        return f"{super().__str__()}\n{detail}" if detail else super().__str__()


class RepoCase(unittest.TestCase):
    def setUp(self):
        real_home, bases = Path.home(), config.bases
        patcher = mock.patch.object(config, "bases", lambda root: [b for b in bases(root) if b != real_home])
        patcher.start()
        self.addCleanup(patcher.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(os.path.realpath(temp.name)) / "repo"
        shutil.copytree(template() / "repo", self.repo)
        self.state = Path(temp.name) / "agent-guard"
        self.gitconfig = Path(shutil.copy(template() / "gitconfig", temp.name))
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.gitconfig), "TMPDIR": temp.name,
                                             "HOME": temp.name, "USERPROFILE": temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("agent_guard.core.leak.identity", return_value=IDENTITY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *args], check=False, capture_output=True, text=True)
        if result.returncode:
            raise GitError(result.returncode, result.args, output=result.stdout, stderr=result.stderr)
        return result.stdout

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "-m", "base")

    def link(self, target, link):
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("links not permitted")
            import _winapi

            try:
                _winapi.CreateJunction(str(target), str(link))
            except OSError:
                self.skipTest("links not permitted")
