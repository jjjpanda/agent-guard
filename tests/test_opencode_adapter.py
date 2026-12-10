import json
import subprocess
import sys
from pathlib import Path

from unittest import mock

from agent_guard.adapters import opencode
from agent_guard.core import loop
from agent_guard.core.event import Decision

from .helpers import IDENTITY, RepoCase

ENTRY = Path(__file__).resolve().parents[1] / "guard.py"


class AdapterTest(RepoCase):
    def call(self, event, tool="", args=None, **extra):
        return opencode.handle({"event": event, "tool": tool, "args": args or {}, "session": "o1", "cwd": str(self.repo)}
                               | extra)

    def test_edit_args_map(self):
        event = opencode.to_event({"event": "pre", "tool": "edit", "cwd": "/w",
                                   "args": {"filePath": "a.py", "oldString": "x", "newString": "y"}})
        self.assertEqual((event.tool, event.path, event.edits[0]["new"]), ("edit", "a.py", "y"))

    def test_apply_patch_checks_each_file(self):
        self.write("a.py", "x = 1\ny = 2\n")
        self.write("CLAUDE.md", "rules\n")
        body = ["*** Update File: a.py", "@@", " x = 1", "-y = 2", "+y = 3", "*** Add File: b.py", "+z = 1"]
        wrap = lambda lines: "\n".join(["*** Begin Patch", *lines, "*** End Patch"])
        clean = wrap(body)
        leaked = clean.replace("+y = 3", f"+y = '{IDENTITY['email']}'")
        protected = wrap(body + ["*** Delete File: CLAUDE.md"])
        moved = wrap(["*** Update File: a.py", "*** Move to: c.py"])
        onto_rules = wrap(["*** Update File: a.py", "*** Move to: CLAUDE.md"])
        cases = {clean: "allow", leaked: "deny", protected: "force_ask", moved: "allow", onto_rules: "force_ask", "garbage": "ask"}
        found = {k: self.call("pre", "apply_patch", {"patchText": k})["decision"] for k in cases}
        self.assertEqual(found, cases)

    def test_pre_decisions(self):
        self.write("CLAUDE.md", "rules\n")
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\nallow_tools = ["safe_*"]\n')
        cases = {
            ("write", json.dumps({"filePath": "a.py", "content": f"x = '{IDENTITY['email']}'\n"})): "deny",
            ("write", json.dumps({"filePath": "CLAUDE.md", "content": "x\n"})): "force_ask",
            ("bash", json.dumps({"command": "git status"})): "approve",
            ("bash", json.dumps({"command": "ls"})): "allow",
            ("bash", json.dumps({"command": "python a.py"})): "ask",
            ("safe_read", "{}"): "approve",
            ("other_write", "{}"): "allow",
        }
        found = {k: self.call("pre", k[0], json.loads(k[1]))["decision"] for k in cases}
        self.assertEqual(found, cases)

    def test_read_and_fetch_args_map(self):
        cases = {"read": ({"filePath": "a.py"}, "read", []), "glob": ({"path": "src", "pattern": "*.py"}, "read", ["*.py"]),
                 "grep": ({"path": "src", "include": "*.ts"}, "read", ["*.ts"]),
                 "webfetch": ({"url": "https://x.y"}, "fetch", [])}
        for name, (args, tool, patterns) in cases.items():
            event = opencode.to_event({"event": "pre", "tool": name, "cwd": "/w", "args": args})
            self.assertEqual((event.tool, event.patterns), (tool, patterns), name)
        self.assertEqual(opencode.to_event({"tool": "webfetch", "args": {"url": "https://x.y"}}).url, "https://x.y")
        event = opencode.to_event({"tool": "bash", "cwd": "/w", "args": {"command": "ls", "workdir": "/w/sub"}})
        self.assertEqual(event.cwd, "/w/sub")
        event = opencode.to_event({"event": "stop", "retry": True, "reply": "done"})
        self.assertEqual((event.stop_retry, event.reply), (True, "done"))

    def test_pre_forwards_warnings(self):
        with mock.patch("agent_guard.core.guard.decide", return_value=Decision("allow", warnings=["w1"])):
            out = self.call("pre", "write", {"filePath": str(self.repo / "a.rb"), "content": "x\n"})
        self.assertEqual(out, {"decision": "allow", "reason": "", "warnings": ["w1"]})

    def test_post_records_edit_and_patch(self):
        self.write(".agents/guard.toml", 'disable = ["prose"]\nstop_retries = 1\n')
        self.write("a.py", "x = 1\n")
        self.call("post", "edit", {"filePath": str(self.repo / "a.py"), "oldString": "x = 1", "newString": "x = 2"})
        self.assertTrue(self.call("stop")["block"])
        self.assertEqual(self.call("stop", retry=True), {})
        self.call("post", "apply_patch", {"patchText": "*** Begin Patch\n*** Add File: b.py\n+y = 1\n*** End Patch"})
        self.assertTrue(self.call("stop")["block"])

    def test_context_first_turn_adds_rules_and_warnings(self):
        first, later = self.call("context", first=True)["text"], self.call("context")["text"]
        self.assertIn(later, first)
        self.assertNotEqual(first, later)
        loop.queue_warnings("o1", ["prose miss"])
        self.assertIn("prose miss", self.call("context")["text"])
        self.assertNotIn("prose miss", self.call("context")["text"])

    def test_stop_loop(self):
        self.assertEqual(self.call("stop"), {})
        self.call("post", "write", {"filePath": "a.py", "content": "x = 1\n"})
        out = self.call("stop")
        self.assertTrue(out["block"])
        self.assertIn('gate --dirty "o1" --changed --run-tests', out["reason"])

    def test_crash_fails_closed(self):
        def run(payload):
            out = subprocess.run([sys.executable, "-I", "-S", str(ENTRY), "opencode"], input=json.dumps(payload).encode(),
                                 capture_output=True, timeout=30)
            return json.loads(out.stdout)
        self.assertEqual(run({"event": "pre", "tool": "write", "args": {"filePath": 1}})["decision"], "ask")
        self.assertTrue(run({"event": "stop", "session": ["bad"]})["block"])
        self.assertEqual(run({"event": "stop", "session": ["bad"], "retry": True}), {})
