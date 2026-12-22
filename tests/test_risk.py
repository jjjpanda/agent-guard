import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from agent_guard.core import loop
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(body["messages"][1]["content"])
        reply = self.server.reply or json.dumps({"reason": "it wipes files", "risky": "WIPE" in self.server.seen[-1]})
        data = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class RiskTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.server = HTTPServer(("127.0.0.1", 0), Model)
        self.server.seen, self.server.reply = [], ""
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.table = f'risk_check = {{ url = "http://127.0.0.1:{self.server.server_port}" }}\n'
        self.write("../.agents/guard.toml", self.table + 'deny = ["python no.py"]\nallow = ["git status"]\n')
        self.write("safe.py", "x = 1\n")
        self.write("wipe.py", "WIPE\n")
        self.write("run.sh", "WIPE\n")
        self.write("no.py", "x = 1\n")

    def judge(self, command):
        return decide(Event("bash", command=command, cwd=str(self.repo), session_id="s1"))

    def test_only_a_risky_script_asks(self):
        for command, expected in (("python safe.py", "pass"), ("python wipe.py", "ask"), ("bash run.sh", "ask"),
                                  ("./run.sh --all", "ask"), ("python no.py", "deny")):
            self.assertEqual(self.judge(command).action, expected, command)
        self.assertIn("it wipes files", self.judge("python wipe.py").reason)

    def test_commands_without_a_script_skip_the_model(self):
        for command, expected in (("git status", "allow"), ("npm test", "pass"), ("rm safe.py", "ask"), ("ls safe.py", "pass")):
            self.assertEqual(self.judge(command).action, expected, command)
        self.assertEqual(self.server.seen, [])

    def test_only_the_script_is_sent(self):
        self.write("data.csv", "PRIVATE\n")
        for command in ("python safe.py data.csv", "python -u safe.py data.csv", "bash -e safe.py data.csv",
                        "python -P safe.py data.csv", "bash -C safe.py data.csv"):
            self.judge(command)
        self.assertEqual(len(self.server.seen), 5)
        self.assertNotIn("PRIVATE", "".join(self.server.seen))
        for command in ('python -c "print(1)" data.csv', "python -m unittest data.csv", "bash -c 'echo $1' _ data.csv",
                        "bash -lc 'echo hi' data.csv", "node -e 1 data.csv", "perl -ne print data.csv",
                        "npx prettier data.csv", "bunx prettier data.csv", "npm exec prettier data.csv", "pwsh -Command ls data.csv"):
            self.judge(command)
        self.assertEqual(len(self.server.seen), 5, self.server.seen[5:])

    def test_data_paths_are_not_sent(self):
        self.write("data/p.csv", "PRIVATE\n")
        self.write("tool", "#!/bin/sh\nWIPE\n")
        for command, expected in (("bash safe.py data/p.csv", "pass"), ("timeout 60 python safe.py data/p.csv", "pass"),
                                  ("time cat data/p.csv", "pass"), ("timeout 60 ./tool data/p.csv", "ask")):
            self.assertEqual(self.judge(command).action, expected, command)
        self.assertEqual(len(self.server.seen), 3)
        self.assertNotIn("PRIVATE", "".join(self.server.seen))

    def test_bad_reply_warns_once_and_passes(self):
        self.server.reply = "not json"
        self.assertEqual([self.judge("python wipe.py").action for _ in range(2)], ["pass", "pass"])
        self.assertEqual(len(loop.take_warnings("s1")), 1)

    def test_repo_cannot_set_the_model(self):
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.write(".agents/guard.toml", self.table)
        self.assertEqual(self.judge("python wipe.py").action, "pass")
        self.assertEqual(self.server.seen, [])
