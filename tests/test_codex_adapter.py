import json
import subprocess
import sys
from pathlib import Path

from agent_guard.adapters import codex

from .helpers import RepoCase

ENTRY = Path(__file__).resolve().parents[1] / "guard.py"
SAMPLE = ENTRY.parent / "hooks.codex.sample.json"


class AdapterTest(RepoCase):
    def pre(self, name, tool_input):
        out = codex.handle({"hook_event_name": "PreToolUse", "session_id": "x1", "cwd": str(self.repo),
                            "permission_mode": "default", "tool_name": name, "tool_input": tool_input})
        return out.get("hookSpecificOutput", {}).get("permissionDecision")

    def test_decisions(self):
        self.write("a.py", "x = 1\n")
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\n')
        patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-x = 1\n+x = 2\n*** End Patch"
        cases = {
            ("Bash", "git status"): None,
            ("Bash", "ls"): None,
            ("Bash", "python x.py"): None,
            ("Bash", "rm x.py"): "deny",
            ("apply_patch", patch): None,
            ("apply_patch", "garbage"): "deny",
            ("mcp__x__read", ""): None,
        }
        found = {k: self.pre(k[0], {"command": k[1]}) for k in cases}
        self.assertEqual(found, cases)

    def test_patch_edit_recorded_for_stop(self):
        patch = "*** Begin Patch\n*** Add File: b.py\n+y = 1\n*** End Patch"
        codex.handle({"hook_event_name": "PostToolUse", "session_id": "x1", "cwd": str(self.repo),
                      "tool_name": "apply_patch", "tool_input": {"command": patch}})
        out = codex.handle({"hook_event_name": "Stop", "session_id": "x1", "cwd": str(self.repo), "stop_hook_active": False})
        self.assertEqual(out["decision"], "block")

    def test_allowed_shell_output_is_neutral_and_post_records_writes(self):
        self.write("../.agents/guard.toml", 'allow = ["touch *"]\n')
        payload = {"hook_event_name": "PreToolUse", "session_id": "x1", "cwd": str(self.repo),
                   "tool_name": "Bash", "tool_input": {"command": "touch app.py"}}
        out = subprocess.run([sys.executable, "-I", "-S", str(ENTRY), "codex"], input=json.dumps(payload).encode(),
                             capture_output=True, check=True)
        self.assertEqual(out.stdout, b"")
        codex.handle(payload | {"hook_event_name": "PostToolUse"})
        self.assertEqual(codex.handle(payload | {"hook_event_name": "Stop"})["decision"], "block")

    def test_crash_denies(self):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": 1}}
        out = subprocess.run([sys.executable, "-I", "-S", str(ENTRY), "codex"], input=json.dumps(payload).encode(),
                             capture_output=True, timeout=30)
        self.assertEqual(json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_sample_wiring(self):
        hooks = json.loads(SAMPLE.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(set(hooks), {"PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop"})
        self.assertRegex("Bash", hooks["PostToolUse"][0]["matcher"])
        self.assertTrue(all(h["hooks"][0]["command"].endswith("guard.py codex") for spec in hooks.values() for h in spec))
