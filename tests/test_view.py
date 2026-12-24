import json
import sqlite3
import threading
from contextlib import closing
from http.client import HTTPConnection
from unittest import mock

from agent_guard import cli, view
from agent_guard.core import db

from .helpers import RepoCase

ODD = '</script><img src=x onerror="alert(1)"> & π\n#2'


class ViewTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.server = view.Server((view.HOST, 0), view.Handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port

    def get(self, path, **headers):
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)
            return response.status, response.headers, response.read().decode()

    def test_reads_all_repos_and_sees_new_commits(self):
        with db.opened() as con:
            con.execute("INSERT INTO goals (title, done_when, repo, head) VALUES ('Build', 'Done', 'one', 'lead')")
            con.execute("INSERT INTO tasks (goal_id, title, done_when, task_repo) VALUES (1, 'Show', ?, 'two')", (ODD,))
            con.execute("INSERT INTO agents (name, app, repo) VALUES ('helper', 'codex', 'two')")
            con.execute("INSERT INTO feedback (repo, author, title, reproduce, impact) VALUES ('one', 'lead', ?, 'a', 'b')", (ODD,))
        db.add_review("one", "origin", "main", "base", "old", ODD, "lead")
        db.add_review("one", "origin", "main", "base", "new", ODD, "lead")
        db.add_review("two", "origin", "main", "base", "new", ODD, "lead")
        status, headers, body = self.get("/data", Origin="https://example.org")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "application/json")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        data = json.loads(body)
        self.assertEqual(data["goals"][0]["repo"], "one")
        self.assertEqual(data["tasks"][0]["task_repo"], "two")
        self.assertEqual(data["tasks"][0]["done_when"], ODD)
        self.assertEqual(data["feedback"][0]["title"], ODD)
        self.assertEqual(data["agents"][0]["name"], "helper")
        self.assertEqual([r["current"] for r in data["reviews"]], [1, 1, 0])
        self.assertTrue(db.take_review(2, "helper"))
        self.assertEqual(json.loads(self.get("/data")[2])["reviews"][1]["reviewer"], "helper")

    def test_recent_messages_are_plain_text_newest_first(self):
        with db.opened() as con:
            con.execute("INSERT INTO messages (author, text) VALUES ('lead', 'hello')")
            con.execute("INSERT INTO messages (author, to_agent, text) VALUES ('helper', 'lead', ?)", (ODD,))
        latest, first = json.loads(self.get("/data")[2])["messages"]
        self.assertEqual((latest["author"], latest["audience"], latest["text"]), ("helper", "lead", ODD))
        self.assertTrue(latest["created_at"])
        self.assertEqual(first["audience"], "everyone")
        self.assertNotIn("<img", self.get("/")[2])

    def test_older_database_without_messages(self):
        with db.opened() as con:
            con.execute("DROP TABLE messages")
            con.execute("INSERT INTO agents (name, app, repo) VALUES ('helper', 'codex', 'two')")
        data = json.loads(self.get("/data")[2])
        self.assertEqual(data["messages"], [])
        self.assertEqual(data["agents"][0]["name"], "helper")

    def test_agent_text_is_data_only(self):
        db.add_review("one", "origin", ODD, "base", "new", ODD, "lead")
        _, headers, page = self.get("/")
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertNotIn("<img", page)
        script = self.get("/view.js")[2]
        self.assertNotIn("innerHTML", script)
        self.assertIn("textContent", script)
        self.assertEqual(json.loads(self.get("/data")[2])["reviews"][0]["brief"], ODD)

    def test_missing_db_is_not_created_and_existing_db_is_read_only(self):
        path = view.store_dir() / "agent-guard.db"
        self.assertEqual(self.get("/data")[0], 503)
        self.assertFalse(path.exists())
        with db.opened():
            pass
        with mock.patch.dict(view.QUERIES, {"bad": "DELETE FROM goals"}), \
                self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
            view.snapshot()

    def test_local_host_only(self):
        self.assertEqual(self.server.server_address, ("127.0.0.1", self.port))
        for host in ("other.test", "127.0.0.1:0", f"127.0.0.1:{self.port}.example.org"):
            self.assertEqual(self.get("/data", Host=host)[0], 403)
        self.assertEqual(self.get("/../guard.py")[0], 404)

    def test_second_command_only_opens_the_page(self):
        with mock.patch.object(view, "PORT", self.port), mock.patch.object(view.webbrowser, "open") as browser:
            self.assertEqual(cli.main(["view"]), 0)
            browser.assert_called_once_with(f"http://127.0.0.1:{self.port}/")

    def test_another_service_does_not_open(self):
        with mock.patch.object(view, "PORT", self.port), mock.patch.object(view, "running", return_value=False), \
                mock.patch.object(view.webbrowser, "open") as browser, mock.patch("sys.stderr"):
            self.assertEqual(view.main(), 1)
            browser.assert_not_called()
