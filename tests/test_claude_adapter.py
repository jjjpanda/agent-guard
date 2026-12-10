import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from agent_guard.adapters import claude
from agent_guard.core import brevity, loop
from agent_guard.core.config import GUARD_ROOT
from agent_guard.core.rules import MANUAL_ONLY

from .helpers import IDENTITY, RepoCase

ENTRY = Path(__file__).resolve().parents[1] / "guard.py"
SAMPLE = ENTRY.parent / "hooks.sample.json"


def run_hook(stdin: bytes) -> dict:
    out = subprocess.run([sys.executable, "-I", "-S", str(ENTRY), "claude"], input=stdin, capture_output=True, timeout=30)
    return json.loads(out.stdout) if out.stdout.strip() else {}


def pre(payload: dict) -> dict:
    return payload | {"hook_event_name": "PreToolUse", "session_id": "s1"}


class AdapterTest(RepoCase):
    def test_gate_command_approved(self):
        for command, expected in (("git status", None), ("python other.py", "ask"), ("node a.js", "ask")):
            out = claude.handle(pre({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": command},
                                     "permission_mode": "auto"}))
            self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), expected, command)
        gate = loop.verify_command("s1")
        out = claude.handle(pre({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": gate},
                                 "permission_mode": "auto"}))
        self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "allow")

    def test_edit_payload_denied(self):
        self.write("a.py", "x = 1\n")
        payload = pre({"tool_name": "Edit", "cwd": str(self.repo),
                       "tool_input": {"file_path": "a.py", "old_string": "x = 1", "new_string": f"x = '{IDENTITY['email']}'"}})
        specific = claude.handle(payload)["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny")

    def test_multiedit_payload(self):
        self.write("a.py", "x = 1\n")
        payload = pre({"tool_name": "MultiEdit", "cwd": str(self.repo), "tool_input": {
            "file_path": str(self.repo / "a.py"), "edits": [{"old_string": "x = 1", "new_string": f"x = '{IDENTITY['email']}'"}]}})
        self.assertEqual(claude.handle(payload)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allow_emits_nothing(self):
        payload = pre({"tool_name": "Write", "cwd": str(self.repo), "tool_input": {"file_path": "a.py", "content": "x = 1\n"}})
        self.assertEqual(claude.handle(payload), {})

    def test_force_ask_maps_to_ask_only_in_default_mode(self):
        payload = pre({"tool_name": "Write", "cwd": str(self.repo), "tool_input": {"file_path": "AGENTS.md", "content": "x"}})
        expected = {"default": "ask", None: "ask", "auto": "deny", "acceptEdits": "deny", "bypassPermissions": "deny", "plan": "deny"}
        for mode, action in expected.items():
            specific = claude.handle(payload | ({"permission_mode": mode} if mode else {}))["hookSpecificOutput"]
            self.assertEqual(specific["permissionDecision"], action, mode)
            if action == "deny":
                self.assertTrue(specific["permissionDecisionReason"].startswith(MANUAL_ONLY))

    def test_plain_ask_stays_ask_in_auto_mode(self):
        payload = pre({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "echo x > a.py"}, "permission_mode": "auto"})
        self.assertEqual(claude.handle(payload)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_warning_goes_to_additional_context(self):
        loop.queue_warnings("s1", ["queued warn"])
        out = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertIn("queued warn", out["hookSpecificOutput"]["additionalContext"])
        again = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertNotIn("queued warn", again["hookSpecificOutput"]["additionalContext"])

    def test_notebook_edit_checks_new_source(self):
        leak_payload = pre({"tool_name": "NotebookEdit", "cwd": str(self.repo),
                            "tool_input": {"notebook_path": "lab/a.ipynb", "new_source": f"x = '{IDENTITY['email']}'\n"}})
        self.assertEqual(claude.handle(leak_payload)["hookSpecificOutput"]["permissionDecision"], "deny")
        ok_payload = pre({"tool_name": "NotebookEdit", "cwd": str(self.repo),
                          "tool_input": {"notebook_path": "lab/a.ipynb", "new_source": "x = 1\n"}})
        self.assertEqual(claude.handle(ok_payload), {})
        empty_payload = pre({"tool_name": "NotebookEdit", "cwd": str(self.repo),
                             "tool_input": {"notebook_path": "lab/a.ipynb", "new_source": ""}})
        self.assertEqual(claude.handle(empty_payload), {})

    def test_read_tools(self):
        self.write(".agents/guard.toml", 'firewall = ["secret"]\n')
        for name, data in (("Read", {"file_path": "secret/a"}), ("Glob", {"pattern": "secret/*"}),
                           ("Grep", {"pattern": "x", "path": "secret"})):
            out = claude.handle(pre({"tool_name": name, "cwd": str(self.repo), "tool_input": data}))
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", name)

    def test_unknown_tool_defers_unless_allowed(self):
        self.write("../.agents/guard.toml", 'allow_tools = ["mcp__safe__*"]\n')
        verdict = {}
        for name in ("mcp__safe__read", "mcp__other__write"):
            out = claude.handle(pre({"tool_name": name, "cwd": str(self.repo), "tool_input": {}}))
            verdict[name] = out.get("hookSpecificOutput", {}).get("permissionDecision")
        self.assertEqual(verdict, {"mcp__safe__read": "allow", "mcp__other__write": None})

    def test_webfetch_github_denied(self):
        cases = (("https://github.com/o/r/pull/1", "deny"), ("https://user@github.com/a", "deny"),
                 ("https://docs.github.com/en", None), ("https://example.com", None), (None, None))
        for url, expected in cases:
            out = claude.handle(pre({"tool_name": "WebFetch", "cwd": str(self.repo), "tool_input": {"url": url}}))
            self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), expected, url)
        post = {"hook_event_name": "PostToolUse", "tool_name": "WebFetch", "cwd": str(self.repo), "tool_input": {"url": "x"}}
        self.assertNotIn("permissionDecision", claude.handle(post).get("hookSpecificOutput", {}))

    def test_brevity_context(self):
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)}
        expected = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": brevity.PROMPT}}
        self.assertEqual(claude.handle(payload), expected)
        self.write(".agents/guard.toml", 'disable = ["brevity"]\n')
        self.assertEqual(claude.handle(payload), {})

    def test_post_tool_adds_no_context(self):
        payload = {"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": str(self.repo), "tool_name": "Write",
                   "tool_input": {"file_path": "a.py", "content": "x = 1\n"}}
        self.assertEqual(claude.handle(payload), {})

    def test_limits_from_stop_reach_prompt(self):
        self.write("check.py", "import json\nprint(json.dumps({'passed': True, 'limits': {'line_ideas': 4}}))\n")
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        claude.handle({"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "hi"})
        out = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertIn("at most 4 clauses on one line", out["hookSpecificOutput"]["additionalContext"])
        other = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s2", "cwd": str(self.repo)})
        self.assertEqual(other, out)
        claude.handle({"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": ""})
        self.write("../.agents/guard.toml", 'prose_command = "missing-strata score"\n')
        claude.handle({"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "hi"})
        kept = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertIn("at most 4 clauses on one line", kept["hookSpecificOutput"]["additionalContext"])
        self.write(".agents/guard.toml", 'disable = ["prose"]\n')
        claude.handle({"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "hi"})
        out = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertEqual(out["hookSpecificOutput"]["additionalContext"], brevity.PROMPT)

    def test_self_on_session_start(self):
        payload = {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(self.repo)}
        self.assertIn("Act as a self", brevity.SELF)
        expected = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": brevity.SELF}}
        self.assertEqual(claude.handle(payload), expected)
        self.write(".agents/guard.toml", 'disable = ["self"]\n')
        self.assertEqual(claude.handle(payload), {})

    def test_self_empty_without_readme(self):
        with mock.patch.object(brevity, "GUARD_ROOT", self.repo):
            self.assertEqual(brevity.self_prompt(), "")


class WiringTest(unittest.TestCase):
    def test_sample_hooks(self):
        spec = json.loads(SAMPLE.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(set(spec), {"PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop"})
        self.assertEqual(set(spec["PreToolUse"][0]["matcher"].split("|")), set(claude.TOOLS) | {"mcp__.*"})
        edits = {name for name, kind in claude.TOOLS.items() if kind in ("edit", "write")}
        self.assertEqual(set(spec["PostToolUse"][0]["matcher"].split("|")), edits)


class FailSafeTest(RepoCase):
    def test_malformed_payloads_ask(self):
        for stdin in (b"not json", b"[1]", b'{"hook_event_name": "PreToolUse"}', b""):
            out = run_hook(stdin)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask", stdin)

    def test_internal_error_asks(self):
        payload = pre({"tool_name": "Edit", "cwd": str(self.repo), "tool_input": {"file_path": "a.py", "edits": "bad"}})
        out = run_hook(json.dumps(payload).encode())
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_post_error_is_silent(self):
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Edit", "cwd": str(self.repo),
                   "tool_input": {"file_path": "a.py", "edits": "bad"}}
        self.assertEqual(run_hook(json.dumps(payload).encode()), {})

    def test_session_start_error_is_silent(self):
        self.write(".agents/guard.toml", "disable = [\n")
        payload = {"hook_event_name": "SessionStart", "cwd": str(self.repo)}
        self.assertEqual(run_hook(json.dumps(payload).encode()), {})

    def test_end_to_end_deny(self):
        self.write(".agents/guard.toml", 'leak_patterns = ["\\\\bEND2END\\\\b"]\n')
        payload = pre({"tool_name": "Write", "cwd": str(self.repo), "tool_input": {"file_path": "a.c", "content": "char *e = \"END2END\";\n"}})
        out = run_hook(json.dumps(payload).encode())
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
