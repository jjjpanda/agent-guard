import os
import sqlite3
import subprocess
from unittest import mock

from agent_guard import drafts, team
from agent_guard.core import brevity, db, prose
from agent_guard.core.config import DEFAULTS, draft
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase
from .test_team import CommandCase

MISS = {"passed": False, "problems": [{"rule": "r", "line": 1, "fix": "Cut it."}]}


class SessionDraftTest(RepoCase):
    def test_session_warms_coref_without_waiting_or_inheriting_streams(self):
        self.write("../.agents/guard.toml", 'prose_command = \'"strata path" score - --ask --prefs "prefs path"\'\n')
        with mock.patch.object(prose.subprocess, "Popen") as spawn:
            brevity.session_prompt(str(self.repo))
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        spawn.assert_called_once_with(["strata path", "coref"], cwd=str(self.repo), stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
        spawn.return_value.wait.assert_not_called()
        spawn.return_value.communicate.assert_not_called()

    def test_warmup_respects_disabled_checks_and_custom_commands(self):
        for setting in ('prose_coref = false', 'disable = ["prose"]', 'prose_command = ""',
                        'prose_command = "python custom.py"'):
            with self.subTest(setting=setting), mock.patch.object(prose.subprocess, "Popen") as spawn:
                self.write("../.agents/guard.toml", setting + "\n")
                brevity.session_prompt(str(self.repo))
                spawn.assert_not_called()

    def test_failed_warmup_does_not_change_the_session_prompt(self):
        with mock.patch.object(prose.subprocess, "Popen") as spawn:
            expected = brevity.session_prompt(str(self.repo))
            for error in (FileNotFoundError("missing strata"), PermissionError("sandbox"), ValueError("bad command")):
                spawn.side_effect = error
                self.assertEqual(brevity.session_prompt(str(self.repo)), expected)

    def test_warmup_keeps_the_command_prefix(self):
        with mock.patch.object(prose.subprocess, "Popen") as spawn:
            prose.warm(dict(DEFAULTS, prose_command="python -m strata score - --ask"), "")
        self.assertEqual(spawn.call_args.args[0], ["python", "-m", "strata", "coref"])
        self.assertIsNone(spawn.call_args.kwargs["cwd"])

    def test_temp_folder_blocks_state_writes_but_allows_drafts(self):
        for rel, action in (("draft.md", "pass"), ("draft-codex-0001.json", "pass"),
                            ("state.json", "force_ask"), ("limits/draft-a.json", "force_ask")):
            path = self.state / rel
            for kind in ("write", "edit"):
                self.assertEqual(decide(Event(kind, path=str(path), cwd=str(self.repo))).action, action, rel)
            command = f'Set-Content -LiteralPath "{path.as_posix()}" -Value x'
            self.assertEqual(decide(Event("bash", command=command, cwd=str(self.repo))).action, action, rel)


class DraftTest(CommandCase):
    def note(self):
        return db.rows("SELECT note FROM tasks WHERE id = 1")[0]["note"]

    def begin(self):
        self.start("one")
        self.ok(self.ONE, "take")
        return self.file("why it is stuck", "draft-codex-0001.md")

    def test_every_command_saves_and_deletes_its_draft(self):
        self.start("one", "two")
        self.assertFalse(draft(self.HEAD).exists())
        self.take_and_prepare(self.ONE, 1)
        for step in (lambda: self.ok(self.ONE, "note", 1, self.file("a")), lambda: self.hand_in(self.ONE, 1),
                     lambda: self.ok(self.HEAD, "free", 1, self.file("b")), lambda: self.ok(self.ONE, "take", 1),
                     lambda: self.ok(self.ONE, "back", 1, self.file("c")),
                     lambda: self.ok(self.HEAD, "split", 1, self.file([{"title": "x", "done_when": "y"}]))):
            step()
            self.assertEqual(list(draft().parent.glob("draft*")), [])
        self.assertEqual(self.note(), "c")
        self.assertEqual(self.score.call_args.args[0], "x\n\ny")

    def test_a_miss_saves_nothing_and_keeps_the_draft(self):
        path = self.begin()
        self.score.return_value = MISS
        out = self.refused(self.ONE, "note", 1, path)
        self.assertIn("From line 1:\n- Line 1: Cut it.", out)
        self.assertRegex(out, r'team note 1 "?\S+draft-codex-0001\.md"? --as codex-0001')
        self.assertIsNone(self.note())
        self.assertEqual(path.read_text(encoding="utf-8"), "why it is stuck")

    def test_a_missed_goal_can_run_again_under_the_new_name(self):
        self.score.return_value = MISS
        out = self.refused("claude", "goal", self.file("Ship it\nAll parts work"))
        name = out.partition("You are ")[2].partition(".")[0]
        self.assertIn(f"--as {name} --repo", out)
        self.assertEqual(db.rows("SELECT * FROM goals"), [])

    def test_only_the_tasks_that_missed_are_named(self):
        goal = self.start()
        self.score.side_effect = lambda text, args, cwd: MISS if text.startswith("two") else {"passed": True}
        path = self.file([{"title": title, "done_when": "ok"} for title in ("one", "two")])
        out = self.refused(self.HEAD, "tasks", goal, path)
        self.assertIn("Task 2 in the list:\n- Line 1: Cut it.", out)
        self.assertNotIn("Task 1 in", out)
        self.assertEqual(self.states(), {})
        self.assertTrue(path.exists())

    def test_a_file_from_elsewhere_is_never_deleted(self):
        self.begin()
        inner = draft().parent / "limits"
        inner.mkdir()
        for path in (self.repo.parent / "draft-codex-0001.md", inner / "draft-a.json", draft().parent / "other.md"):
            path.write_text("why", encoding="utf-8")
            self.ok(self.ONE, "note", 1, path)
            self.assertTrue(path.exists(), path)

    def test_a_failed_save_keeps_the_draft(self):
        path = self.begin()
        real = db.rows

        def broken(sql, *values):
            if sql.startswith("UPDATE tasks SET note"):
                raise sqlite3.OperationalError("disk I/O error")
            return real(sql, *values)

        with mock.patch.object(db, "rows", broken):
            self.assertIn("disk I/O error", self.refused(self.ONE, "note", 1, path))
        self.assertTrue(path.exists())
        with mock.patch.object(team, "make", side_effect=ValueError("no folder")):
            self.refused(self.HEAD, "goal", self.file("Ship it\nAll parts work"))
        self.assertTrue(draft(self.HEAD).exists())

    def test_text_is_saved_when_strata_cannot_check_it(self):
        path = self.begin()
        for result, why in (({}, "it is off or not set up"), ({"error": "strata took too long"}, "strata took too long")):
            self.score.return_value = result
            path.write_text(why, encoding="utf-8")
            self.assertIn(f"Strata did not check all of this text: {why}", self.ok(self.ONE, "note", 1, path))
            self.assertEqual(self.note(), why)
            self.assertFalse(path.exists())
        self.score.reset_mock()
        self.write("../.agents/guard.toml", 'disable = ["prose"]\n')
        path.write_text("off", encoding="utf-8")
        self.assertIn("not set up", self.ok(self.ONE, "note", 1, path))
        self.score.assert_not_called()

    def test_long_text_is_scored_by_section_with_document_limits(self):
        path = self.file("one\n\n## Two\n\ntwo")
        self.assertEqual(drafts.text(self.repo, str(path)), "one\n\n## Two\n\ntwo")
        self.assertEqual({call.args[0].strip() for call in self.score.call_args_list}, {"one", "## Two\n\ntwo"})
        self.assertTrue(all(call.args[1][-len(prose.DOC_LIMITS):] == list(prose.DOC_LIMITS) for call in self.score.call_args_list))

    def test_goal_without_a_file_names_a_draft(self):
        out = self.ok("claude", "goal")
        name = out.partition("You are ")[2].partition(".")[0]
        self.assertIn(team.command(self.repo, "goal", f'"{draft(name).as_posix()}"', "--as", name), out)
