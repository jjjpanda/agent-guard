import contextlib
import functools
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_guard.core import db
from agent_guard.core.config import repo_key
from agent_guard.gate import main

from .helpers import RepoCase

PASSING = f'test_command = "{sys.executable.replace(chr(92), "/")} -c pass"\n'
FAILING = PASSING.replace("-c pass", "-c 1/0")


@functools.cache
def bare_template():
    if (shared := os.environ.get("AG_TEST_TEMPLATE")) and (Path(shared) / "origin.git").is_dir():
        return Path(shared) / "origin.git"
    root = Path(tempfile.mkdtemp(prefix="ag-bare-"))
    unittest.addModuleCleanup(bare_template.cache_clear)
    unittest.addModuleCleanup(shutil.rmtree, root, ignore_errors=True)
    bare = root / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "--template=", str(bare)], capture_output=True, check=True)
    return bare


class PushCase(RepoCase):
    def setUp(self):
        super().setUp()
        (self.repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        self.trust()
        bare = self.repo.parent / "origin.git"
        shutil.copytree(bare_template(), bare)
        with (self.repo / ".git" / "config").open("a", encoding="utf-8") as handle:
            handle.write(f'[remote "origin"]\n\turl = {bare.as_posix()}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n')

    def trust(self, config=""):
        self.write("../.agents/guard.toml", f'trusted_repos = ["~/repo"]\n{config}')

    def add_remote(self, name):
        bare = self.repo.parent / f"{name}.git"
        shutil.copytree(bare_template(), bare)
        self.git("remote", "add", name, str(bare))

    def send(self, remote="origin", branch="main"):
        self.git("push", "-q", "--no-verify", remote, branch)

    def save(self, rel, text):
        self.write(rel, text)
        self.commit()

    def gate(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main([*args, "--repo", str(self.repo)])
        return code, out.getvalue()

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def saved(self, remote="origin"):
        return db.saved_check(repo_key(self.repo), remote, self.head())
