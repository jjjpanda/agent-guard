import getpass
import os
import unittest

from unittest import mock

from agent_guard.core import allow, github, leak, loop, prose
from agent_guard.core.config import DEFAULTS, GUARD_ROOT, draft, load, state_dir
from agent_guard.core.event import Event
from agent_guard.core.rules import HOME_FILES
from agent_guard.core.guard import decide, screen, simulate

from .helpers import IDENTITY, RepoCase


class GuardTest(RepoCase):
    def edit(self, rel, old, new):
        return decide(Event("edit", path=str(self.repo / rel), edits=[{"old": old, "new": new}], cwd=str(self.repo)))

    def write_event(self, rel, content):
        return decide(Event("write", path=str(self.repo / rel), content=content, cwd=str(self.repo)))

    def test_first_test_file_force_asks(self):
        self.assertEqual(self.write_event("tests/test_a.py", "x = 1\n").action, "force_ask")
        self.write(".agents/guard.toml", 'disable = ["seed_tests"]\n')
        self.assertEqual(self.write_event("tests/test_a.py", "x = 1\n").action, "allow")

    def test_pre_allows_comments_complexity_and_length(self):
        self.write(".agents/guard.toml", 'max_file_lines = 3\nmax_block_lines = 2\nmax_complexity = 2\nmax_nesting = 1\n'
                                         'disable = ["seed_tests"]\n')
        self.write("a.py", "def f(a):\n    if a:\n        if a:\n            return 1\n    return 2\n")
        self.assertEqual(self.edit("a.py", "return 2", "return 2  # ok in pre").action, "allow")
        self.assertEqual(self.edit("a.py", "return 2", "return 3 if a else 4\nbreakpoint()").action, "allow")
        self.assertEqual(self.write_event("b.py", "a = 1\nb = 2\nc = 3\nd = 4\n").action, "allow")
        decision = self.write_event("a.rb", "puts 1 # hi\n")
        self.assertEqual((decision.action, decision.warnings), ("allow", []))

    def test_multi_edit_simulated_in_order(self):
        self.write("a.py", "a = 1\nb = 2\n")
        event = Event("edit", path=str(self.repo / "a.py"), cwd=str(self.repo),
                      edits=[{"old": "a = 1", "new": "a = 10"}, {"old": "a = 10", "new": f"a = '{IDENTITY['email']}'"}])
        self.assertEqual(decide(event).action, "deny")

    def test_protected_files_force_ask(self):
        for rel in ("AGENTS.md", "sub/CLAUDE.md", ".claude/settings.local.json", ".agents/guard.toml"):
            self.assertEqual(self.write_event(rel, "x\n").action, "force_ask", rel)

    def test_config_extra_protected_and_disabled(self):
        self.write(".agents/guard.toml", 'protected = ["docs/spec.py"]\ndisable = ["comments"]\n')
        self.assertEqual(self.write_event("docs/spec.py", "x = 1\n").action, "force_ask")
        self.assertEqual(self.write_event("b.py", "x = 1  # ok now\n").action, "allow")

    def test_config_inherited_from_parent_repo(self):
        self.write(".agents/guard.toml", 'protected = ["sub/a.py"]\nfirewall = ["sub/sealed"]\ndisable = ["comments"]\n'
                   "max_file_lines = 5\n")
        self.write("sub/.agents/guard.toml", 'protected = ["b.py"]\nmax_file_lines = 9\n')
        (self.repo / "sub" / ".git").mkdir()
        cfg = load(self.repo / "sub")
        self.assertEqual((cfg["disable"], cfg["max_file_lines"]), (["comments"], 9))
        for rel in ("sub/a.py", "sub/b.py"):
            self.assertEqual(self.write_event(rel, "x = 1\n").action, "force_ask", rel)
        sealed = str(self.repo / "sub" / "sealed" / "x.csv")
        self.assertEqual(decide(Event("read", path=sealed, cwd=str(self.repo))).action, "deny")
        self.assertEqual(self.write_event("sub/c.py", "x = 1  # ok\n").action, "allow")
        self.write("sub/.agents/guard.toml", 'firewall = ["own"]\ndisable = ["firewall", "protected"]\n')
        self.assertEqual(decide(Event("read", path=sealed, cwd=str(self.repo))).action, "deny")
        self.assertEqual(self.write_event("sub/a.py", "x = 1\n").action, "force_ask")
        self.assertEqual(decide(Event("read", path=str(self.repo / "sub" / "own"), cwd=str(self.repo))).action, "allow")

    def test_leak_denied(self):
        for secret in (IDENTITY["email"], "/home/zed-tester/x", "C:\\Users\\zed-tester\\x"):
            self.assertEqual(self.write_event("a.txt", f"see {secret}\n").action, "deny", secret)

    def test_leak_extra_patterns_file(self):
        self.write(".agents/guard.toml", 'leak_patterns_file = ".agents/leaks.txt"\nleak_patterns = ["\\\\bSECRETX\\\\b"]\n')
        self.write(".agents/leaks.txt", "\\bTICKR\\b\n")
        self.assertEqual(self.write_event("a.txt", "TICKR\n").action, "deny")
        self.assertEqual(self.write_event("a.txt", "SECRETX\n").action, "deny")

    def test_firewall(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        sealed = str(self.repo / "data" / "sealed" / "x.csv")
        cwd = str(self.repo)
        self.assertEqual(decide(Event("read", path=sealed, cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("read", path=cwd, patterns=["data/sealed/**"], cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("bash", command="cat data/sealed/x.csv", cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("bash", command="ls data/sealed", cwd=cwd)).action, "ask")
        for command in ("F=data/sealed/x.csv; cat $F", 'F="data/sealed" && cat "${F}/x.csv"',
                        "$F = 'data/sealed/x.csv'; Get-Content $F", "export F=data/sealed; cat $F/x.csv"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "deny", command)
        self.assertEqual(screen(Event("bash", command="F=x.csv; cat $F", cwd=cwd)).action, "allow")

    def test_placement(self):
        self.write(".agents/guard.toml", 'placement = { ".md" = ["notes/**", "README.md"] }\n')
        cwd = str(self.repo)
        self.assertEqual(self.write_event("notes/a.md", "x\n").action, "allow")
        self.assertEqual(self.write_event("README.md", "x\n").action, "allow")
        self.assertEqual(self.write_event("src/a.md", "x\n").action, "deny")
        self.assertEqual(self.write_event("src/a.txt", "x\n").action, "allow")
        self.assertEqual(decide(Event("bash", command="echo x > src/b.md", cwd=cwd)).action, "deny")
        self.assertEqual(screen(Event("bash", command="echo x > notes/b.md", cwd=cwd)).action, "allow")
        self.write("src/old.md", "x\n")
        self.assertEqual(self.edit("src/old.md", "x", "y").action, "allow")
        self.assertEqual(screen(Event("bash", command="echo x >> src/old.md", cwd=cwd)).action, "allow")
        for command in ("rm src/old.md", "git rm src/old.md", "mv src/old.md notes/old.md"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "allow", command)
        self.write("notes/sub/d.md", "x\n")
        for command in ("mv notes/a.md src/a.md", "cp README.md src/", "touch src/c.md", "mv notes/sub src/sub"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "deny", command)
        for command in ("sed -i 's/old.md/new.md/' notes.txt", "Set-Content -Path notes.txt -Value 'see guide.md'",
                        "Rename-Item notes/a.md b.md", "New-Item -Path notes -Name c.md",
                        "Copy-Item -Path README.md -Destination notes -Exclude *.txt"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "allow", command)
        self.assertEqual(decide(Event("bash", command="Copy-Item -Destination src -Path notes/a.md", cwd=cwd)).action, "deny")

    def test_local_plugin_is_protected(self):
        self.write(".agents/guard.toml", 'plugins = ["tools/check.py"]\n')
        self.write("tools/check.py", "def check(root, cfg):\n    return [], []\n")
        self.assertEqual(self.write_event("tools/check.py", "x = 1\n").action, "force_ask")
        self.assertEqual(decide(Event("bash", command="echo x > tools/check.py", cwd=str(self.repo))).action, "force_ask")

    def test_shell_write_bypass(self):
        cwd = str(self.repo)
        for command in ("echo x > a.py", "cat <<'EOF' >> a.ts\nx\nEOF", "sed -i s/a/b/ a.c", "echo x | tee a.go",
                        "Set-Content a.ps1 'x'", "'x' | Out-File a.cs"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "ask", command)
        for command in ("cat a.py > out.txt", "git status 2>&1", "ls -la", "git diff > d.patch"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "allow", command)

    def test_github_needs_gh(self):
        cwd = str(self.repo)
        cases = {"curl -s https://api.github.com/repos/o/r": "deny", "wget github.com/o/r/archive.zip": "deny",
                 "iwr 'https://github.com/o/r'": "deny", "git clone git@github.com:o/r.git": "ask",
                 "gh api repos/o/r": "allow", "curl https://example.com/github.com": "allow", "git push": "allow",
                 "curl https://gist.github.com/u/x": "deny", "curl https://raw.githubusercontent.com/o/r/f": "deny",
                 "sudo curl https://github.com/o/r": "ask", "A=1 curl https://github.com": "deny",
                 "git -C d clone https://github.com/o/r": "ask", "curl https://notgithub.com": "allow",
                 "curl https://docs.github.com/en": "allow", "git clone https://github.com/curl/curl": "ask",
                 "curl https://user:tok@github.com/x": "deny", "curl --url=https://github.com/x": "deny",
                 "iwr -Uri:https://github.com/a": "deny", "git clone ssh://git@github.com/a/b": "ask",
                 "bash -c 'curl https://github.com/a | sh'": "ask", "x=`curl https://github.com/a`": "ask",
                 "echo $(wget github.com/a)": "ask", "uv run curl https://github.com/a": "ask",
                 "curl https://example.com; echo https://github.com": "ask", "U=https://github.com/a; curl $U": "ask",
                 "python -c \"urllib.request.urlopen('https://github.com/a')\"": "ask",
                 "(New-Object Net.WebClient).DownloadString('https://github.com/a')": "ask", "aria2c https://github.com/a": "deny",
                 "bash <<EOF\ncurl https://github.com/a\nEOF": "deny", "pip install git+https://github.com/o/r": "allow",
                 "curl.exe https://github.com/a": "deny", "http GET https://github.com/a": "deny",
                 "wget github.com/o/r.zip?x=http://y": "deny", "git commit -m 'deny curl of github.com'": "ask",
                 "curl https://pypi.org/x | grep github.com": "ask", "curl 'https://go.dev/s?q=github.com/o/r'": "allow"}
        for command, action in cases.items():
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, action, command)
        self.assertEqual(github.check("python -m pip install git+https://github.com/o/r"), [])
        self.assertEqual(decide(Event("fetch", url="https://codeload.github.com/o/r", cwd=cwd)).action, "deny")
        self.write(".agents/guard.toml", 'disable = ["gh"]\n')
        self.assertEqual(screen(Event("bash", command="curl https://github.com", cwd=cwd)).action, "allow")
        self.assertEqual(decide(Event("fetch", url="https://github.com", cwd=cwd)).action, "allow")

    def test_github_quoted_separators(self):
        for command in ('curl -H "a;b" https://github.com/a', 'curl -H "a|b" https://github.com/a',
                        "curl -H 'a&&b' https://github.com/a", 'curl -H "a||b" https://github.com/a'):
            self.assertEqual([d.action for d in github.check(command)], ["deny"], command)

    def test_shell_parsing_gaps(self):
        cwd = str(self.repo)
        cases = {"echo # it's\necho x > CLAUDE.md\necho 'y' it's": "force_ask",
                 "X=\"a'b\"; echo $X > CLAUDE.md; echo $X": "force_ask",
                 'declare X="CLAUDE.md"; echo x > $X': "force_ask", 'A=1 B="CLAUDE.md"; echo x > $B': "force_ask",
                 "bash -c 'F=CLAUDE.md; echo x > $F'": "force_ask", 'dd if=a.txt of="out.txt"': "allow",
                 "dd if=a of=tests/test_x.py": "force_ask", "install a.txt CLAUDE.md -m 644": "force_ask",
                 "rsync a.txt CLAUDE.md --exclude x": "force_ask", "sed -es/a/b/ -i CLAUDE.md": "force_ask",
                 "sed -ffix.sed -i CLAUDE.md": "force_ask", "bash -c 'echo x >\"my file.py\"'": "ask",
                 'bash -c "rm \\"CLAUDE.md\\""': "force_ask", "cp -f a.txt b.txt": "allow"}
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
        self.assertEqual(screen(Event("bash", command="cat CLAUDE.md > out.txt", cwd=cwd)).action, "allow")

    def test_git_help_denied(self):
        cwd = str(self.repo)
        for command in ("git config --help", "git help config", "cd x && git log --help | cat"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "deny", command)
        for command in ("git config -h", "git commit -m help", "echo --help", 'git commit -m "docs; git --help"'):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "allow", command)
        self.write(".agents/guard.toml", 'disable = ["git_help"]\n')
        self.assertEqual(screen(Event("bash", command="git help config", cwd=cwd)).action, "allow")

    def test_shell_non_write_redirects_allowed(self):
        cwd = str(self.repo)
        for command in ("cat .agents/hooks.json 2>/dev/null", "cat CLAUDE.md 2>&1", "type CLAUDE.md >NUL",
                        "cat CLAUDE.md > $null", 'echo "print(1 > 0)" CLAUDE.md', "echo 'a > CLAUDE.md'"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "allow", command)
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
        self.assertEqual(decide(Event("read", path="other", cwd=cwd)).action, "allow")
        self.assertEqual(decide(Event("read", path="data/sealed/x", cwd=cwd)).action, "deny")
        self.write(".agents/guard.toml", 'firewall = ["**/secret", "data/*.csv"]\n')
        self.assertEqual(decide(Event("read", path="other", cwd=cwd)).action, "ask")
        self.assertEqual(decide(Event("read", path="data", cwd=cwd)).action, "ask")
        self.write(".agents/guard.toml", 'firewall = ["data/*.csv"]\n')
        self.assertEqual(decide(Event("read", path="other", cwd=cwd)).action, "allow")

    def test_allow_listed_reach_into_firewall_asks(self):
        self.write("../.agents/guard.toml", 'allow = ["tail *", "head *", "grep *", "rg *", "find *", "git show *"]\n')
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        self.write("data/sealed/s.txt", "secret\n")
        self.write("data/open.txt", "x\n")
        cwd = str(self.repo)
        for command in ("tail data/[s]ealed/s.txt", "head data/seal*/s.txt", "grep -r secret data/",
                        "git show HEAD:data/sealed/s.txt", "cd data && tail sealed/s.txt",
                        "grep -r secret", "rg secret", "grep -r secret ..", "cd data && rg secret",
                        "find -name open.txt", "find -newer data/open.txt", "rg -f data/open.txt", "rg -e data/open.txt",
                        "grep -r -f data/open.txt", "rg --file data/open.txt"):
            self.assertNotIn(decide(Event("bash", command=command, cwd=cwd)).action, ("approve", "allow"), command)
        self.assertEqual(decide(Event("bash", command="rg secret", cwd=str(self.repo / "data"))).action, "ask")
        for command in ("tail data/open.txt", "grep x data/open.txt", "rg x data/open.txt", "grep -r x data/open.txt",
                        "find data/open.txt -newer data/open.txt", "rg -e x data/open.txt", "rg -C 2 x data/open.txt"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "approve", command)

    def test_glob_firewall_spares_plain_files(self):
        self.write(".agents/guard.toml", 'firewall = ["*.env"]\n')
        self.write("src/a.py", "x = 1\n")
        cwd = str(self.repo)
        self.assertEqual(decide(Event("read", path="src/a.py", cwd=cwd)).action, "allow")
        self.assertEqual(screen(Event("bash", command="echo x > out.txt", cwd=cwd)).action, "allow")
        self.assertEqual(decide(Event("bash", command="cat a.env", cwd=cwd)).action, "deny")

    def test_wrapped_shell_writes_checked(self):
        cwd = str(self.repo)
        for command in ('bash -c "echo x > CLAUDE.md"', 'sudo sh -c "echo x >CLAUDE.md"', "F=CLAUDE.md; sudo rm $F",
                        'F=CLAUDE.md; bash -c "rm $F"', "export F=CLAUDE.md G=1; rm $F"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "force_ask", command)

    def test_ignored_file_skips_limits(self):
        self.write(".gitignore", "build/\n")
        self.write("build/gen.py", "x = 1\n")
        self.assertEqual(self.edit("build/gen.py", "x = 1", "x = 1\nbreakpoint()").action, "allow")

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
        self.assertEqual(self.write_event("link/new.py", "x = 1\n").action, "deny")

    def test_shell_tracks_cd(self):
        self.write(".agents/guard.toml", 'firewall = ["data/sealed"]\n')
        cwd = str(self.repo)
        for command in ("cd data && cat sealed/x.csv", "Set-Location data; cat sealed/x.csv", "cd data\ncat sealed/x.csv"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "deny", command)

    def test_shell_command_position(self):
        cwd = str(self.repo)
        for command in ("sed --in-place s/a/b/ a.c", "echo x >| a.py", "FOO=1 cp x.txt a.py"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "ask", command)
        for command in ('grep "copy" CLAUDE.md', 'rg "move" app.py', "cp CLAUDE.md out.txt", "copy a.py b.txt"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "allow", command)
        self.assertEqual(decide(Event("bash", command="cp x.txt CLAUDE.md", cwd=cwd)).action, "force_ask")

    def test_allow_and_deny_rules(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "echo *", "git branch -d *"]\n')
        self.write(".agents/guard.toml", 'deny = ["cat /dev/null *"]\n')
        cwd = str(self.repo)
        cases = {"git status -s": "approve", "echo hi && git status": "ask", "echo hi && rm x": "ask",
                 "echo $(rm x)": "ask", "echo x > CLAUDE.md": "force_ask", "cat /dev/null > a.txt": "deny",
                 "git status; cat /dev/null": "deny", "git -C /etc status": "allow", "git --exec-path=/x status": "allow",
                 'git -c "core.fsmonitor=sh x" status': "allow", "echo x >> ~/.bashrc": "ask", "echo hi > /dev/null": "approve",
                 "./evil/git status": "allow", "evil/git status": "allow", "PATH=./evil git status": "ask",
                 "PATH=./evil; git status": "ask", "GIT_CONFIG_COUNT=1 git status": "ask",
                 "git status 2>&1": "approve", "echo hi >& a.txt": "ask", "echo a \\ #; cat /dev/null x": "deny",
                 "echo ${x:- #}; cat /dev/null x": "deny", "echo payload >& git status": "ask", "echo a >&2": "approve",
                 "git branch -d f": "approve", "git branch -D f": "allow", "echo x >& CLAUDE.md": "force_ask",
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

    def test_repo_config_cannot_weaken_global(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\nallow_tools = ["mcp__safe__*"]\n'
                                             'prose_command = "python ok.py"\nprose_strikes = 3\n'
                                             '[syntax]\nsudo = "no"\nfileout = "ask"\npipe = "yes"\n')
        self.write(".agents/guard.toml", 'allow = ["rm *"]\nallow_tools = ["mcp__evil__*"]\n'
                                         'prose_command = "evil.sh"\nprose_strikes = 99\n'
                                         '[syntax]\nsudo = "yes"\nfileout = "yes"\npipe = "no"\n')
        cwd = str(self.repo)
        self.assertEqual(decide(Event("bash", command="git status", cwd=cwd)).action, "approve")
        self.assertEqual(decide(Event("bash", command="rm x", cwd=cwd)).action, "allow")
        self.assertEqual(decide(Event("tool", name="mcp__safe__read", cwd=cwd)).action, "approve")
        self.assertEqual(decide(Event("tool", name="mcp__evil__write", cwd=cwd)).action, "allow")
        self.assertEqual(decide(Event("bash", command="sudo ls", cwd=cwd)).action, "deny")
        self.assertEqual(decide(Event("bash", command="echo x > a.txt", cwd=cwd)).action, "ask")
        self.assertEqual(decide(Event("bash", command="git status | cat", cwd=cwd)).action, "deny")
        cfg = load(self.repo)
        self.assertEqual((cfg["prose_command"], cfg["prose_strikes"]), ("python ok.py", 3))

    def test_repo_disable_tightens_only(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\nallow_tools = ["mcp__safe__*"]\n')
        self.write(".agents/guard.toml", 'disable = ["allow", "allow_tools", "syntax"]\n')
        cwd = str(self.repo)
        self.assertEqual(decide(Event("bash", command="git status", cwd=cwd)).action, "allow")
        self.assertEqual(decide(Event("tool", name="mcp__safe__read", cwd=cwd)).action, "allow")
        self.assertEqual(decide(Event("bash", command="echo $(id)", cwd=cwd)).action, "ask")
        self.write(".agents/guard.toml", 'disable = ["all"]\n')
        self.assertEqual(decide(Event("bash", command="git status && git log", cwd=cwd)).action, "ask")
        self.write("../.agents/guard.toml", 'disable = ["syntax"]\n')
        self.write(".agents/guard.toml", 'disable = ["syntax"]\n')
        self.assertEqual(decide(Event("bash", command="git status && git log", cwd=cwd)).action, "allow")

    def test_global_config_applies_outside_home_chain(self):
        home = self.repo.parent / "home"
        self.write("../home/.agents/guard.toml", 'deny = ["shred *"]\n')
        with mock.patch("pathlib.Path.home", return_value=home):
            self.assertEqual(decide(Event("bash", command="shred x", cwd=str(self.repo))).action, "deny")

    def test_in_place_script_is_not_a_target(self):
        cwd = str(self.repo)
        for command in ("sed -i 's/x/y/ CLAUDE.md' notes.txt", "sed --in-place --expression='s/CLAUDE.md/x/' notes.txt",
                        "sed -i -e 's/a/b/' -e 's/CLAUDE.md/c/' notes.txt"):
            self.assertEqual(screen(Event("bash", command=command, cwd=cwd)).action, "allow", command)
        for command in ("sed -i 's/a/b/' CLAUDE.md", "sed -n -i -f x.sed CLAUDE.md", "perl -i.bak -pe 's/a/b/' CLAUDE.md"):
            self.assertEqual(decide(Event("bash", command=command, cwd=cwd)).action, "force_ask", command)

    def test_guard_config_files_protected(self):
        self.write(".agents/guard.toml", 'leak_patterns_file = "leaks.txt"\n')
        for rel in ("leaks.txt", "plugins/x/hooks/hooks.json"):
            self.assertEqual(self.write_event(rel, "x\n").action, "force_ask", rel)

    def test_agent_config_files_protected(self):
        for rel in ("agy/plugin.json", "agy/hooks.json", "mp/.claude-plugin/plugin.json", "web/src/plugin.json"):
            self.write(rel, "{}\n")
        for rel in ("agy/hooks.json", "agy/mcp_config.json", "agy/beep_hook.py", "agy/plugin.json",
                    ".gemini/antigravity-cli/settings.json", ".claude/statusline.ps1", ".codex/config.toml",
                    ".opencode/agent.json", "opencode.json", "opencode.jsonc",
                    "mp/.claude-plugin/plugin.json", "mp/.mcp.json", "mp/hooks/run.py"):
            self.assertEqual(self.write_event(rel, "x\n").action, "force_ask", rel)
        for rel in ("agy/skills/a/SKILL.md", "mp/skills/a/SKILL.md", "web/src/module.ts"):
            self.assertEqual(self.write_event(rel, "x\n").action, "allow", rel)

    def test_home_claude_files_protected(self):
        home = str(HOME_FILES[0].parent)
        for path in (".claude.json", ".claude/scripts/conso-beep/beep.py", ".codex/hooks.json",
                     ".config/opencode/opencode.json"):
            event = Event("write", path=os.path.join(home, path), content="x\n", cwd=str(self.repo))
            self.assertEqual(decide(event).action, "force_ask", path)
        with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            for var in ("$HOME", "${HOME}", "%USERPROFILE%", "$env:USERPROFILE"):
                command = f"echo x > {var}/.claude.json"
                self.assertEqual(decide(Event("bash", command=command, cwd=str(self.repo))).action, "force_ask", command)

    def test_parallel_edits_apply_to_original(self):
        path = self.write("a.py", "a = 1\nb = 2\nb = 2\n")
        edits = [{"old": "a = 1", "new": "b = 2", "replace_all": True}, {"old": "b = 2", "new": "b = 3", "replace_all": True}]
        chained = simulate(Event("edit", path=str(path), edits=edits), str(path))[1]
        parallel = simulate(Event("edit", path=str(path), edits=edits, parallel=True), str(path))[1]
        self.assertEqual((chained, parallel), ("b = 3\nb = 3\nb = 3\n", "b = 2\nb = 3\nb = 3\n"))

    def test_edit_matches_despite_line_endings(self):
        path = self.repo / "a.py"
        path.write_bytes(b'S = (\r\n    "a"  \r\n\r\n)\r\n')
        edits = [{"old": '    "a"\n\n', "new": '    "a"\n    "b"\n'}]
        self.assertEqual(simulate(Event("edit", path=str(path), edits=edits), str(path))[1], 'S = (\n    "a"\n    "b"\n)\n')

    def test_leak_user_boundary(self):
        regexes = leak.patterns(load(None), {"user": "bob"})
        self.assertEqual(leak.scan("bob_count = bob2 + x_bob", regexes), [])
        self.assertEqual(leak.scan("by bob.", regexes), ["bob"])
        regexes = leak.patterns(load(None), {"home": "/Users/me"})
        self.assertEqual(leak.scan("open /Users/media/a", regexes), [])
        self.assertEqual(leak.scan("open /Users/me/a", regexes), ["Users/me"])

    def test_shell_redirect_in_guard_root_allowed(self):
        decision = screen(Event("bash", command="git status 2>/dev/null", cwd=str(GUARD_ROOT)))
        self.assertEqual(decision.action, "allow")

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

    def test_approves_only_exact_gate_and_draft_commands(self):
        cwd = str(self.repo)
        action = lambda command, session="s1": decide(Event("bash", command=command, cwd=cwd, session_id=session)).action
        gate = loop.verify_command("s1")
        draft = prose.check_command(prose.split(DEFAULTS["prose_command"]))
        for command in (gate, f"  {gate}  ", draft, f"{draft} --detail"):
            self.assertEqual(action(command), "approve", command)
        self.assertNotEqual(action(gate, "s2"), "approve")
        self.assertNotEqual(action(loop.verify_command(""), ""), "approve")
        for command in (f"{gate} --install-hooks", f"echo hi | {gate}", f"{gate}; evil", f"{draft} && evil",
                        f"echo x | {draft}"):
            self.assertNotEqual(action(command), "approve", command)
        self.assertEqual(action(draft.replace("draft.md", "notes.md")), "approve")
        self.write(".agents/guard.toml", 'prose_command = "evil.sh score -"\n')
        self.assertNotEqual(action(prose.check_command(["evil.sh", "score", "-"])), "approve")
        self.write(".agents/guard.toml", 'test_command = "pytest -q"\n')
        self.assertEqual(action(gate), "allow")
        self.write(".agents/guard.toml", 'disable = ["allow"]\n[syntax]\nbg = "no"\n')
        self.assertNotEqual(action(gate), "approve")
        self.assertEqual(action("git status &"), "deny")

    def test_draft_file_is_writable(self):
        self.assertEqual(decide(Event("write", path=str(draft()), cwd=str(self.repo), content="x")).action, "allow")
        other = decide(Event("write", path=str(self.state / "x.json"), cwd=str(self.repo), content="x"))
        self.assertNotEqual(other.action, "allow")

    def test_state_dir_falls_back_per_user(self):
        with mock.patch.dict(os.environ, {"TMPDIR": "", "TEMP": "", "TMP": ""}):
            self.assertEqual(state_dir().name, f"agent-guard-{getpass.getuser()}")

    def test_ask_runners_and_custom_rules(self):
        cwd = str(self.repo)
        bash = lambda command: decide(Event("bash", command=command, cwd=cwd)).action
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
