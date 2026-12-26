import contextlib
import io
import subprocess
from unittest import mock

from agent_guard import cli, squash
from agent_guard.core import db, push
from agent_guard.core.config import repo_key

from .helpers import require_git_sh
from .push_cases import PushCase


class SquashTest(PushCase):
    def setUp(self):
        super().setUp()
        require_git_sh()
        self.prepare()

    def prepare(self):
        with db.opened() as con:
            con.execute("INSERT INTO goals (id, title, done_when, repo, head) VALUES (12, 'Add the thing', 'd', ?, 'codex-0001')",
                        (repo_key(self.repo),))
        self.save("base.txt", "base\n")
        self.send()
        self.base = self.head()
        self.git("checkout", "-q", "-b", "goal-12")
        self.save("draft.txt", "private draft\n")
        self.save("draft.txt", "clean\n")

    def run_squash(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["squash", "origin", "--as", "codex", "--repo", str(self.repo)])
        return code, out.getvalue()

    def review(self, result="pass"):
        number = db.add_review(repo_key(self.repo), "origin", "goal-12", self.base, self.head(), "goal", "codex-0001")
        db.take_review(number, "claude-0002")
        db.answer_review(number, "claude-0002", result, '[{"summary":"fix"}]' if result == "findings" else None)
        return number

    def hook(self, text):
        require_git_sh()
        self.write(".git/squash-hooks/pre-commit", "#!/bin/sh\n" + text)
        (self.repo / ".git/squash-hooks/pre-commit").chmod(0o755)
        self.git("config", "core.hooksPath", str(self.repo / ".git/squash-hooks"))

    def test_one_commit_keeps_tree_and_review_but_needs_new_checks(self):
        old, tree = self.head(), self.git("rev-parse", "HEAD^{tree}")
        number = self.review()
        row = db.review(number)
        db.save_check(repo_key(self.repo), "origin", old, self.base, "pass")
        code, out = self.run_squash()
        self.assertEqual(code, 0, out)
        self.assertNotEqual(old, self.head())
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), self.base)
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), tree)
        self.assertEqual(self.git("rev-list", "--count", "HEAD", "--not", "--remotes=origin").strip(), "1")
        self.assertEqual(db.review(number), row | {"commit_sha": self.head()})
        self.assertEqual(self.saved(), ("", ""))
        self.assertIn("gate --push origin", out)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_merge_from_remote_squashes_onto_newest_remote_commit(self):
        self.git("checkout", "-q", "main")
        self.save("upstream.txt", "upstream\n")
        self.send()
        upstream = self.head()
        self.git("checkout", "-q", "goal-12")
        self.git("merge", "--no-verify", "--no-edit", "main")
        tree = self.git("rev-parse", "HEAD^{tree}")
        code, out = self.run_squash()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), upstream)
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), tree)
        self.assertEqual(self.git("diff", "--name-only", "HEAD^", "HEAD").split(), ["draft.txt"])

    def test_commit_message_is_the_goal_title(self):
        self.assertEqual(self.run_squash()[0], 0)
        self.assertEqual(self.git("log", "-1", "--format=%B").strip(), "Add the thing")

    def test_empty_remote_gets_one_root_commit(self):
        self.add_remote("empty")
        with contextlib.redirect_stdout(io.StringIO()):
            squash.squash(self.repo, "empty", "codex-0001")
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "1")

    def test_refuses_dirty_or_published_or_wrong_branch(self):
        old = self.head()
        for args in (("untracked.txt", "work"), ("draft.txt", "changed")):
            with self.subTest(args=args):
                self.write(*args)
                code, out = self.run_squash()
                self.assertEqual(code, 1, out)
                self.assertIn("not clean", out)
                self.assertEqual(old, self.head())
                self.git("clean", "-fd")
                self.git("restore", ".")
        self.send(branch="goal-12")
        self.git("update-ref", "-d", "refs/remotes/origin/goal-12")
        self.assertIn("already has goal-12", self.run_squash()[1])
        self.git("checkout", "-q", "main")
        self.assertIn("goal-<number>", self.run_squash()[1])

    def test_refuses_claimed_and_unmerged_tasks(self):
        with db.opened() as con:
            con.execute("INSERT INTO tasks (goal_id, title, done_when, state, worker) VALUES (12, 't', 'd', 'claimed', 'claude-0002')")
        for state in ("claimed", "done"):
            with db.opened() as con:
                con.execute("UPDATE tasks SET state = ?", (state,))
            code, out = self.run_squash()
            self.assertEqual(code, 1, out)
            self.assertIn("finish and merge", out)
        with db.opened() as con:
            con.execute("UPDATE tasks SET state = 'merged'")
        self.assertEqual(self.run_squash()[0], 0)

    def test_failed_commit_hook_restores_branch(self):
        self.hook("exit 1\n")
        old, tree = self.head(), self.git("write-tree")
        code, out = self.run_squash()
        self.assertEqual(code, 1, out)
        self.assertIn("commit failed", out)
        self.assertEqual(old, self.head())
        self.assertEqual(tree, self.git("write-tree"))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_hook_changes_do_not_carry_review(self):
        number = self.review("findings")
        old = self.head()
        self.hook("printf 'hook change\\n' > draft.txt\ngit add draft.txt\n")
        code, out = self.run_squash()
        self.assertEqual(code, 0, out)
        self.assertEqual(db.review(number)["commit_sha"], old)
        self.assertIsNone(db.newest_review(repo_key(self.repo), "origin", self.head()))

    def test_findings_and_round_count_survive(self):
        first = self.review("findings")
        second = self.review("findings")
        before = db.review(second)
        self.assertEqual(self.run_squash()[0], 0)
        self.assertEqual(db.review(second), before | {"commit_sha": self.head()})
        self.assertEqual(db.review(first)["findings"], '[{"summary":"fix"}]')

    def test_single_commit_squash_still_clears_checks(self):
        self.git("reset", "--soft", self.base)
        self.git("commit", "--no-verify", "-qm", "one commit")
        old = self.head()
        db.save_check(repo_key(self.repo), "origin", old, self.base, "pass")
        self.assertEqual(self.run_squash()[0], 0)
        self.assertEqual(self.saved(), ("", ""))

    def test_first_push_requires_one_commit_then_allows_later_fixes(self):
        denied = push.verdict(self.repo, "origin", "goal-12", self.head(), False, "codex")
        self.assertEqual(denied.action, "deny")
        self.assertIn("squash origin --as codex", denied.reason)
        self.assertEqual(self.run_squash()[0], 0)
        self.review()
        db.save_check(repo_key(self.repo), "origin", self.head(), self.base, "pass")
        self.assertEqual(push.verdict(self.repo, "origin", "goal-12", self.head(), False, "codex").action, "ask")
        self.send(branch="goal-12")
        self.save("fix.txt", "one\n")
        self.save("fix.txt", "two\n")
        self.review()
        db.save_check(repo_key(self.repo), "origin", self.head(), self.base, "pass")
        self.assertEqual(push.verdict(self.repo, "origin", "goal-12", self.head(), False, "codex").action, "ask")

    def test_remote_failure_refuses_without_rewrite(self):
        old = self.head()
        with mock.patch.object(squash, "remote_branch", side_effect=ValueError("could not read remote")):
            self.assertEqual(self.run_squash()[0], 1)
            self.assertEqual(push.verdict(self.repo, "origin", "goal-12", old, False, "codex").action, "deny")
        self.assertEqual(old, self.head())


class SquashLocalTest(SquashTest):
    def setUp(self):
        PushCase.setUp(self)
        self.published = set()
        self.prepare()
        native = squash.git

        def local(root, *args, **kwargs):
            if args[0] == "fetch":
                return ""
            if args[0] == "ls-remote":
                return "published" if (args[2], args[3]) in self.published else ""
            return native(root, *args, **kwargs)

        patcher = mock.patch.object(squash, "git", side_effect=local)
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, remote="origin", branch="main"):
        self.git("update-ref", f"refs/remotes/{remote}/{branch}", self.head())
        self.published.add((remote, f"refs/heads/{branch}"))

    def test_failed_commit_restores_branch_with_or_without_remote_history(self):
        native = subprocess.run

        def failed(command, **kwargs):
            if command[:1] == ["git"] and command[3:4] == ["commit"]:
                return subprocess.CompletedProcess(command, 1, "", "hook failed")
            return native(command, **kwargs)

        self.add_remote("empty")
        old = self.head()
        for remote in ("origin", "empty"):
            with self.subTest(remote=remote), mock.patch.object(squash.subprocess, "run", side_effect=failed):
                with self.assertRaisesRegex(ValueError, "hook failed"):
                    squash.squash(self.repo, remote, "codex-0001")
            self.assertEqual(old, self.head())
            self.assertEqual(self.git("status", "--porcelain"), "")

    def test_changed_commit_tree_leaves_old_review(self):
        native = subprocess.run
        number = self.review("findings")
        old = self.head()

        def changed(command, **kwargs):
            if command[:1] == ["git"] and command[3:4] == ["commit"]:
                self.write("draft.txt", "hook change\n")
                self.git("add", "draft.txt")
            return native(command, **kwargs)

        with mock.patch.object(squash.subprocess, "run", side_effect=changed):
            self.assertEqual(self.run_squash()[0], 0)
        self.assertEqual(db.review(number)["commit_sha"], old)
        self.assertIsNone(db.newest_review(repo_key(self.repo), "origin", self.head()))
