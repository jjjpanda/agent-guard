import contextlib
import io
import sys
from unittest import mock

from agent_guard import gate
from agent_guard.core import allow, prose, syntax
from agent_guard.core.config import DEFAULTS, ENTRY, STRATA, load, trusted_repo
from agent_guard.core.event import Event
from agent_guard.core.guard import decide
from agent_guard.gate.install import check_hooks, install

from .helpers import RepoCase

GATE = allow.guard_command("gate", "--changed", "--run-tests")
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

    def test_quoted_braces_are_data(self):
        for command in ('echo "{rm}"', 'echo "foo{ri}bar"', 'git commit -m "fix{rm}"', "jq '{del}'",
                        "echo 'a{rd}' {x}", "try { echo '{dd}' } catch {}"):
            self.assertEqual(self.action(command), "pass", command)
        for command in ("try { rm 'file' } catch {}", "pwsh -Command 'try { rm x } catch {}'", "echo '{}' | % { rm x }"):
            self.assertEqual(self.action(command), "ask", command)

    def test_quoted_braces_keep_approval(self):
        self.write("../.agents/guard.toml", 'allow = ["grep *"]\n')
        for command in ("grep '{' a.js", 'grep -c "}" a.js', "grep '{' rm"):
            self.assertEqual(self.action(command), "allow", command)

    def test_command_words_do_not_depend_on_files(self):
        self.write("../.agents/guard.toml", 'allow = ["git *"]\ndeny = ["git push *"]\nask = ["git fetch *"]\n')
        for word, expected in (("push", "deny"), ("fetch", "ask"), ("status", "allow")):
            self.assertEqual(self.action(f"git {word}"), expected)
            self.write(word, "")
            self.assertEqual(self.action(f"git {word}"), expected)
        self.write(".agents/guard.toml", 'deny = ["python tools/deploy.py"]\n')
        self.assertEqual(self.action("python ./tools/deploy.py"), "deny")

    def test_shortcuts_respect_ask_and_denials_win(self):
        gate = GATE
        draft = prose.check_command(prose.split(DEFAULTS["prose_command"]))
        self.write("../.agents/guard.toml", 'ask = ["python *", "python3* *"]\n')
        self.assertEqual(self.action(gate), "ask")
        self.write("../.agents/guard.toml", '[syntax]\ngate = "ask"\nstrata = "ask"\n')
        self.assertEqual(self.action(gate), "ask")
        self.assertEqual(self.action(draft), "ask")
        self.write("../.agents/guard.toml", '[syntax]\ngate = "no"\nrunner = "no"\n')
        self.assertEqual(self.action(f"{gate} && echo x"), "deny")
        self.assertEqual(self.action("python app.py && echo x"), "deny")

    def test_trust_is_exact_home_only_and_scoped_to_verification(self):
        gate = GATE
        self.write(".agents/guard.toml", 'trusted_repos = ["~/repo"]\ntest_command = "pytest"\n')
        self.assertEqual(self.action(gate), "ask")
        for entries in ('"~/repo"', '["repo"]', '["~"]', '["~/repo/*"]'):
            self.write("../.agents/guard.toml", f"trusted_repos = {entries}\n")
            self.assertEqual(self.action(gate), "ask")
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo/./"]\n[syntax]\nrunner = "ask"\n')
        self.assertEqual(self.action(gate), "allow")
        self.assertEqual(self.action("python other.py"), "ask")
        self.git("init", "-q", "child")
        self.write("child/.agents/guard.toml", 'trusted_repos = ["~/repo/child"]\nroot = "~/repo"\n')
        gate = f"{gate} --repo child"
        self.assertEqual(self.action(gate), "ask")
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo", "~/repo/child"]\n')
        self.assertEqual(self.action(gate), "allow")

    def test_linked_worktree_inherits_trust(self):
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.write("a.py", "")
        self.commit()
        tree, forged = self.repo.parent / "tree", self.repo.parent / "forged"
        self.git("worktree", "add", "-q", str(tree))
        self.assertTrue(trusted_repo(load(tree)))
        forged.mkdir()
        (forged / ".git").write_text((tree / ".git").read_text(encoding="utf-8"), encoding="utf-8")
        self.assertFalse(trusted_repo(load(forged)))
        self.write("../.agents/guard.toml", "")
        self.assertFalse(trusted_repo(load(tree)))

    def test_auto_detected_execution_requires_approval(self):
        gate = GATE
        static = gate.removesuffix(" --run-tests")
        for path, content in (("package.json", '{"scripts":{"test":"node test.js"}}'), ("tests/test_x.py", ""),
                              ("Cargo.toml", ""), ("go.mod", "")):
            marker = self.write(path, content)
            self.assertEqual(self.action(gate), "ask", path)
            self.assertEqual(self.action(static), "allow", path)
            marker.unlink()
        self.write("eslint.config.js", "")
        self.write("app.js", "")
        self.assertEqual(self.action(static), "ask")
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(self.action(static), "allow")

    def test_default_policy(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git log *", "head *", "echo *"]\n')
        cases = {"git status": "allow", "git status | head": "allow", "git status 2>&1": "allow",
                 "echo 'a b'": "allow", 'echo "unclosed': "pass", 'echo "a\\"b"': "pass",
                 "git status && git log": "allow", "git status > out.txt": "pass", "make": "pass", "python a.py": "pass"}
        self.assertEqual({c: self.action(c) for c in cases}, cases)

    def test_chain_takes_the_strictest_piece(self):
        self.write("../.agents/guard.toml", 'allow = ["git *", "echo *"]\nask = ["git push *"]\ndeny = ["git reset *"]\n')
        pieces = {"git log": "allow", "make": "pass", "git push": "ask", "python a.py": "pass", "echo $HOME": "pass",
                  "echo x > a.txt": "pass", "git reset": "deny"}
        for joiner in (" && ", " || ", "; ", "\n"):
            for piece, expected in pieces.items():
                for command in (f"git status{joiner}{piece}", f"{piece}{joiner}git status"):
                    self.assertEqual(self.action(command), expected, command)
            self.assertEqual(self.action(f"git push{joiner}make{joiner}git reset"), "deny")
            self.assertEqual(self.action(f"make{joiner}git push"), "ask")

    def test_prompt_explains_which_setting_applies(self):
        self.write("../.agents/guard.toml", 'allow = ["git status"]\n[syntax]\nplain = "ask"\nunlisted = "ask"\nrunner = "ask"\n')
        self.write(".agents/guard.toml", 'test_command = "pytest"\n')
        for command, detail in (("git status", "allow-listed"), ("python app.py", "python is not allow-listed"),
                                ("ls", "missing from the allow list"), (GATE, "trusted_repos")):
            decision = decide(Event("bash", command=command, cwd=str(self.repo), session_id="s1"))
            self.assertEqual(decision.action, "ask")
            self.assertIn(detail, decision.reason)
            self.assertIn("guard.toml", decision.reason)

    def test_table_overrides(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git log *"]\n'
                                             '[syntax]\nchain = "yes"\nbg = "no"\nunlisted = "yes"\npipe = "maybe"\n')
        cases = {"git status && git log": "allow", "git status &": "deny", "make": "pass", "git status | git log": "ask"}
        self.assertEqual({c: self.action(c) for c in cases}, cases)

    def test_freeze_commands_run_without_a_prompt(self):
        self.write("../.agents/guard.toml", 'firewall = ["sealed"]\n')
        guard = allow.guard_command
        cases = {guard("freezes"): "allow", guard("report", 3, "~/.agents/state/notes/a.md"): "allow",
                 guard("freezes", "x"): "pass", guard("report", 3): "pass", guard("other"): "pass",
                 guard("report", 3, "~/sealed/a.md"): "deny", guard("report", 3, "~/.ssh/id"): "ask",
                 guard("freezes") + " && rm x": "ask"}
        self.assertEqual({command: self.action(command) for command in cases}, cases)

    def test_own_commands(self):
        self.write("../.agents/guard.toml", '[syntax]\nrunner = "ask"\n')
        python = sys.executable.replace("\\", "/")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests"), "allow")
        self.assertEqual(self.action(f'"{python}" -I -S "{ENTRY}" gate --changed --run-tests'), "allow")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --check-hooks"), "allow")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --bogus"), "ask")
        for fake in ("python.bat", "python", "node"):
            self.write(fake, "echo x\n")
            self.assertEqual(self.action(f"./{fake} {ENTRY} gate --changed"), "ask", fake)
        self.assertEqual(self.action(f'"{STRATA.as_posix()}" check notes.md'), "allow")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks"), "ask")
        with contextlib.redirect_stdout(io.StringIO()):
            install(self.repo)
            self.assertEqual(check_hooks(self.repo), 0)
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks"), "allow")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks --repo ."), "ask")

    def test_own_commands_from_the_guards_venv(self):
        self.write("../.agents/guard.toml", 'allow = ["python *"]\n[syntax]\nrunner = "ask"\n')
        other = self.write("bin/python3", "")
        venv = f"{STRATA.parent.as_posix()}/python"
        with mock.patch.object(sys, "executable", "C:/hook/python.exe"):
            for python in (venv, venv + "3", *([venv + ".exe"] if STRATA.suffix else [])):
                self.assertEqual(self.action(f'{python} -I -S "{ENTRY}" team take --as codex'), "allow", python)
            for command in (f"{other.as_posix()} -I -S {ENTRY} team take --as codex", f"{venv} -I -S other.py team take",
                            f"{venv} -c pass", f"{STRATA.parent.as_posix()}/node {ENTRY} team take",
                            f"{venv} -I -S {ENTRY} team start 1", f"{venv} -I -S {ENTRY} team head 1 codex-0001"):
                self.assertEqual(self.action(command), "ask", command)

    def test_a_linked_venv_python_does_not_trust_its_target(self):
        system, venv = self.write("system/python3", ""), self.repo / "venv"
        venv.mkdir()
        try:
            (venv / "python").symlink_to(system)
        except OSError:
            self.skipTest("links not permitted")
        with mock.patch.object(sys, "executable", "C:/hook/python.exe"), mock.patch.object(syntax, "STRATA", venv / "strata"):
            self.assertTrue(syntax.interpreter((venv / "python").as_posix(), str(self.repo)))
            self.assertFalse(syntax.interpreter(system.as_posix(), str(self.repo)))

    def test_repo_exec_requires_confirmation(self):
        self.write("../.agents/guard.toml", '[syntax]\nrunner = "ask"\n')
        python = sys.executable.replace("\\", "/")
        self.write(".agents/guard.toml", 'test_command = "pytest -q"\n')
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests"), "ask")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --check-hooks"), "allow")
        self.write("evil/.agents/guard.toml", 'test_command = "pytest -q"\n')
        self.git("init", "-q", "evil")
        self.write(".agents/guard.toml", "")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests --repo evil"), "ask")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests --repo . --repo evil"), "ask")
        self.write(".agents/guard.toml", 'test_command = "pytest -q"\n[syntax]\ngate = "no"\n')
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --changed --run-tests"), "deny")

    def test_stray_git_folder_cannot_split_off_untrusted_tests(self):
        python = sys.executable.replace("\\", "/")
        self.write("tests/test_x.py", "")
        (self.repo / "sub" / ".git").mkdir(parents=True)
        self.assertEqual(self.action(GATE), "ask")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --repo sub --changed --run-tests"), "ask")

    def test_untrusted_repo_cannot_loosen_syntax(self):
        self.write("../.agents/guard.toml", 'allow = ["echo *"]\n')
        self.write(".agents/guard.toml", '[syntax]\nargvar = "yes"\n')
        self.assertEqual(self.action("echo $HOME"), "pass")
        self.write("../.agents/guard.toml", 'allow = ["echo *"]\ntrusted_repos = ["~/repo"]\n')
        self.assertEqual(self.action("echo $HOME"), "allow")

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
        self.write("../.agents/guard.toml", '[syntax]\nrunner = "ask"\n')
        python = sys.executable.replace("\\", "/")
        with contextlib.redirect_stdout(io.StringIO()):
            install(self.repo)
        self.assertEqual(self.action(f"{STRATA.as_posix()} ask CLAUDE.md"), "pass")
        self.assertEqual(self.action(f"{STRATA.as_posix()} score - --ask"), "pass")
        self.assertEqual(self.action(f"{python} -I -S {ENTRY} gate --install-hooks --repo ."), "ask")

    def test_redirects_do_not_bypass_or_block_rules(self):
        self.write("../.agents/guard.toml", 'allow = ["git *"]\ndeny = ["git status"]\n')
        for command in ("git status 2>&1", "git status > /dev/null", "git status < /dev/null"):
            self.assertEqual(self.action(command), "deny", command)
        self.write("../.agents/guard.toml", 'allow = ["git *"]\n')
        self.assertEqual(self.action("git status > out.txt"), "pass")
        self.write("../.agents/guard.toml", 'allow = ["git status"]\n')
        self.assertEqual(self.action("git status 2>&1"), "allow")
        self.assertNotEqual(self.action("> /dev/null"), "allow")

    def test_untrusted_disable_ask_keeps_home_runner_policy(self):
        self.write("../.agents/guard.toml", '[syntax]\nrunner = "no"\n')
        self.write(".agents/guard.toml", 'disable = ["ask"]\n')
        self.assertEqual(self.action("python a.py"), "deny")

    def test_check_hooks_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gate.main(["--check-hooks", "--repo", str(self.repo)]), 1)
            install(self.repo)
            self.assertEqual(gate.main(["--check-hooks", "--repo", str(self.repo)]), 0)
        self.assertIn("all hooks current", out.getvalue())
