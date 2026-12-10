import contextlib
import io
import sys

from agent_guard import gate
from agent_guard.core import syntax
from agent_guard.core.config import ENTRY, STRATA
from agent_guard.core.event import Event
from agent_guard.core.guard import decide
from agent_guard.gate.install import check_hooks, install

from .helpers import RepoCase

KINDS = {
    "git status": [],
    "git status | head": ["pipe"],
    "git status 2>&1": ["nullout"],
    "git status > /dev/null": ["nullout"],
    "git status && git log": ["chain"],
    "git status; git log": ["chain"],
    "git status\ngit log": ["chain"],
    "(git status)": ["group"],
    "{ git status; }": ["chain", "group"],
    "echo 'a b'": ["quote"],
    "git status > out.txt": ["fileout"],
    "FOO=1 git status": ["envpre"],
    "echo $HOME": ["argvar"],
    "echo %PATH%": ["argvar"],
    "$x status": ["argvar", "cmdvar"],
    "echo $(whoami)": ["group", "subst"],
    "echo `whoami`": ["subst"],
    "cat <<EOF\nx\nEOF": ["chain", "heredoc"],
    "f() { ls; }": ["chain", "func", "group"],
    "bash -c ls": ["wrap"],
    "pwsh -c ls": ["wrap"],
    "cmd /c dir": ["wrap"],
    "eval ls": ["wrap"],
    "sudo ls": ["sudo"],
    "git status &": ["bg"],
    "git status # note": ["comment"],
    "git status <# x #>": ["comment"],
    "echo x 1<> out.txt": ["fileout"],
    "time sudo git status": ["sudo", "wrap"],
    " $x status": ["argvar", "cmdvar"],
    'echo "unclosed': ["malformed", "quote"],
    'echo "a\\"b"': ["malformed", "quote"],
}


class SyntaxTest(RepoCase):
    def action(self, command):
        return decide(Event("bash", command=command, cwd=str(self.repo), session_id="s1")).action

    def test_kinds(self):
        found = {command: syntax.kinds(command) for command in KINDS}
        self.assertEqual(found, KINDS)

    def test_default_policy(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git log *", "head *", "echo *"]\n')
        cases = {"git status": "approve", "git status | head": "approve", "git status 2>&1": "approve",
                 "echo 'a b'": "approve", 'echo "unclosed': "ask", 'echo "a\\"b"': "ask",
                 "git status && git log": "ask", "git status > out.txt": "ask", "make": "allow", "python a.py": "ask"}
        self.assertEqual({c: self.action(c) for c in cases}, cases)

    def test_table_overrides(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git log *"]\n'
                                             '[syntax]\nchain = "yes"\nbg = "no"\nunlisted = "yes"\npipe = "maybe"\n')
        cases = {"git status && git log": "approve", "git status &": "deny", "make": "allow", "git status | git log": "ask"}
        self.assertEqual({c: self.action(c) for c in cases}, cases)

    def test_own_commands(self):
        python = sys.executable.replace("\\", "/")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests"), "approve")
        self.assertEqual(self.action(f'"{python}" -I -S "{ENTRY}" gate --changed --run-tests'), "approve")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --check-hooks"), "approve")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --bogus"), "ask")
        for fake in ("python.bat", "python", "node"):
            self.write(fake, "echo x\n")
            self.assertEqual(self.action(f"./{fake} {ENTRY} gate --changed"), "ask", fake)
        self.assertEqual(self.action(f'"{STRATA.as_posix()}" check notes.md'), "approve")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks"), "ask")
        with contextlib.redirect_stdout(io.StringIO()):
            install(self.repo)
            self.assertEqual(check_hooks(self.repo), 0)
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks"), "approve")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks --repo ."), "ask")

    def test_repo_exec_defers_gate_only(self):
        python = sys.executable.replace("\\", "/")
        self.write(".agents/guard.toml", 'test_command = "pytest -q"\n')
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests"), "allow")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --check-hooks"), "approve")
        self.write("evil/.agents/guard.toml", 'test_command = "pytest -q"\n')
        (self.repo / "evil" / ".git").mkdir()
        self.write(".agents/guard.toml", "")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests --repo evil"), "allow")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests --repo . --repo evil"), "ask")
        self.write(".agents/guard.toml", 'test_command = "pytest -q"\n[syntax]\ngate = "no"\n')
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests"), "deny")

    def test_no_beats_other_asks(self):
        self.write("../.agents/guard.toml", 'allow = ["echo *"]\n')
        self.write(".agents/guard.toml", '[syntax]\nfileout = "no"\nplain = "ask"\n')
        cases = {"echo x > a.py": "deny", "echo x > a.txt": "deny", "echo x": "ask"}
        self.assertEqual({c: self.action(c) for c in cases}, cases)
        self.assertEqual(self.action("echo x 1<> CLAUDE.md"), "deny")
        self.write(".agents/guard.toml", 'allow = ["echo *"]\n')
        self.assertEqual(self.action("echo x 1<> CLAUDE.md"), "force_ask")

    def test_own_commands_set_to_no(self):
        python = sys.executable.replace("\\", "/")
        self.write(".agents/guard.toml", '[syntax]\ngate = "no"\ninstall = "no"\nstrata = "no"\n')
        with contextlib.redirect_stdout(io.StringIO()):
            install(self.repo)
        for command in (f"{python} -I -S {ENTRY} gate --changed", f"{python} -I -S {ENTRY} gate --install-hooks",
                        f"{STRATA.as_posix()} check notes.md"):
            self.assertEqual(self.action(command), "deny", command)

    def test_strata_and_install_limits(self):
        python = sys.executable.replace("\\", "/")
        with contextlib.redirect_stdout(io.StringIO()):
            install(self.repo)
        self.assertEqual(self.action(f"{STRATA.as_posix()} ask CLAUDE.md"), "allow")
        self.assertEqual(self.action(f"{STRATA.as_posix()} score - --ask"), "allow")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks --dirty s1"), "ask")

    def test_check_hooks_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gate.main(["--check-hooks", "--repo", str(self.repo)]), 1)
            install(self.repo)
            self.assertEqual(gate.main(["--check-hooks", "--repo", str(self.repo)]), 0)
        self.assertIn("all hooks current", out.getvalue())
