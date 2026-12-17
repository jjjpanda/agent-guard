import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from agent_guard.adapters import claude
from agent_guard.core import brevity, loop, prose
from agent_guard.core.rules import MANUAL_ONLY
from agent_guard.core.state import load, save, session_file

from .helpers import RepoCase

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
                self.assertTrue(specific["permissionDecisionReason"].startswith(MANUAL_ONLY))

    def test_plain_ask_stays_ask_in_auto_mode(self):
        powershell = pre({"tool_name": "PowerShell", "cwd": str(self.repo), "tool_input": {"command": "Set-Content CLAUDE.md x"}})
        self.assertNotEqual(claude.handle(powershell), {})
        payload = pre({"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": "echo x > a.py"}, "permission_mode": "auto"})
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

    def test_unscored_reply_does_not_credit_strikes_or_clear_warnings(self):
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "hi"}
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.write("check.py", "import json\nprint(json.dumps({'passed': False, 'report': 'too long'}))\n")
        self.assertEqual(claude.handle(stop), {})
        self.assertEqual(load(session_file("s1", "prose_strikes"), 0), 1)
        self.write("check.py", "import sys\nsys.exit('strata: not ready')\n")
        self.assertEqual(claude.handle(stop), {})
        self.assertEqual(load(session_file("s1", "prose_strikes"), 0), 1)
        self.assertTrue(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))
        self.write("../.agents/guard.toml", 'prose_command = "missing-strata score"\n')
        self.assertEqual(claude.handle(stop), {})
        self.assertEqual(load(session_file("s1", "prose_strikes"), 0), 1)
        self.assertTrue(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))
        self.assertEqual(claude.handle(stop | {"last_assistant_message": ""}), {})
        self.assertEqual(load(session_file("s1", "prose_strikes"), 0), 1)
        self.assertTrue(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.write("check.py", "import json\nprint(json.dumps({'passed': True, 'limits': {'line_ideas': 4}}))\n")
        self.assertEqual(claude.handle(stop), {})
        self.assertEqual(load(session_file("s1", "prose_strikes"), 0), 0)
        self.assertFalse(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))

    def test_reshaped_distinguishes_unverified_and_passed(self):
        self.assertIn("suggested a reshape", prose.reshaped({"fixed": "short reply"}))
        self.assertNotIn("reshaped it to pass", prose.reshaped({"fixed": "short reply"}))
        self.assertIn("reshaped it to pass", prose.reshaped({"fixed": "short reply", "fixed_passed": True}))
        self.assertNotIn("suggested a reshape", prose.reshaped({"fixed": "short reply", "fixed_passed": True}))
        self.assertEqual(prose.reshaped({"fixed": "   "}), "")

    def test_self_on_session_start(self):
        payload = {"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(self.repo)}
        self.assertIn("Act as a self", brevity.SELF)
        note = brevity.UNTRUSTED.format(root=self.repo.as_posix())
        def context():
            return claude.handle(payload)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context(), f"{brevity.SELF}\n{note}")
        self.write(".agents/guard.toml", 'disable = ["self", "leak"]\n')
        self.assertEqual(context(), note)
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(claude.handle(payload), {})
        self.write(".agents/guard.toml", 'disable = ["leak"]\n')
        self.assertEqual(context(), brevity.SELF.replace(brevity.LEAK_CLAUSE, ""))
        self.assertIn(brevity.LEAK_CLAUSE, brevity.SELF)

    def test_self_empty_without_readme(self):
        with mock.patch.object(brevity, "GUARD_ROOT", self.repo):
            self.assertEqual(brevity.self_prompt(), "")

    def _msg(self, mid: str, index: int, final: bool, delta: str) -> dict:
        return {
            "hook_event_name": "MessageDisplay",
            "session_id": "s1",
            "cwd": str(self.repo),
            "message_id": mid,
            "index": index,
            "final": final,
            "delta": delta,
        }

    def test_message_display_passes_through_before_blocking_strike(self):
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.write("check.py", "raise SystemExit('should not run')\n")
        self.assertEqual(claude.handle(self._msg("m1", 0, False, "line 1\n")), {})
        self.assertEqual(claude.handle(self._msg("m1", 1, True, "line 2")), {})

    def test_message_display_holds_hides_and_caches_for_stop(self):
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.write("check.py",
                   "import json, pathlib\n"
                   "p = pathlib.Path('calls.txt')\n"
                   "p.write_text(p.read_text() + 'x' if p.exists() else 'x')\n"
                   "print(json.dumps({'passed': False, 'report': 'too long'}))\n")
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "bad"}
        self.assertEqual(claude.handle(stop), {})
        self.assertEqual((self.repo / "calls.txt").read_text(), "x")
        self.assertEqual(claude.handle(self._msg("m1", 0, False, "part 1\n"))["hookSpecificOutput"]["displayContent"], "")
        hidden = claude.handle(self._msg("m1", 1, True, "part 2\n"))["hookSpecificOutput"]["displayContent"]
        self.assertEqual(hidden, loop.HELD)
        self.assertEqual((self.repo / "calls.txt").read_text(), "xx")
        blocked = claude.handle(stop | {"last_assistant_message": "part 1\npart 2"})
        self.assertEqual(blocked["decision"], "block")
        self.assertEqual((self.repo / "calls.txt").read_text(), "xx")
        self.assertEqual(claude.handle(self._msg("m2", 0, True, "rewritten")), {})
        self.assertEqual(claude.handle(stop | {"stop_hook_active": True, "last_assistant_message": "rewritten"}), {})

    def test_message_display_flushes_on_pass_and_error(self):
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\nprose_strikes = 1\n')
        self.write("check.py",
                   "import json, pathlib\n"
                   "p = pathlib.Path('calls.txt')\n"
                   "p.write_text(p.read_text() + 'x' if p.exists() else 'x')\n"
                   "print(json.dumps({'passed': True, 'limits': {'line_ideas': 4}}))\n")
        self.assertEqual(claude.handle(self._msg("m1", 0, False, "hello\n"))["hookSpecificOutput"]["displayContent"], "")
        flushed = claude.handle(self._msg("m1", 1, True, "world"))["hookSpecificOutput"]["displayContent"]
        self.assertEqual(flushed, "hello\nworld")
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "hello\nworld"}
        self.assertEqual(claude.handle(stop), {})
        self.assertEqual((self.repo / "calls.txt").read_text(), "x")
        self.write("check.py",
                   "import pathlib, sys\n"
                   "p = pathlib.Path('calls.txt')\n"
                   "p.write_text(p.read_text() + 'x' if p.exists() else 'x')\n"
                   "sys.exit('strata: not ready')\n")
        self.assertEqual(claude.handle(self._msg("m2", 0, False, "a\n"))["hookSpecificOutput"]["displayContent"], "")
        self.assertEqual(claude.handle(self._msg("m2", 1, True, "b"))["hookSpecificOutput"]["displayContent"], "a\nb")
        self.assertEqual(claude.handle(stop | {"last_assistant_message": "a\nb"}), {})
        self.assertEqual((self.repo / "calls.txt").read_text(), "xx")
        self.assertTrue(any(w.startswith(prose.UNSCORED) for w in load(session_file("s1", "warnings"), [])))

    def test_message_display_skips_when_edits_unverified(self):
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\nprose_strikes = 1\n')
        self.write("check.py", "raise SystemExit('should not run')\n")
        claude.handle({"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "s1", "cwd": str(self.repo),
                       "tool_input": {"file_path": "a.py", "content": "x = 1\n"}})
        self.assertEqual(claude.handle(self._msg("m1", 0, False, "wait")), {})

    def _hold(self, result: dict) -> None:
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\nprose_strikes = 1\n')
        self.write("check.py", f"import json\nprint(json.dumps({result!r}))\n")
        self.assertEqual(self._shown("m1", 0, False, "a\n"), "")

    def _shown(self, *message) -> str | None:
        return claude.handle(self._msg(*message)).get("hookSpecificOutput", {}).get("displayContent")

    def test_message_display_flushes_when_edit_lands_mid_message(self):
        self._hold({"passed": False})
        claude.handle({"hook_event_name": "PostToolUse", "tool_name": "Write", "session_id": "s1", "cwd": str(self.repo),
                       "tool_input": {"file_path": "a.py", "content": "x = 1\n"}})
        self.assertEqual(self._shown("m1", 1, False, "b\n"), "")
        self.assertEqual(self._shown("m1", 2, True, ""), "a\nb\n")

    def test_message_display_stays_visible_when_holding_starts_mid_message(self):
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.assertIsNone(self._shown("m1", 0, False, "a\n"))
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\nprose_strikes = 1\n')
        self.assertIsNone(self._shown("m1", 1, False, "b\n"))
        self.assertIsNone(self._shown("m1", 2, True, "c"))

    def test_message_display_flushes_when_scoring_or_caching_raises(self):
        for name in ("score", "save", "split"):
            self._hold({"passed": False})
            with mock.patch.object(loop, name, side_effect=OSError("disk")):
                self.assertEqual(self._shown("m1", 1, True, "b"), "a\nb", name)

    def test_message_display_flushes_unscored_failure(self):
        self._hold({"passed": False, "error": "not ready"})
        self.assertEqual(self._shown("m1", 1, True, "b"), "a\nb")

    def test_message_display_restores_hidden_text_without_rewrite(self):
        self._hold({"passed": False})
        self.assertEqual(self._shown("m1", 1, True, "b"), loop.HELD)
        self.assertEqual(self._shown("m2", 0, True, "c"), f"a\nb\n\n{loop.HELD}")
        claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertEqual(self._shown("m3", 0, False, "d\n"), "c\n\n")
        self.write("check.py", "import json\nprint(json.dumps({'passed': True}))\n")
        self.assertEqual(self._shown("m3", 1, True, "e"), "d\ne")
        self.assertIsNone(self._shown("m4", 0, True, "f"))

    def test_message_display_restores_blocked_reply_when_rewrite_is_interrupted(self):
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "a\nb"}
        for interrupted, shown in ((True, "a\nb\n\n"), (False, None)):
            self._hold({"passed": False})
            self.assertEqual(self._shown("m1", 1, True, "b"), loop.HELD)
            self.assertEqual(claude.handle(stop)["decision"], "block")
            if interrupted:
                claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
            self.assertEqual(self._shown("m2", 0, False, "c\n"), shown)

    def test_message_display_holds_final_batch_that_arrives_after_stop_blocks(self):
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "a\nb"}
        self._hold({"passed": False})
        self.assertEqual(claude.handle(stop)["decision"], "block")
        self.assertEqual(self._shown("m1", 1, True, "b"), loop.HELD)
        self.assertIsNone(self._shown("m2", 0, True, "rewritten"))

    def test_message_display_restores_hidden_text_when_next_batch_raises(self):
        self._hold({"passed": False})
        self.assertEqual(self._shown("m1", 1, True, "b"), loop.HELD)
        for name in ("will_prose_block", "buffer_delta"):
            save(session_file("s1", "hidden"), "a\nb")
            with mock.patch.object(loop, name, side_effect=OSError("disk")):
                self.assertEqual(self._shown("m2", 0, False, "c"), "a\nb\n\nc", name)

    def test_message_display_flushes_held_prefix_when_buffer_write_fails(self):
        self._hold({"passed": False})
        self.assertEqual(self._shown("m1", 1, False, "b\n"), "")
        with mock.patch.object(loop, "buffer_delta", side_effect=OSError("disk")):
            self.assertEqual(self._shown("m1", 2, False, "c\n"), "a\nb\nc\n")
        self.assertFalse(session_file("s1", "display").exists())
        self.assertIsNone(self._shown("m1", 3, False, "d\n"))
        self.assertIsNone(self._shown("m1", 4, True, "e"))

    def test_message_display_flushes_when_buffer_write_and_clear_fail(self):
        self._hold({"passed": False})
        with mock.patch.object(loop, "update", side_effect=TimeoutError("busy")), \
                mock.patch.object(loop, "save", side_effect=OSError("disk")):
            self.assertEqual(self._shown("m1", 1, False, "b\n"), "a\nb\n")

    def test_message_display_clears_only_matching_buffer_after_final_batch(self):
        buffer = session_file("s1", "display")
        for passed, shown in ((True, "a\nb"), (False, loop.HELD)):
            self._hold({"passed": passed})
            self.assertTrue(buffer.exists())
            self.assertEqual(self._shown("m1", 1, True, "b"), shown)
            self.assertFalse(buffer.exists())
            save(session_file("s1", "hidden"), "")
        other = {"id": "m2", "chunks": {"0": "x"}}
        save(buffer, other)
        self.assertEqual(self._shown("m3", 0, True, "c"), loop.HELD)
        self.assertEqual(load(buffer, {}), other)

    def test_message_display_scores_without_ask_and_stop_asks_only_on_visible_replies(self):
        stop = {"hook_event_name": "Stop", "session_id": "s1", "cwd": str(self.repo), "last_assistant_message": "a\nb"}
        for passed, shown, calls in ((True, "a\nb", ["quiet", "ask"]), (False, loop.HELD, ["quiet"])):
            self.write("../.agents/guard.toml", 'prose_command = "python check.py --ask"\nprose_strikes = 1\n')
            self.write("calls.txt", "")
            self.write("check.py",
                       "import json, sys\n"
                       "with open('calls.txt', 'a') as f:\n"
                       "    f.write('ask\\n' if '--ask' in sys.argv else 'quiet\\n')\n"
                       f"print(json.dumps({{'passed': {passed}}}))\n")
            save(session_file("s1", "prose_cache"), {"reply": "a\nb", "command": "stale", "result": {"passed": True}})
            self.assertEqual(self._shown("m1", 0, False, "a\n"), "")
            self.assertEqual(self._shown("m1", 1, True, "b"), shown)
            self.assertEqual(session_file("s1", "prose_cache").exists(), not passed)
            self.assertEqual(claude.handle(stop).get("decision"), None if passed else "block")
            self.assertEqual((self.repo / "calls.txt").read_text().split(), calls)

    def test_user_prompt_resets_stale_display_state(self):
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\nprose_strikes = 1\n')
        self.write("check.py", "import json\nprint(json.dumps({'passed': True}))\n")
        save(session_file("s1", "prose"), True)
        save(session_file("s1", "display"), {"id": "stale", "chunks": {"0": "old"}})
        claude.handle({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(self.repo)})
        self.assertEqual(claude.handle(self._msg("m1", 0, False, "fresh"))["hookSpecificOutput"]["displayContent"], "")
        self.assertEqual(claude.handle(self._msg("m1", 1, True, " text"))["hookSpecificOutput"]["displayContent"], "fresh text")


class WiringTest(unittest.TestCase):
    def test_sample_hooks(self):
        spec = json.loads(SAMPLE.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(set(spec), {"PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop", "MessageDisplay"})
        self.assertEqual(set(spec["PreToolUse"][0]["matcher"].split("|")), set(claude.TOOLS))
        edits = {name for name, kind in claude.TOOLS.items() if kind in ("edit", "write", "bash")}
        self.assertEqual(set(spec["PostToolUse"][0]["matcher"].split("|")), edits)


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

    def test_message_display_error_is_silent(self):
        self.write(".agents/guard.toml", "disable = [\n")
        payload = {"hook_event_name": "MessageDisplay", "cwd": str(self.repo), "delta": "hi"}
        self.assertEqual(run_hook(json.dumps(payload).encode()), {})

    def test_end_to_end_deny(self):
        self.write(".agents/guard.toml", 'firewall = ["sealed"]\n')
        payload = pre({"tool_name": "Write", "cwd": str(self.repo), "tool_input": {"file_path": "sealed/a.c", "content": "x\n"}})
        out = run_hook(json.dumps(payload).encode())
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
