import sqlite3
from contextlib import closing
from unittest import mock

from agent_guard import team
from agent_guard.core import db
from agent_guard.core.config import repo_key, store_dir

from .push_cases import FAILING, PASSING, PushCase
from .team_cases import CommandCase

COLUMNS = "SELECT kind, item_id, goal_id, old_state, new_state, agent FROM events ORDER BY id"


def events():
    return [tuple(row.values()) for row in db.rows(COLUMNS)]


class LifecycleTest(CommandCase):
    def test_a_goal_leaves_its_history_in_order(self):
        goal = self.start("one", "two")
        head, one = self.HEAD, self.ONE
        self.ok(head, "stop", goal)
        self.ok("", "start", goal)
        self.ok(one, "take")
        self.ok(one, "back", 1, self.file("secret note"))
        self.ok(head, "split", 1, self.file([{"title": "three", "done_when": "secret text"}]))
        self.ok(one, "take")
        self.ok(one, "folder", 2)
        self.ok(one, "done", 2, self.file("secret result"))
        self.ok(head, "merged", 2)
        self.ok(one, "take")
        self.ok(head, "free", 3)
        self.ok(one, "take")
        self.ok(one, "leave")
        number = db.add_review(repo_key(self.repo), "origin", f"goal-{goal}", "base", "abc", "secret brief", head)
        db.take_review(number, self.TWO)
        self.ok(self.TWO, "leave")
        db.take_review(number, self.TWO)
        db.answer_review(number, self.TWO, "findings", "secret findings")
        self.ok(head, "finish", goal)

        def task(item, old, new, agent=None):
            return "task", item, goal, old, new, agent

        def review(old, new, agent):
            return "review", number, goal, old, new, agent

        self.assertEqual(events(), [
            ("goal", goal, goal, None, "active", head),
            task(1, None, "open"), task(2, None, "open"),
            ("goal", goal, goal, "active", "stopped", head),
            ("goal", goal, goal, "stopped", "active", head),
            task(1, "open", "claimed", one), task(1, "claimed", "back", one), task(1, "back", "split", one),
            task(3, None, "open"),
            task(2, "open", "claimed", one), task(2, "claimed", "done", one), task(2, "done", "merged", one),
            task(3, "open", "claimed", one), task(3, "claimed", "open", one),
            task(3, "open", "claimed", one), task(3, "claimed", "open", one),
            review(None, "asked", head), review("asked", "taken", self.TWO), review("taken", "asked", self.TWO),
            review("asked", "taken", self.TWO), review("taken", "findings", self.TWO),
            ("goal", goal, goal, "active", "done", head),
        ])
        text = repr(db.rows("SELECT * FROM events"))
        for private in ("secret", self.repo.name + "/", str(self.repo), repo_key(self.repo)):
            self.assertNotIn(private, text)

    def test_a_failed_change_leaves_no_event(self):
        goal = self.start("one")
        before = events()
        with mock.patch.object(team, "make", side_effect=ValueError("no worktree")):
            self.refused(self.HEAD, "goal", self.file("Ship it\nAll parts work"))
        self.assertRaises(ValueError, team.change, {"id": 1, "state": "claimed", "worker": "x"}, state="done")
        self.assertFalse(db.take_review(99, self.TWO))
        with self.assertRaises(RuntimeError), db.opened() as con:
            con.execute("UPDATE goals SET state = 'stopped' WHERE id = ?", (goal,))
            raise RuntimeError
        self.assertEqual(events(), before)
        self.assertEqual(db.rows("SELECT count(*) AS n, max(state) AS state FROM goals"), [{"n": 1, "state": "active"}])

    def test_events_are_append_only(self):
        self.start()
        for sql in ("DELETE FROM events", "UPDATE events SET agent = 'x'"):
            self.assertRaises(sqlite3.IntegrityError, db.rows, sql)

    def test_an_old_database_gains_events_and_keeps_its_data(self):
        store_dir().mkdir(parents=True)
        with closing(sqlite3.connect(store_dir() / "agent-guard.db")) as con, con:
            for table in db.TABLES:
                if table.startswith("CREATE TABLE") and " events " not in table:
                    con.execute(table)
            con.execute("INSERT INTO goals (id, title, done_when, repo, head) VALUES (1, 'g', 'd', '/r', 'h')")
            con.execute("PRAGMA user_version = 1")
        self.assertEqual(db.rows("SELECT title, state FROM goals"), [{"title": "g", "state": "active"}])
        self.assertEqual(events(), [])
        db.rows("UPDATE goals SET state = 'stopped' WHERE id = 1")
        self.assertEqual(events(), [("goal", 1, 1, "active", "stopped", "h")])


class CheckEventTest(PushCase):
    def test_a_check_saves_which_kind_failed_and_no_output(self):
        self.trust(FAILING)
        self.save("a.py", "x = 1\n")
        self.assertEqual(self.gate("--push", "origin")[0], 1)
        self.trust(PASSING)
        self.assertEqual(self.gate("--push", "origin")[0], 0)
        first = self.head()
        self.assertEqual(events(), [("check", first, None, None, "fail: tests", None),
                                    ("check", first, None, "fail", "pass", None)])
