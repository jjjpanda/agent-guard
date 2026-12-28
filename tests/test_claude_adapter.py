import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from agent_guard.adapters import claude
from agent_guard.core import allow, brevity, db, loop, notes, prose
from agent_guard.core.event import USER
from agent_guard.core.rules import MANUAL_ONLY
from agent_guard.core.state import load, session_file

from .helpers import RepoCase

ROOT = Path(__file__).resolve().parents[1]
ENTRY = Path(__file__).resolve().parent / "guard_entry.py"
SAMPLE = ROOT / "hooks.sample.json"


def run_hook(stdin: bytes) -> dict:
    out = subprocess.run([sys.executable, "-I", "-S", str(ENTRY), "claude"], input=stdin, capture_output=True, timeout=90)
    return json.loads(out.stdout) if out.stdout.strip() else {}


def pre(payload: dict) -> dict:
    return payload | {"hook_event_name": "PreToolUse", "session_id": "s1"}


class AdapterTest(RepoCase):
    def test_gate_command_approved(self):
        for command, expected in (("git status", None), ("python other.py", None), ("git push", "ask")):
            out = claude.handle(pre({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": command},
                                     "permission_mode": "auto"}))
            self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), expected, command)
        gate = allow.guard_command("gate", "--changed", "--run-tests")
        out = claude.handle(pre({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": gate},
                                 "permission_mode": "auto"}))
        self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "allow")

    def test_arrow_writes_in_bash_only(self):
        for tool, command, expected in (("Bash", "echo x ->CLAUDE.md", "ask"), ("Bash", "echo x=>CLAUDE.md", "ask"),
                                        ("Bash", "echo 'x ->CLAUDE.md'", None), ("PowerShell", "echo x ->CLAUDE.md", None),
                                        ("PowerShell", "echo x=>CLAUDE.md", None), ("PowerShell", "echo x >CLAUDE.md", "ask"),
                                        ("PowerShell", "$i-->CLAUDE.md", "ask"),
                                        ("PowerShell", 'bash -c "echo x ->CLAUDE.md"', "ask")):
            out = claude.handle(pre({"tool_name": tool, "cwd": str(self.repo), "tool_input": {"command": command}}))
            self.assertEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), expected, (tool, command))

    def test_edit_payload_denied(self):
        self.write(".agents/guard.toml", 'firewall = ["sealed"]\n')
        payload = pre({"tool_name": "Edit", "cwd": str(self.repo),
                       "tool_input": {"file_path": "sealed/a.py", "old_string": "x = 1", "new_string": "x = 2"}})
        specific = claude.handle(payload)["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny")

    def test_multiedit_payload(self):
        self.write(".agents/guard.toml", 'firewall = ["sealed"]\n')
        payload = pre({"tool_name": "MultiEdit", "cwd": str(self.repo), "tool_input": {
            "file_path": str(self.repo / "sealed" / "a.py"), "edits": [{"old_string": "x = 1", "new_string": "x = 2"}]}})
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
                self.assertTrue(specific["permissionDecisionReason"].startswith(f"{USER}\n{MANUAL_ONLY}"))

    def test_plain_ask_stays_ask_in_auto_mode(self):
        powershell = pre({"tool_name": "PowerShell", "cwd": str(self.repo), "tool_input": {"command": "Set-Content CLAUDE.md x"}})
        self.assertNotEqual(claude.handle(powershell), {})
        payload = pre({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "rm a.py"}, "permission_mode": "auto"})
        self.assertEqual(claude.handle(payload)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_warning_goes_to_additional_context(self):
        loop.queue_warnings("s1", ["queued warn"])
        out = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertIn("queued warn", out["hookSpecificOutput"]["additionalContext"])
        again = claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertNotIn("queued warn", again["hookSpecificOutput"]["additionalContext"])

    def test_notebook_edit_checks_new_source(self):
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

    def test_unknown_tool_defers(self):
        self.assertEqual(claude.handle(pre({"tool_name": "mcp__x__read", "cwd": str(self.repo), "tool_input": {}})), {})

    def test_brevity_context(self):
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)}
        expected = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": brevity.PROMPT}}
        self.assertEqual(claude.handle(payload), expected)
        self.write(".agents/guard.toml", 'disable = ["brevity"]\n')
        self.assertEqual(claude.handle(payload), {})

    def sign(self, name, caller, app="claude"):
        db.rows("INSERT INTO agents (name, app, repo, caller) VALUES (?, ?, '', ?)", name, app, caller)

    def titles(self, **extra):
        payload = {"session_id": "s1", "cwd": str(self.repo)} | extra
        return [claude.handle(payload | {"hook_event_name": name}).get("hookSpecificOutput", {}).get("sessionTitle")
                for name in ("SessionStart", "UserPromptSubmit")]

    def test_session_title_is_agent_name(self):
        self.sign("claude-ab12", "s1")
        self.assertEqual(self.titles(), ["claude-ab12"] * 2)
        self.write(".agents/guard.toml", 'disable = ["brevity"]\n')
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)}
        expected = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "sessionTitle": "claude-ab12"}}
        self.assertEqual(claude.handle(payload), expected)

    def test_user_title_is_kept(self):
        self.sign("claude-ab12", "s1")
        self.assertEqual(self.titles(session_title="my chat"), [None] * 2)

    def test_unsigned_session_gets_no_title(self):
        self.sign("claude-ab12", "s2")
        self.sign("codex-ab12", "s1", "codex")
        self.assertEqual(self.titles(), [None] * 2)
        self.assertEqual(self.titles(session_id=""), [None] * 2)

    def test_post_tool_adds_no_context(self):
        payload = {"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": str(self.repo), "tool_name": "Write",
                   "tool_input": {"file_path": "a.py", "content": "x = 1\n"}}
        self.assertEqual(claude.handle(payload), {})

    def test_unscored_reply_warns_and_coref_can_be_off(self):
        self.write("check.py", "import json, sys\nif '--no-coref' not in sys.argv:\n    sys.exit('strata: not ready')\n"
                               "print(json.dumps({'passed': True, 'limits': {'line_ideas': 4}}))\n")
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "hi"}
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)}
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.assertEqual(claude.handle(stop), {})
        self.assertEqual(claude.handle(stop), {})
        text = claude.handle(prompt)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(text.count("not scored. Tell the user why: strata: not ready"), 1)
        self.assertEqual(claude.handle(stop), {})
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\nprose_coref = false\n')
        self.assertEqual(claude.handle(stop), {})
        text = claude.handle(prompt)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("not scored", text)
        self.assertIn("at most 4 clauses on one line", text)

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

    def test_unscored_warning_stays_until_a_reply_is_scored(self):
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "hi"}
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.write("check.py", "import json\nprint(json.dumps({'passed': False, 'report': 'too long'}))\n")
        self.assertEqual(claude.handle(stop), {})
        self.write("check.py", "import sys\nsys.exit('strata: not ready')\n")
        self.assertEqual(claude.handle(stop), {})
        self.assertTrue(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))
        self.write("../.agents/guard.toml", 'prose_command = "missing-strata score"\n')
        self.assertEqual(claude.handle(stop), {})
        self.assertTrue(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))
        self.assertEqual(claude.handle(stop | {"last_assistant_message": ""}), {})
        self.assertTrue(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.write("check.py", "import json\nprint(json.dumps({'passed': True, 'limits': {'line_ideas': 4}}))\n")
        self.assertEqual(claude.handle(stop), {})
        self.assertFalse(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))

    def test_self_on_session_start(self):
        payload = {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(self.repo)}
        self.assertIn("Act as a self", brevity.SELF)
        self.assertIn("replies, docs, specs and PRs.\n", brevity.SELF)
        self.assertNotIn("Human owns the boundaries", brevity.SELF)
        self.enterContext(mock.patch.object(notes, "start", return_value=""))
        note = brevity.UNTRUSTED.format(root=self.repo.as_posix())
        def context():
            return claude.handle(payload)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context(), f"{brevity.SELF}\n{brevity.FEEDBACK}\n{note}")
        self.write(".agents/guard.toml", 'disable = ["self", "feedback"]\n')
        self.assertEqual(context(), note)
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(claude.handle(payload), {})

    def test_self_empty_without_readme(self):
        with mock.patch.object(brevity, "GUARD_ROOT", self.repo):
            self.assertEqual(brevity.self_prompt(), "")

    def test_prose_miss_warns_without_blocking(self):
        self.write("../.agents/guard.toml", 'prose_command = "\\"python\\" check.py score -"\n')
        self.write("check.py", "import json\nprint(json.dumps({'passed': False, 'report': 'too long'}))\n")
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)}
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "bad"}
        for _ in range(3):
            self.assertEqual(claude.handle(stop), {})
            text = claude.handle(prompt)["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"{prose.NEXT_TURN}\ntoo long\nFor detail", text)
            self.assertRegex(text, r"draft\.md[\"']? --detail")
        claude.handle(stop)
        self.write("check.py", "import json\nprint(json.dumps({'passed': True}))\n")
        claude.handle(stop)
        self.assertNotIn("too long", claude.handle(prompt)["hookSpecificOutput"]["additionalContext"])


class WiringTest(unittest.TestCase):
    def test_sample_hooks(self):
        spec = json.loads(SAMPLE.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(set(spec), {"PreToolUse", "SessionStart", "UserPromptSubmit", "Stop"})
        self.assertEqual(set(spec["PreToolUse"][0]["matcher"].split("|")), set(claude.TOOLS))


class FailSafeTest(RepoCase):
    def test_malformed_payloads_ask(self):
        for stdin in (b"not json", b"[1]", b'{"hook_event_name": "PreToolUse"}', b""):
            out = run_hook(stdin)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask", stdin)

    def test_internal_error_asks(self):
        payload = pre({"tool_name": "Edit", "cwd": str(self.repo), "tool_input": {"file_path": ["bad"]}})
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
        self.write(".agents/guard.toml", 'firewall = ["sealed"]\n')
        payload = pre({"tool_name": "Write", "cwd": str(self.repo), "tool_input": {"file_path": "sealed/a.c", "content": "x\n"}})
        out = run_hook(json.dumps(payload).encode())
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
