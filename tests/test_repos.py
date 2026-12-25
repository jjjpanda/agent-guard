import os
from unittest import mock

from agent_guard.core import repos
from agent_guard.core.config import resolve
from agent_guard.core.event import Event
from agent_guard.core.guard import screen

from .helpers import RepoCase

TEMP_FOLDERS = repos.temp_folders


class RepoFoldersTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.top = self.repo.parent
        self.write("../.agents/guard.toml", 'repo_folders = ["~/code"]\n')
        self.enterContext(mock.patch.dict(os.environ, {"TMPDIR": str(self.top / "temp")}))
        self.enterContext(mock.patch.object(repos, "temp_folders", lambda cwd: [str(self.top / "temp")]))

    def denied(self, command, cwd=None):
        decision = screen(Event("bash", command=command, cwd=str(cwd or self.repo)))
        return decision.action == "deny" and "new repos" in decision.reason

    def test_blocks_new_repos_elsewhere(self):
        for command in ("git clone https://example.com/a.git", "git clone -b dev https://example.com/a.git ~/Desktop/a",
                        "git clone https://example.com/a.git ~/code-old/a", "git init", "git init -b main ../other",
                        "git worktree add -b topic ../topic", "git -C ../code/a worktree add ../../topic", "gh repo clone o/a",
                        "cd .. && git init new", "mkdir -p ../x; git init ../x"):
            self.assertTrue(self.denied(command), command)

    def test_allows_the_named_folders_and_temp(self):
        temp = (self.top / "temp" / "x").as_posix()
        for command in ("git clone https://example.com/a.git ~/code/a", f"git clone https://example.com/a.git {temp}",
                        f"git init {temp}", "cd ~/code && git init new",
                        "git worktree add -b topic ~/code/topic origin/master", "cd ~/code && gh repo clone o/a -- --depth 1",
                        'git init "$(mktemp -d)"', 'cd "$DIR" && git init', 'cd "$(mktemp -d)" && git clone https://example.com/a.git',
                        "D=~/code/a; git init $D"):
            self.assertFalse(self.denied(command), command)
        self.assertFalse(self.denied("git clone https://example.com/a.git", self.top / "code"))

    def test_substitutions_elsewhere_do_not_skip_the_check(self):
        for command in ("echo $(date) && git init ../x", "git init ../x; echo `date`", 'git commit -m "$(date)" && git init ../x',
                        "git clone $(cat url) ../x", "git clone `cat url` ../x", 'git clone "$(cat url)" ../x',
                        "git -C $(pwd) status && git worktree add ../topic", "echo $(git init ../x)", "echo `git init ../x`",
                        'X="$(git init ../x)"', "cd .. && echo $(git init new)", "echo $(echo $(git init ../x))",
                        "git init `\n ../x; echo `\n done"):
            self.assertTrue(self.denied(command), command)

    def test_skips_only_a_substituted_target(self):
        for command in ("git init `mktemp -d`", "git init $(mktemp -d)", "cd `mktemp -d` && git init",
                        "D=$(mktemp -d); git init $D", 'git clone url "$(pwd)/a"', "git worktree add `mktemp -d`",
                        "git commit -m 'run `git init ../x` or $(git init ../x)'", "cd ~/code && echo $(git init new)",
                        "echo $(date) # `git init ../x`"):
            self.assertFalse(self.denied(command), command)

    def test_allows_escaped_and_quoted_backticks(self):
        for command in (r'git commit -m "docs: explain \`git init D:/elsewhere\`"',
                        r'git commit -m "it\'s $5: \`git init D:/elsewhere\`"', r"echo \`git init ../x\`",
                        r"git commit -m $'it\'s `git init ../x`'",
                        'git commit -m "$(date) \\`git init ../x\\`"',
                        "echo \"\\`a\\`\" && echo 'run `git init ../x`'"):
            self.assertFalse(self.denied(command), command)

    def test_allows_powershell_here_strings(self):
        for command in ("git commit -m @'\nit's `git init ../x` here\n'@",
                        "git commit -m @'\r\nit's `git init ../x` here\r\n'@",
                        "$m = @'\ndon't `git init ../x`\nwon't\n'@\ngit commit -m $m",
                        "git commit -m @'\ngit init ../x\n'@",
                        "git commit -m @\"\nit's `git init ../x` here\n\"@"):
            self.assertFalse(self.denied(command), command)
        for command in ("git commit -m @'\nit's `n\n'@; git init ../x", "git commit -m @\"\n$(git init ../x)\n\"@",
                        "iex @'\ngit init ../x\n'@"):
            self.assertTrue(self.denied(command), command)

    def test_blocks_escaped_backticks_that_still_run(self):
        for command in (r'bash -c "echo \`git init ../x\`"', r'eval "\`git init ../x\`"', "bash -c 'echo `git init ../x`'",
                        r'echo \\`git init ../x`', r'echo "\\`git init ../x`"',
                        r'git commit -m "\`a\`" && git init ../x', 'git commit -m "it\'s `git init ../x`"'):
            self.assertTrue(self.denied(command), command)

    def test_placeholders_hold_no_null_byte(self):
        self.assertNotIn("\0", repos.collapsed("git init $(mktemp -d)/a `pwd`")[0])

    def test_temp_folders(self):
        self.assertEqual(TEMP_FOLDERS(str(self.repo)), [str(self.top / "temp"), resolve("/tmp", str(self.repo))])

    def test_leaves_other_commands_alone(self):
        for command in ("git worktree list", "git worktree remove ../topic", "git status", "gh repo view o/a", "git init -h",
                        "git clone --help", "gh", "gh pr list", "gh auth status", "git",
                        "git submodule update --init", "echo git clone x", "git commit -m 'git init'", "npm init"):
            self.assertFalse(self.denied(command), command)

    def test_only_the_user_sets_it(self):
        self.write(".agents/guard.toml", 'repo_folders = ["/"]\n')
        self.assertTrue(self.denied("git init ../other"))
        self.write("../.agents/guard.toml", "")
        self.assertFalse(self.denied("git init ../other"))
