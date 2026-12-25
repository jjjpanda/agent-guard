import json
import subprocess
from unittest import mock

from agent_guard.core import merge
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase

READY = {"state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "statusCheckRollup": []}


def run(conclusion, status="COMPLETED", started="1", name="test"):
    return {"name": name, "workflowName": "ci", "conclusion": conclusion, "status": status, "startedAt": started}


class MergeTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.look = self.enterContext(mock.patch.object(merge, "looked_up", return_value=READY))
        self.enterContext(mock.patch.object(merge.time, "sleep"))

    def decide(self, command="gh pr merge 5 --merge", **fields):
        if fields:
            self.look.return_value = READY | fields
        return decide(Event("bash", command=command, cwd=str(self.repo)))

    def test_asks_when_ready(self):
        for checks in ([], [run("SUCCESS"), run("SKIPPED", name="lint"), {"context": "old", "state": "SUCCESS"}],
                       [run("FAILURE", started="1"), run("SUCCESS", started="2")]):
            self.assertEqual(self.decide(statusCheckRollup=checks).action, "ask")

    def test_blocks_when_not_ready(self):
        cases = [
            ({"isDraft": True}, "draft"),
            ({"mergeable": "CONFLICTING"}, "clashes"),
            ({"statusCheckRollup": [run("FAILURE")]}, "Failed on GitHub: test."),
            ({"statusCheckRollup": [run("", "IN_PROGRESS"), run("SUCCESS", name="lint")]}, "Still running on GitHub: test."),
            ({"statusCheckRollup": [{"context": "build", "state": "PENDING"}]}, "Still running on GitHub: build."),
        ]
        for fields, reason in cases:
            with self.subTest(fields):
                result = self.decide(**fields)
                self.assertEqual((result.action, result.fix), ("deny", True))
                self.assertIn(reason, result.reason)

    def test_newest_status_context_goes_by_created_at(self):
        old = {"context": "build", "state": "FAILURE", "createdAt": "1"}
        new = {"context": "build", "state": "SUCCESS", "createdAt": "2"}
        self.assertEqual(self.decide(statusCheckRollup=[new, old]).action, "ask")

    def test_checks_a_merge_split_by_tabs(self):
        self.assertEqual(self.decide("gh pr\tmerge\t5", isDraft=True).action, "deny")

    def test_asks_when_github_gives_no_answer(self):
        self.look.return_value = {}
        self.assertEqual(self.decide().action, "ask")
        self.assertEqual(self.decide(state="MERGED", isDraft=True).action, "ask")
        self.assertEqual(self.decide(mergeable="UNKNOWN").action, "ask")

    def test_looks_again_while_github_works_it_out(self):
        self.look.side_effect = [READY | {"mergeable": "UNKNOWN"}, READY | {"mergeable": "CONFLICTING"}]
        self.assertEqual(self.decide().action, "deny")

    def test_finds_the_pull_request(self):
        here = str(self.repo)
        cases = {
            "gh pr merge": ([], here),
            "gh pr merge --merge 2>&1": ([], here),
            "gh pr merge 5 --match-head-commit $(git rev-parse HEAD)": (["5"], here),
            "gh pr merge 5 -R o/r --merge --match-head-commit abc": (["5", "-R", "o/r"], here),
            "gh pr merge --repo=o/r --squash -t 'a title' my-branch 2>&1 | tail -1": (["my-branch", "-R", "o/r"], here),
            "R=o/r; cd sub && gh pr merge 5 -R $R --match-head-commit \"$(git rev-parse HEAD)\"": (["5", "-R", "o/r"], str(self.repo / "sub")),
        }
        for command, call in cases.items():
            with self.subTest(command):
                self.look.reset_mock()
                self.decide(command)
                self.look.assert_called_once_with(*call)

    def test_leaves_other_commands_alone(self):
        for command in ("gh pr merge $n --merge", "gh pr merge 5 --auto --merge",
                        "gh pr merge --match-head-commit $(git rev-parse HEAD) 5", "gh pr view 5", "git merge main",
                        "grep 'gh pr merge 5' notes.md"):
            with self.subTest(command):
                self.decide(command)
                self.look.assert_not_called()


class LookupTest(RepoCase):
    def test_reads_gh_and_survives_its_failure(self):
        done = subprocess.CompletedProcess([], 0, json.dumps(READY), "")
        with mock.patch.object(merge.subprocess, "run", return_value=done):
            self.assertEqual(merge.looked_up(["5"], str(self.repo)), READY)
        for error in (OSError(), subprocess.TimeoutExpired("gh", 1)):
            with mock.patch.object(merge.subprocess, "run", side_effect=error):
                self.assertEqual(merge.looked_up(["5"], str(self.repo)), {})
