import json
import subprocess
import sys
from pathlib import Path

from agent_guard.adapters import opencode

from .helpers import RepoCase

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
        commented = clean.replace("+y = 3", "+y = 3  # why")
        protected = wrap(body + ["*** Delete File: CLAUDE.md"])
        moved = wrap(["*** Update File: a.py", "*** Move to: c.py"])
        cases = {clean: "allow", commented: "deny", protected: "ask", moved: "ask", "garbage": "ask"}
        found = {k: self.call("pre", "apply_patch", {"patchText": k})["decision"] for k in cases}
        self.assertEqual(found, cases)

    def test_pre_decisions(self):
        self.write("CLAUDE.md", "rules\n")
        self.write(".agents/guard.toml", 'allow = ["git status *"]\nallow_tools = ["safe_*"]\n')
        cases = {
            ("write", json.dumps({"filePath": "a.py", "content": "# note\nx = 1\n"})): "deny",
            ("write", json.dumps({"filePath": "CLAUDE.md", "content": "x\n"})): "ask",
            ("bash", json.dumps({"command": "git status"})): "approve",
            ("bash", json.dumps({"command": "ls"})): "allow",
            ("safe_read", "{}"): "approve",
            ("other_write", "{}"): "ask",
        }
        found = {k: self.call("pre", k[0], json.loads(k[1]))["decision"] for k in cases}
        self.assertEqual(found, cases)

    def test_context_first_turn_adds_rules(self):
        first, later = self.call("context", first=True)["text"], self.call("context")["text"]
        self.assertIn(later, first)
        self.assertNotEqual(first, later)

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
