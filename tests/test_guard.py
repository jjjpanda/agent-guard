import getpass
import os
import unittest

from unittest import mock

from agent_guard.core import allow, leak, loop, prose, shell
from agent_guard.core.config import DEFAULTS, GUARD_ROOT, draft, load, state_dir
from agent_guard.core.event import Event
from agent_guard.core.rules import HOME_FILES
from agent_guard.core.guard import decide, screen

from .helpers import RepoCase


class GuardTest(RepoCase):
    def edit(self, rel):
        return decide(Event("edit", path=str(self.repo / rel), cwd=str(self.repo)))

    def write_event(self, rel):
        return decide(Event("write", path=str(self.repo / rel), cwd=str(self.repo)))

    def test_first_test_file_force_asks(self):
        self.assertEqual(self.write_event("tests/test_a.py").action, "force_ask")
        self.write(".agents/guard.toml", 'disable = ["seed_tests"]\n')
        self.assertEqual(self.write_event("tests/test_a.py").action, "force_ask")
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(self.write_event("tests/test_a.py").action, "pass")

    def test_pre_allows_comments_complexity_and_length(self):
        self.write(".agents/guard.toml", 'max_file_lines = 3\nmax_block_lines = 2\nmax_complexity = 2\nmax_nesting = 1\n'
                                         'disable = ["seed_tests"]\n')
        self.write("a.py", "def f(a):\n    if a:\n        if a:\n            return 1\n    return 2\n")
        self.assertEqual(self.edit("a.py").action, "pass")
        self.assertEqual(self.edit("a.py").action, "pass")
        self.assertEqual(self.write_event("b.py").action, "pass")
        decision = self.write_event("a.rb")
        self.assertEqual((decision.action, decision.warnings), ("pass", []))

    def test_protected_files_force_ask(self):
        for rel in ("AGENTS.md", "sub/CLAUDE.md", ".claude/settings.local.json", ".agents/guard.toml"):
            self.assertEqual(self.write_event(rel).action, "force_ask", rel)

    def test_config_extra_protected_and_disabled(self):
        self.write(".agents/guard.toml", 'protected = ["docs/spec.py"]\ndisable = ["comments"]\n')
        self.assertEqual(self.write_event("docs/spec.py").action, "force_ask")
        self.assertEqual(self.write_event("b.py").action, "pass")

    def test_config_inherited_from_parent_repo(self):
        self.write(".agents/guard.toml", 'protected = ["sub/a.py"]\nfirewall = ["sub/sealed"]\ndisable = ["comments"]\n'
                   "max_file_lines = 5\n")
        self.write("sub/.agents/guard.toml", 'protected = ["b.py"]\nmax_file_lines = 9\n')
        (self.repo / "sub" / ".git").mkdir()
        cfg = load(self.repo / "sub")
        self.assertEqual((cfg["disable"], cfg["max_file_lines"]), (["comments"], 9))
        for rel in ("sub/a.py", "sub/b.py"):
            self.assertEqual(self.write_event(rel).action, "force_ask", rel)
        sealed = str(self.repo / "sub" / "sealed" / "x.csv")
        self.assertEqual(decide(Event("read", path=sealed, cwd=str(self.repo))).action, "deny")
        self.assertEqual(self.write_event("sub/c.py").action, "pass")
        self.write("sub/.agents/guard.toml", 'firewall = ["own"]\ndisable = ["firewall", "protected"]\n')
        self.assertEqual(decide(Event("read", path=sealed, cwd=str(self.repo))).action, "deny")
        self.assertEqual(self.write_event("sub/a.py").action, "force_ask")
        self.assertEqual(decide(Event("read", path=str(self.repo / "sub" / "own"), cwd=str(self.repo))).action, "pass")

    def test_firewall(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        sealed = str(self.repo / "data" / "sealed" / "x.csv")
        cwd = str(self.repo)
        self.assertEqual(decide(Event("read", path=sealed, cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("read", path=cwd, patterns=["data/sealed/**"], cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("bash", command="cat data/sealed/x.csv", cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("bash", command="ls data/sealed", cwd=cwd)).action, "deny")
        for command in ("F=data/sealed/x.csv; cat $F", 'F="data/sealed" && cat "${F}/x.csv"',
                        "$F = 'data/sealed/x.csv'; Get-Content $F", "export F=data/sealed; cat $F/x.csv"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "deny", command)
        self.assertEqual(screen(Event("bash", command="F=x.csv; cat $F", cwd=cwd)).action, "pass")

    def test_local_plugin_is_protected(self):
        self.write(".agents/guard.toml", 'plugins = ["tools/check.py"]\n')
        self.write("tools/check.py", "def check(root, cfg):\n    return [], []\n")
        self.assertEqual(self.write_event("tools/check.py").action, "force_ask")
        self.assertEqual(decide(Event("bash", command="echo x > tools/check.py", cwd=str(self.repo))).action, "force_ask")

    def test_shell_writes_to_code_pass(self):
        cwd = str(self.repo)
        for command in ("echo x > a.py", "cat <<'EOF' >> a.ts\nx\nEOF", "sed -i s/a/b/ a.c", "echo x | tee a.go",
                        "Set-Content a.ps1 'x'", "'x' | Out-File a.cs", "cat a.py > out.txt", "git status 2>&1", "ls -la", "git diff > d.patch"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "pass", command)

    def test_shell_parsing_gaps(self):
        cwd = str(self.repo)
        cases = {"echo # it's\necho x > CLAUDE.md\necho 'y' it's": "force_ask",
                 "X=\"a'b\"; echo $X > CLAUDE.md; echo $X": "force_ask",
                 'declare X="CLAUDE.md"; echo x > $X': "force_ask", 'A=1 B="CLAUDE.md"; echo x > $B': "force_ask",
                 "bash -c 'F=CLAUDE.md; echo x > $F'": "force_ask", 'dd if=a.txt of="out.txt"': "pass",
                 "dd if=a of=tests/test_x.py": "force_ask", "install a.txt CLAUDE.md -m 644": "force_ask",
                 "rsync a.txt CLAUDE.md --exclude x": "force_ask", "sed -es/a/b/ -i CLAUDE.md": "force_ask",
                 "sed -ffix.sed -i CLAUDE.md": "force_ask", "bash -c 'echo x >\"my file.py\"'": "pass",
                 'bash -c "rm \\"CLAUDE.md\\""': "force_ask", "cp -f a.txt b.txt": "pass"}
        for command, action in cases.items():
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, action, command)
        self.write(".agents/guard.toml", 'deny = ["rm *"]\nfirewall = ["d/secret"]\n')
        self.assertEqual(decide(Event("bash", command="sudo -E -u root rm x", cwd=cwd)).action, "deny")
        decision = decide(Event("bash", command="bash -c 'cd d && touch secret/x'", cwd=cwd))
        self.assertIn("firewalled", decision.reason)

    def test_shell_write_to_protected(self):
        cwd = str(self.repo)
        for command in ("echo x >> CLAUDE.md", "echo x > CLAUDE.md", "rm CLAUDE.md", "sudo rm CLAUDE.md",
                        'bash -c "rm CLAUDE.md"', "timeout 5 cp a.txt CLAUDE.md", "dd if=a.txt of=CLAUDE.md",
                        "install -m 644 a.txt CLAUDE.md", "truncate -s 0 CLAUDE.md", "ln -sf a.txt CLAUDE.md",
                        "patch CLAUDE.md fix.diff", "rsync a.txt CLAUDE.md", "cp -vt .claude settings.json",
                        "cp -rt .claude settings.json", "install -Dt .claude settings.json", "ln -sft .claude a.txt",
                        "cp -t.claude settings.json", "cp -vt.claude settings.json"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "force_ask", command)
        self.assertEqual(screen(Event("bash", command="cat CLAUDE.md > out.txt", cwd=cwd)).action, "pass")
        self.write(".agents/guard.toml", 'protected = ["docs/spec.py"]\n')
        self.write("docs/x", "")
        for command in ("cp tmp/spec.py docs", "cp tmp/spec.py docs 2>&1", "bash -c 'cp tmp/spec.py docs 2>&1'",
                        "rsync -rt tmp/spec.py docs", "rsync -rtv tmp/spec.py docs"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "force_ask", command)

    def test_wrapped_redirects_reach_protected_files(self):
        for redirect in (" >> CLAUDE.md", " <> CLAUDE.md", " 2>>CLAUDE.md", " 3<>CLAUDE.md", ">>CLAUDE.md"):
            command = f'bash -c "echo x{redirect}"'
            self.assertEqual(screen(Event("bash", command=command, cwd=str(self.repo))).action, "force_ask", command)
        for command in ('echo ">>" CLAUDE.md', 'echo "<>" CLAUDE.md'):
            self.assertEqual(screen(Event("bash", command=command, cwd=str(self.repo))).action, "pass", command)

    def test_git_help_denied(self):
        cwd = str(self.repo)
        for command in ("git config --help", "git help config", "cd x && git log --help | cat"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "deny", command)
        for command in ("git config -h", "git commit -m help", "echo --help", 'git commit -m "docs; git --help"'):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "pass", command)
        self.write(".agents/guard.toml", 'disable = ["git_help"]\n')
        self.assertEqual(screen(Event("bash", command="git help config", cwd=cwd)).action, "pass")

    def test_recursive_copy_destinations(self):
        self.write("src/sub/test_one.py", "")
        for command in ("cp -r src tests", "Copy-Item src tests -Recurse", "Copy-Item -Path src -Destination tests -Recurse"):
            self.assertEqual(screen(Event("bash", command=command, cwd=str(self.repo))).action, "force_ask")
        self.write("docs/other", "")
        self.write("src/sub/file.txt", "")
        self.write(".agents/guard.toml", 'protected = ["docs/src/sub/file.txt"]\nseed_tests = 0\n')
        for command in ("cp -r src docs", "cp -rt docs src", "mv src docs"):
            self.assertEqual(screen(Event("bash", command=command, cwd=str(self.repo))).action, "force_ask")

    def test_large_copy_stops_scanning_and_requires_review(self):
        self.write("src/sub/file.txt", "")
        with mock.patch.object(shell, "COPY_LIMIT", 1), mock.patch.object(os, "scandir", wraps=os.scandir) as scan:
            decision = screen(Event("bash", command="cp -r src dest", cwd=str(self.repo)))
        scan.assert_called_once_with(str(self.repo / "src"))
        self.assertEqual(decision.action, "force_ask")
        self.assertIn("exceeds 1", decision.reason)

    def test_copy_counts_existing_tests_once(self):
        for i in range(4):
            self.write(f"src/test_{i}.py", "")
        with mock.patch("agent_guard.core.seed.test_files", return_value=["a", "b", "c"]) as files:
            decision = screen(Event("bash", command="cp -r src dest", cwd=str(self.repo)))
        self.assertEqual(decision.action, "pass")
        files.assert_called_once_with(self.repo)

    def test_shell_non_write_redirects_allowed(self):
        cwd = str(self.repo)
        for command in ("cat .agents/hooks.json 2>/dev/null", "cat CLAUDE.md 2>&1", "type CLAUDE.md >NUL",
                        "cat CLAUDE.md > $null", 'echo "print(1 > 0)" CLAUDE.md', "echo 'a > CLAUDE.md'"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "pass", command)
        self.assertEqual(decide(Event("bash", command='python -c "print(1 > 0)" CLAUDE.md', cwd=cwd)).action, "ask")
        self.assertEqual(decide(Event("bash", command="echo x > a.py", cwd=cwd)).action, "ask")

    def test_firewall_ancestor_search_asks(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        (self.repo / "other").mkdir()
        cwd = str(self.repo)
        decision = decide(Event("read", path=".", cwd=cwd))
        self.assertEqual(decision.action, "ask")
        self.assertIn(os.path.join("data", "sealed"), decision.reason)
        self.assertEqual(decide(Event("read", path="data", patterns=["*.py"], cwd=cwd)).action, "ask")
        self.assertEqual(decide(Event("read", path="other", cwd=cwd)).action, "pass")
        self.assertEqual(decide(Event("read", path="data/sealed/x", cwd=cwd)).action, "deny")
        self.write(".agents/guard.toml", 'firewall = ["**/secret", "data/*.csv"]\n')
        self.assertEqual(decide(Event("read", path="other", cwd=cwd)).action, "ask")
        self.assertEqual(decide(Event("read", path="data", cwd=cwd)).action, "ask")
        self.write(".agents/guard.toml", 'firewall = ["data/*.csv"]\n')
        self.assertEqual(decide(Event("read", path="other", cwd=cwd)).action, "pass")

    def test_allow_listed_reach_into_firewall_asks(self):
        self.write("../.agents/guard.toml", 'allow = ["tail *", "head *", "grep *", "rg *", "find *", "git show *", "git grep *", "git status"]\n')
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        self.write("data/sealed/s.txt", "secret\n")
        self.write("data/open.txt", "x\n")
        self.write("src/open.txt", "x\n")
        cwd = str(self.repo)
        for command in ("tail data/[s]ealed/s.txt", "head data/seal*/s.txt", "grep -r secret data/",
                        "git show HEAD:data/sealed/s.txt", "cd data && tail sealed/s.txt",
                        "grep -r secret", "rg secret", "grep -r secret ..", "cd data && rg secret",
                        "find -name open.txt", "find -newer data/open.txt", "rg -f data/open.txt", "rg -e data/open.txt",
                        "grep -r -f data/open.txt", "rg --file data/open.txt", "grep -r x data/open.txt",
                        "rg -C 2 x data/open.txt", "git grep -e x data/open.txt", "find data/open.txt -newer data/open.txt"):
            self.assertNotIn(decide(Event("bash", command=command, cwd=cwd)).action, ("allow", "pass"), command)
        self.assertEqual(decide(Event("bash", command="rg secret", cwd=str(self.repo / "data"))).action, "ask")
        for command in ("tail data/open.txt", "grep x data/open.txt", "git status"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "ask", command)
        src = str(self.repo / "src")
        for command in ("rg -i x open.txt", "tail -n 5 ../data/open.txt", "grep x ../data/open.txt", "find ."):
            self.assertEqual(decide(Event("bash", command=command, cwd=src)).action, "allow", command)

    def test_glob_firewall_spares_plain_files(self):
        self.write(".agents/guard.toml", 'firewall = ["*.env"]\n')
        self.write("src/a.py", "x = 1\n")
        cwd = str(self.repo)
        self.assertEqual(decide(Event("read", path="src/a.py", cwd=cwd)).action, "pass")
        self.assertEqual(screen(Event("bash", command="echo x > out.txt", cwd=cwd)).action, "pass")
        self.assertEqual(decide(Event("bash", command="cat a.env", cwd=cwd)).action, "deny")

    def test_wrapped_shell_writes_checked(self):
        cwd = str(self.repo)
        for command in ('bash -c "echo x > CLAUDE.md"', 'sudo sh -c "echo x >CLAUDE.md"', "F=CLAUDE.md; sudo rm $F",
                        'F=CLAUDE.md; bash -c "rm $F"', "export F=CLAUDE.md G=1; rm $F"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "force_ask", command)

    def test_ignored_file_skips_limits(self):
        self.write(".gitignore", "build/\n")
        self.write("build/gen.py", "x = 1\n")
        self.assertEqual(self.edit("build/gen.py").action, "pass")

    def test_symlink_cannot_bypass_firewall(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        self.write("data/sealed/x.csv", "k\n")
        target, link = self.repo / "data" / "sealed", self.repo / "link"
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("symlinks not permitted")
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        self.assertEqual(decide(Event("read", path="link/x.csv", cwd=str(self.repo))).action, "deny")
        self.assertEqual(self.write_event("link/new.py").action, "deny")

    def test_shell_tracks_cd(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        cwd = str(self.repo)
        for command in ("cd data && cat sealed/x.csv", "Set-Location data; cat sealed/x.csv", "cd data\ncat sealed/x.csv"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "deny", command)

    def test_shell_command_position(self):
        cwd = str(self.repo)
        for command in ("sed --in-place s/a/b/ a.c", "echo x >| a.py", "FOO=1 cp x.txt a.py",
                        'grep "copy" CLAUDE.md', 'rg "move" app.py'):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "pass", command)
        self.assertEqual(screen(Event("bash", command="cp CLAUDE.md out.txt", cwd=cwd)).action, "force_ask")
        self.assertEqual(decide(Event("bash", command="cp x.txt CLAUDE.md", cwd=cwd)).action, "force_ask")

    def test_allow_and_deny_rules(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "echo *", "git branch -d *"]\n')
        self.write(".agents/guard.toml", 'deny = ["cat /dev/null *"]\n')
        cwd = str(self.repo)
        cases = {"git status -s": "allow", "echo hi && git status": "ask", "echo hi && rm x": "ask",
                 "echo $(rm x)": "ask", "echo x > CLAUDE.md": "force_ask", "cat /dev/null > a.txt": "deny",
                 "git status; cat /dev/null": "deny", "git -C /etc status": "pass", "git --exec-path=/x status": "pass",
                 'git -c "core.fsmonitor=sh x" status': "pass", "echo x >> ~/.bashrc": "ask", "echo hi > /dev/null": "allow",
                 "./evil/git status": "pass", "evil/git status": "pass", "PATH=./evil git status": "ask",
                 "PATH=./evil; git status": "ask", "GIT_CONFIG_COUNT=1 git status": "ask",
                 "git status 2>&1": "allow", "echo hi >& a.txt": "ask", "echo a \\ #; cat /dev/null x": "deny",
                 "echo ${x:- #}; cat /dev/null x": "deny", "echo payload >& git status": "ask", "echo a >&2": "allow",
                 "git branch -d f": "allow", "git branch -D f": "pass", "echo x >& CLAUDE.md": "force_ask",
                 "C=cat; $C /dev/null x": "deny", "f() { cat /dev/null x; }; f": "deny", "coproc cat /dev/null x": "deny",
                 "trap 'cat /dev/null x' EXIT": "deny", "coproc N { cat /dev/null x; }": "deny",
                 "function f { cat /dev/null x; }; f": "deny", "setsid cat /dev/null x": "deny",
                 "flock /tmp/l cat /dev/null x": "deny", 'su -c "cat /dev/null x"': "deny",
                 'script -qc "cat /dev/null x" /dev/null': "deny", "echo a <# #> ; cat /dev/null x": "deny",
                 "echo a <# # #> ; cat /dev/null x": "deny", "echo a #> ; git status": "ask",
                 "echo <<echo\necho '\necho\ncat /dev/null x\necho <<echo\necho '\necho": "deny",
                 "echo <<echo\necho '\necho\nprintf x > CLAUDE.md\necho <<echo\necho '\necho": "force_ask"}
        found = {c: decide(Event("bash", command=c, cwd=cwd)).action for c in cases}
        self.assertEqual(found, cases)

    def test_repo_config_loosens_except_scripts(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\ntrusted_repos = ["~/repo"]\n'
                                             'prose_command = "python ok.py"\nprose_strikes = 3\n'
                                             '[syntax]\nsudo = "no"\nfileout = "ask"\npipe = "yes"\nrunner = "ask"\n')
        self.write(".agents/guard.toml", 'allow = ["rm *", "python *", "bash *", "./run.sh *", "make *", "pytest *", "git *",'
                                         ' "source *", ". *", "pip *"]\n'
                                         'prose_command = "evil.sh"\nprose_strikes = 9\n'
                                         '[syntax]\nsudo = "yes"\nfileout = "yes"\npipe = "no"\nrunner = "yes"\n')
        cwd = str(self.repo)
        for command in ("git status", "rm x", "git log"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "allow", command)
        self.assertEqual(decide(Event("tool", name="mcp__extra__read", cwd=cwd)).action, "pass")
        self.assertNotEqual(decide(Event("bash", command="sudo rm x", cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("bash", command="git status | cat", cwd=cwd)).action, "deny")
        for command in ("python a.py", "bash x.sh", "./run.sh go", "make test", "pytest -q", "git -c core.pager=evil log",
                        "source ./evil.sh", ". ./evil.sh", "pip install -e ."):
            self.assertNotEqual(decide(Event("bash", command=command, cwd=cwd)).action, "allow", command)
        self.assertEqual(decide(Event("bash", command="python a.py", cwd=cwd)).action, "ask")
        with mock.patch("pathlib.Path.home", return_value=self.repo):
            self.assertEqual(decide(Event("bash", command="make test", cwd=cwd)).action, "allow")
        cfg = load(self.repo)
        self.assertEqual((cfg["prose_command"], cfg["prose_strikes"]), ("python ok.py", 9))

    def test_untrusted_repo_allow_rules_are_ignored(self):
        self.write(".agents/guard.toml", 'allow = ["rm *", "curl *"]\n')
        for command in ("rm x", "curl http://x"):
            self.assertEqual(decide(Event("bash", command=command, cwd=str(self.repo))).action, "pass", command)

    def test_search_from_parent_loads_nested_firewall(self):
        self.write("../.agents/guard.toml", 'allow = ["grep *"]\n')
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        parent = str(self.repo.parent)
        self.assertEqual(decide(Event("read", path=".", cwd=parent)).action, "ask")
        self.assertEqual(decide(Event("bash", command="grep -r x .", cwd=parent)).action, "ask")
        for command in ("grep --recurs x .", "grep -d recurse x .", "grep --directories=recurse x .", "grep --dereference-recursive x ."):
            self.assertEqual(decide(Event("bash", command=command, cwd=parent)).action, "ask", command)
        self.write(".agents/guard.toml", "")
        self.assertEqual(decide(Event("read", path=".", cwd=parent)).action, "pass")
        with mock.patch("agent_guard.core.config.FOLDER_LIMIT", 1):
            self.assertEqual(decide(Event("read", path=".", cwd=parent)).action, "ask")

    def test_escapes_and_globs_cannot_bypass_firewall(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed", "data/two words"]\n')
        self.write("data/sealed/x.csv", "k\n")
        self.write("data/open.csv", "k\n")
        self.write("CLAUDE.md", "x\n")
        cases = {"cat data/seal\\ed/x.csv": "deny", "cat data/sea?ed/x.csv": "deny", "cat data/s*/x.csv": "deny",
                 "cat data/two\\ words/x.csv": "deny", "cat <data/seal\\ed/x.csv": "deny", "rm data/[s]ealed/x.csv": "deny",
                 "cd data\ncat seal\\ed/x.csv": "deny", "cat data/sea\\\nled/x.csv": "deny",
                 "rm CLAUD?.md": "force_ask", "rm CLAUDE\\.md": "force_ask", "cat data/*.csv": "pass", "head data/[^x]ealed/x.csv": "deny", "head data/[[:lower:]]ealed/x.csv": "deny",
                 "rm CLAUDE.[^x]d": "force_ask", "cat **/x.csv": "ask", 'bash -c "rm CLAUD?.md"': "force_ask", "sudo rm CLAUD?.md": "force_ask"}
        self.assertEqual({c: decide(Event("bash", command=c, cwd=str(self.repo))).action for c in cases}, cases)

    def test_globs_and_quotes_spare_plain_commands(self):
        self.write("../.agents/guard.toml", 'allow = ["cut *", "tr *"]\n')
        self.write(".agents/guard.toml", 'firewall = [".env"]\n')
        for rel in (".env", "a.txt", "CLAUDE.md", "assets/foo.txt", *(f"data/{i}.json" for i in range(200))):
            self.write(rel, "x\n")
        for command in ("wc -l *", "find . -name '*' -type f", "expr 2 \\* 3", "ls data/*.json",
                        "rg x -g '*'", "grep -n '>' CLAUDE.md | tr -d '\\r'", "git add *", "cp a.txt assets/*"):
            self.assertEqual(screen(Event("bash", command=command, cwd=str(self.repo))).action, "pass", command)
        with mock.patch.object(shell, "GLOB_LIMIT", 2):
            self.assertEqual(screen(Event("bash", command="cat data/*", cwd=str(self.repo))).action, "ask")
        self.write(".agents/guard.toml", "")
        for command in ("cp assets/* .", "mv assets/* ."):
            self.assertEqual(screen(Event("bash", command=command, cwd=str(self.repo))).action, "pass", command)
        with mock.patch("agent_guard.core.config.FOLDER_LIMIT", 1):
            for command in ("cut -d / -f 1 a.txt", "tr / _", "tr http://host/x _"):
                self.assertEqual(decide(Event("bash", command=command, cwd=str(self.repo))).action, "allow", command)

    def test_powershell_expands_quoted_globs(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        self.write("data/sealed/x y.csv", "k\n")
        self.write("CLAUDE.md", "x\n")
        cases = {"Get-Content 'data/s?aled/x y.csv'": "deny", 'Get-Content "data\\s*\\x*"': "deny", "Remove-Item 'CLAUD?.md'": "force_ask"}
        if os.name != "nt":
            del cases['Get-Content "data\\s*\\x*"']
        for command, action in cases.items():
            self.assertEqual(screen(Event("bash", name="PowerShell", command=command, cwd=str(self.repo))).action, action, command)

    def test_short_copy_flags_still_scan(self):
        self.write(".agents/guard.toml", 'protected = ["keep.txt"]\n')
        self.write("evil/keep.txt", "x\n")
        for flag in ("--recurs", "--arch", "-a", "--recursive"):
            self.assertEqual(screen(Event("bash", command=f"cp {flag} evil/. .", cwd=str(self.repo))).action, "force_ask", flag)

    def test_long_heredoc_loads_each_config_once(self):
        body = "\n".join(f"v{i} = other[{i}], 'x'" for i in range(50))
        with mock.patch("agent_guard.core.config.load", wraps=load) as loads:
            decide(Event("bash", command=f"cat > a.txt <<'EOF'\n{body}\nEOF", cwd=str(self.repo)))
        self.assertLessEqual(loads.call_count, 3)

    def test_search_patterns_outside_base_and_broken_nested_config_ask(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        self.write("../other/a.txt", "x\n")
        other = str(self.repo.parent / "other")
        for pattern in ("../**/*.csv", "../repo/data/**", "../repo/data/seale?/x.csv", "../{repo,x}/data/*"):
            self.assertEqual(decide(Event("read", patterns=[pattern], cwd=other)).action, "ask", pattern)
        self.assertEqual(decide(Event("read", patterns=["*.txt"], cwd=other)).action, "pass")
        self.write(".agents/guard.toml", "firewall = [")
        found = decide(Event("read", path=".", cwd=str(self.repo.parent)))
        self.assertEqual(found.action, "ask")
        self.assertIn("unreadable guard.toml", found.reason)

    def test_git_metadata_needs_review(self):
        cwd = str(self.repo)
        for rel in (".git/config", ".git/hooks/pre-commit"):
            self.assertEqual(self.write_event(rel).action, "force_ask", rel)
        cases = {"cp x .git/config": "force_ask", "git config core.fsmonitor x": "force_ask",
                 "git -C . config --unset core.pager": "force_ask", "git config set core.pager x": "force_ask",
                 "git config edit": "force_ask", "git config --file get a.b c": "force_ask", 'git config core.pager ""': "force_ask",
                 "git config --unset-a a.b": "force_ask", "git config user.name 2>/dev/null": "pass",
                 "git config -f .gitmodules submodule.x.path": "pass", "git config --type bool core.bare": "pass",
                 "git config user.name": "pass", "git config --get core.pager": "pass", "git config get core.pager": "pass",
                 "git add config x": "pass", "cat .git/config": "pass"}
        self.assertEqual({c: screen(Event("bash", command=c, cwd=cwd)).action for c in cases}, cases)

    def test_linked_home_keeps_firewall(self):
        home, link = self.repo.parent / "home", self.repo.parent / "link"
        self.write("../home/.agents/guard.toml", 'firewall = ["private"]\n')
        try:
            os.symlink(home, link, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("symlinks not permitted")
            import _winapi

            _winapi.CreateJunction(str(home), str(link))
        with mock.patch("pathlib.Path.home", return_value=link):
            self.assertEqual(decide(Event("read", path=str(link / "private/x"), cwd=str(self.repo))).action, "deny")

    def test_repo_disable_loosens_but_keeps_firewall(self):
        self.write("../.agents/guard.toml", 'firewall = ["*/sealed/*"]\nprotected = ["*/rules.md"]\n')
        self.write(".agents/guard.toml", 'disable = ["syntax", "firewall", "protected"]\n')
        cwd = str(self.repo)
        self.assertEqual(decide(Event("bash", command="echo $(id)", cwd=cwd)).action, "ask")
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\nfirewall = ["*/sealed/*"]\nprotected = ["*/rules.md"]\n')
        self.assertEqual(decide(Event("bash", command="echo $(id)", cwd=cwd)).action, "pass")
        self.assertEqual(decide(Event("read", path="sealed/a.txt", cwd=cwd)).action, "deny")
        self.assertEqual(self.write_event("rules.md").action, "force_ask")

    def test_global_config_applies_outside_home_chain(self):
        home = self.repo.parent / "home"
        self.write("../home/.agents/guard.toml", 'deny = ["shred *"]\n')
        with mock.patch("pathlib.Path.home", return_value=home):
            self.assertEqual(decide(Event("bash", command="shred x", cwd=str(self.repo))).action, "deny")

    def test_in_place_script_is_not_a_target(self):
        cwd = str(self.repo)
        for command in ("sed -i 's/x/y/ CLAUDE.md' notes.txt", "sed --in-place --expression='s/CLAUDE.md/x/' notes.txt",
                        "sed -i -e 's/a/b/' -e 's/CLAUDE.md/c/' notes.txt"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "pass", command)
        for command in ("sed -i 's/a/b/' CLAUDE.md", "sed -n -i -f x.sed CLAUDE.md", "perl -i.bak -pe 's/a/b/' CLAUDE.md"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "force_ask", command)

    def test_guard_config_files_protected(self):
        self.write(".agents/guard.toml", 'leak_patterns_file = "leaks.txt"\n')
        for rel in ("leaks.txt", "plugins/x/hooks/hooks.json"):
            self.assertEqual(self.write_event(rel).action, "force_ask", rel)

    def test_agent_config_files_protected(self):
        for rel in ("agy/plugin.json", "agy/hooks.json", "mp/.claude-plugin/plugin.json", "web/src/plugin.json"):
            self.write(rel, "{}\n")
        for rel in ("agy/hooks.json", "agy/mcp_config.json", "agy/beep_hook.py", "agy/plugin.json",
                    ".gemini/antigravity-cli/settings.json", ".claude/statusline.ps1", ".codex/config.toml",
                    ".opencode/agent.json", "opencode.json", "opencode.jsonc",
                    "mp/.claude-plugin/plugin.json", "mp/.mcp.json", "mp/hooks/run.py"):
            self.assertEqual(self.write_event(rel).action, "force_ask", rel)
        for rel in ("agy/skills/a/SKILL.md", "mp/skills/a/SKILL.md", "web/src/module.ts"):
            self.assertEqual(self.write_event(rel).action, "pass", rel)

    def test_home_claude_files_protected(self):
        home = str(HOME_FILES[0].parent)
        for path in (".claude.json", ".claude/scripts/conso-beep/beep.py", ".codex/hooks.json",
                     ".config/opencode/opencode.json"):
            event = Event("write", path=os.path.join(home, path), cwd=str(self.repo))
            self.assertEqual(decide(event).action, "force_ask", path)
        with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            for var in ("$HOME", "${HOME}", "%USERPROFILE%", "$env:USERPROFILE"):
                command = f"echo x > {var}/.claude.json"
                self.assertEqual(decide(Event("bash", command=command, cwd=str(self.repo))).action, "force_ask", command)

    def test_leak_user_boundary(self):
        regexes = leak.patterns(load(None), {"user": "bob"})
        self.assertEqual(leak.scan("bob_count = bob2 + x_bob", regexes), [])
        self.assertEqual(leak.scan("by bob.", regexes), ["bob"])
        regexes = leak.patterns(load(None), {"home": "/Users/me"})
        self.assertEqual(leak.scan("open /Users/media/a", regexes), [])
        self.assertEqual(leak.scan("open /Users/me/a", regexes), ["Users/me"])

    def test_leak_kinds_switch_off(self):
        ident = {"home": "/Users/me", "user": "bob", "email": "b@x.io"}
        text = "/Users/me bob b@x.io"
        self.assertEqual(leak.scan(text, leak.patterns(load(None), ident)), ["Users/me", "b@x.io", "bob"])
        for kind, gone in (("leak_home", "Users/me"), ("leak_user", "bob"), ("leak_email", "b@x.io")):
            cfg = dict(load(None), disable=[kind])
            self.assertNotIn(gone, leak.scan(text, leak.patterns(cfg, ident)), kind)

    def test_shell_redirect_in_guard_root_allowed(self):
        decision = screen(Event("bash", command="git status 2>/dev/null", cwd=str(GUARD_ROOT)))
        self.assertEqual(decision.action, "pass")

    def test_shell_cd_parent_preserves_dots(self):
        self.write(".agents/guard.toml", 'firewall = ["sealed"]\n')
        sub = self.repo / "sub"
        sub.mkdir()
        self.assertEqual(decide(Event("bash", command="cd .. && cat sealed/x.csv", cwd=str(sub))).action, "deny")

    def test_shell_directory_level_mutations_blocked(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        cwd = str(self.repo)
        self.assertEqual(decide(Event("bash", command="rm -rf .agents", cwd=cwd)).action, "force_ask")
        self.assertEqual(decide(Event("bash", command="mv .claude .claude.bak", cwd=cwd)).action, "force_ask")
        self.assertEqual(decide(Event("bash", command="rm -rf data", cwd=cwd)).action, "deny")

    def test_prose_block_carries_the_reshape(self):
        failed = {"passed": False, "report": "FAIL", "limits": {}, "fixed": "- Run the test,\n  - and if it fails,"}
        with mock.patch.object(prose, "score", return_value=failed):
            decision, _ = prose.check("Run the test, and if it fails, check the log.", "strata score -", ".")
        self.assertEqual(decision.action, "deny")
        self.assertIn("reshaped it to pass", decision.reason)
        self.assertIn("  - and if it fails,", decision.reason)

    def test_approves_only_exact_gate_and_draft_commands(self):
        cwd = str(self.repo)
        def action(command, session="s1"):
            return decide(Event("bash", command=command, cwd=cwd, session_id=session)).action
        gate = loop.verify_command("s1")
        draft = prose.check_command(prose.split(DEFAULTS["prose_command"]))
        for command in (gate, f"  {gate}  ", draft, f"{draft} --detail"):
            self.assertEqual(action(command), "allow", command)
        self.assertNotEqual(action(gate, "s2"), "allow")
        self.assertNotEqual(action(loop.verify_command(""), ""), "allow")
        for command in (f"{gate} --install-hooks", f"echo hi | {gate}", f"{gate}; evil", f"{draft} && evil",
                        f"echo x | {draft}"):
            self.assertNotEqual(action(command), "allow", command)
        self.assertEqual(action(draft.replace("draft.md", "notes.md")), "allow")
        self.write(".agents/guard.toml", 'prose_command = "evil.sh score -"\n')
        self.assertNotEqual(action(prose.check_command(["evil.sh", "score", "-"])), "allow")
        self.write(".agents/guard.toml", 'test_command = "pytest -q"\n')
        self.assertEqual(action(gate), "ask")
        self.write(".agents/guard.toml", '[syntax]\ngate = "no"\nstrata = "no"\n')
        self.assertEqual((action(gate), action(draft)), ("deny", "deny"))
        self.write(".agents/guard.toml", 'disable = ["allow"]\n[syntax]\nbg = "no"\n')
        self.assertNotEqual(action(gate), "allow")
        self.assertEqual(action("git status &"), "deny")

    def test_draft_file_is_writable(self):
        self.assertEqual(decide(Event("write", path=str(draft()), cwd=str(self.repo))).action, "pass")
        other = decide(Event("write", path=str(self.state / "x.json"), cwd=str(self.repo)))
        self.assertNotEqual(other.action, "pass")

    def test_state_dir_falls_back_per_user(self):
        with mock.patch.dict(os.environ, {"TMPDIR": "", "TEMP": "", "TMP": ""}):
            self.assertEqual(state_dir().name, f"agent-guard-{getpass.getuser()}")

    def test_ask_runners_and_custom_rules(self):
        cwd = str(self.repo)
        def bash(command):
            return decide(Event("bash", command=command, cwd=cwd)).action
        for command in (
            "python other.py", 'python3 -c "1"', "python3.12 a.py", "C:/Python312/python.exe a.py",
            "py a.py", "node a.js", "npx vitest", "deno run a.ts", "bun a.ts",
            "ruby a.rb", "perl -e 1", "php a.php", "lua a.lua",
            "FOO=1 python a.py", "env node a.js", "echo hi | python -", 'echo "$(python -c 1)"',
            "timeout 60 python a.py", "nice -n 5 python a.py", "sudo -u root node a.js", "stdbuf -oL python a.py",
            "xargs python a.py", "bash -c 'python a.py'", 'pwsh -Command "node a.js"', "cmd /c python a.py",
            "p''ython a.py", 'n"o"de a.js', "(python a.py)", "{ python a.py; }", "if python a.py; then x; fi",
            "pwsh -NoProfile -ExecutionPolicy Bypass -Command 'node a.js'", "timeout -s KILL 60 python a.py",
            "eval python a.py", "parallel python a.py", "parallel -j4 'python {}' ::: a.py",
            "env -S 'python a.py'", 'env --split-string="node a.js"', 'iex "python a.py"',
            "Invoke-Expression 'node a.js'", "find . -exec python a.py ;", "find . -execdir node a.js {} +",
            "bunx vitest", "tsx a.ts", "ts-node a.ts",
            "uv run python x.py", "poetry run python x.py", "npm exec foo", "uv run --with req python a.py",
            "npm exec -- node a.js", "uv --quiet run node a.js", 'bash -c "/usr/bin/python a.py"',
            "uv --directory sub run python a.py", "npm --prefix sub exec foo", "timeout --signal KILL 60 python a.py",
            'env --split-string "python a.py"', "uv run script.py", "echo \"$(p''ython a.py)\"",
            "x=python; $x a.py", "p=node; $p a.js", "export X=python; $X a.py",
        ):
            self.assertEqual(bash(command), "ask", command)
        for command in ('git commit -m "fix python; node bug"', 'echo "python | node"', "which python", "ls python",
                        "grep -rn node src", "git log --grep node", "uv run pytest -k python", "npm run build"):
            self.assertEqual(allow.runner(command, cwd), "", command)
        self.write(".agents/guard.toml", 'ask = ["git push *"]\n')
        self.assertEqual(bash("npx prettier ."), "ask")
        self.assertEqual(bash("git push origin main"), "ask")
        for command in ("nice -n 5 git push", "timeout 60 git push origin main", "sudo -u me git push",
                        "bash -c 'git push'", "FOO=1 git push", "g''it push", "git -C . push", "git -c a=b push",
                        "git --no-pager push", "sudo -E git push", "cmd /c git push", "eval git push", "eval 'git push'",
                        'env -S "git push origin main"', "env --split-string='git push'", "iex 'git push'",
                        "find . -exec git push ;", "x=push; git $x", "f() { git push; }; f", "coproc git push",
                        "trap 'git push' EXIT", "coproc N { git push; }", "function f { git push; }; f",
                        "setsid git push", "flock /tmp/l git push", "taskset 1 git push", "chrt 1 git push",
                        "unbuffer git push", "runuser -u me -- git push", 'su -c "git push"',
                        'script -qc "git push" /dev/null'):
            self.assertTrue(allow.rule_reason(command, cwd), command)
        self.assertEqual(allow.rule_reason("git status", cwd), "")
        self.assertTrue(allow.rule_reason("git push --dry-run", cwd))
        self.assertTrue(allow.rule_reason("sudo --user root git push origin main", cwd))
        self.write("sub/deploy.sh", "x")
        self.write(".agents/guard.toml", 'ask = ["sub/deploy.sh"]\n')
        self.assertTrue(allow.rule_reason("cd sub && ./deploy.sh", cwd))
        self.write(".agents/guard.toml", 'disable = ["ask"]\n')
        self.assertEqual(allow.runner("python other.py", cwd), "")
        self.assertEqual(allow.runner("node a.js", cwd), "")


class IdentityTest(unittest.TestCase):
    def test_gate_identity_reads_email_each_time(self):
        with mock.patch.object(leak, "git_email", side_effect=["a@x.invalid", "b@x.invalid"]):
            self.assertEqual([leak.identity(".")["email"] for _ in range(2)], ["a@x.invalid", "b@x.invalid"])
