import json
import subprocess
import sys
import unittest
from pathlib import Path

from agent_guard.adapters import antigravity
from agent_guard.core import brevity, loop, prose

from .helpers import RepoCase

ENTRY = Path(__file__).resolve().parents[1] / "guard.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "antigravity.jsonl"
CAPTURED_CWD = "C:\\work\\agytest"
SAMPLE = ENTRY.parent / "hooks.antigravity.sample.json"
NEUTRAL = {"PreToolUse": antigravity.NEUTRAL}


def run_hook(stdin: bytes) -> dict:
    out = subprocess.run([sys.executable, "-I", "-S", str(ENTRY), "antigravity"], input=stdin, capture_output=True, timeout=30)
    return json.loads(out.stdout)


def fixtures(base: str = CAPTURED_CWD) -> list[dict]:
    text = FIXTURES.read_text(encoding="utf-8").replace(json.dumps(CAPTURED_CWD)[1:-1], json.dumps(base)[1:-1])
    return [json.loads(line) for line in text.splitlines()]


class AdapterTest(RepoCase):
    def pre(self, name, args, **extra):
        return {"hookEventName": "PreToolUse", "conversationId": "c1", "cwd": str(self.repo),
                "toolCall": {"id": "t1", "name": name, "args": args}} | extra

    def post(self, name, args, **extra):
        return self.pre(name, args, **extra) | {"hookEventName": "PostToolUse"}

    def stop(self, active=False, reason="NO_TOOL_CALL"):
        return antigravity.handle({"hookEventName": "Stop", "conversationId": "c1", "cwd": str(self.repo),
                                   "continuationActive": active, "terminationReason": reason})

    def test_captured_payloads_map(self):
        events = {}
        for payload in fixtures():
            if payload["hookEventName"] == "PreToolUse":
                events[payload["toolCall"]["name"], payload["stepIdx"]] = antigravity.to_event(payload)
        path = CAPTURED_CWD + "\\a.txt"
        read, single, multi, write, bash = (events[k] for k in sorted(events, key=lambda k: k[1]))
        self.assertEqual((read.tool, read.path), ("read", path))
        self.assertEqual([e.tool for e in (single, multi, write)], ["edit", "edit", "write"])
        self.assertEqual((bash.tool, bash.command, bash.cwd), ("bash", "echo done", CAPTURED_CWD))
        self.assertEqual(single.session_id, "conv-1")

    def test_captured_payloads_stay_neutral(self):
        outside = self.repo.parent / "outside"
        outside.mkdir()
        for payload in fixtures(str(outside)):
            payload = payload | {"conversationId": "c1"}
            expected = NEUTRAL.get(payload["hookEventName"], {})
            self.assertEqual(antigravity.handle(payload), expected, payload["hookEventName"])

    def test_ask_maps_to_force_ask(self):
        self.write("a.py", "x = 1\n")
        out = antigravity.handle(self.pre("run_command", {"CommandLine": "rm a.py"}))
        self.assertEqual(out["decision"], "force_ask")

    def test_risky_commands_force_ask_but_gate_allowed(self):
        gate = loop.verify_command("c1")
        self.assertEqual(antigravity.handle(self.pre("run_command", {"CommandLine": gate}))["decision"], "allow")
        for command in ("git push", "git reset --hard"):
            self.assertEqual(antigravity.handle(self.pre("run_command", {"CommandLine": command}))["decision"], "force_ask", command)

    def test_protected_edit_force_asks(self):
        self.write("AGENTS.md", "rules\n")
        for name, args in (("write_file", {"Path": "AGENTS.md", "Content": "x"}),
                           ("edit_file", {"Path": "AGENTS.md", "Target": "rules", "Replacement": "x"}),
                           ("replace_file_content", {"TargetFile": "AGENTS.md", "TargetContent": "rules", "ReplacementContent": "x"}),
                           ("edit_notebook", {"NotebookPath": "AGENTS.md"})):
            out = antigravity.handle(self.pre(name, args))
            self.assertEqual(out["decision"], "force_ask", name)
            self.assertIn("protected", out["reason"], name)

    def test_allow_emits_nothing(self):
        self.assertEqual(antigravity.handle(self.pre("write_file", {"Path": "a.py", "Content": "x = 1\n"})), antigravity.NEUTRAL)

    def test_command_cwd_wins(self):
        event = antigravity.to_event(self.pre("run_command", {"CommandLine": "ls", "Cwd": "D:\\other"}))
        self.assertEqual(event.cwd, "D:\\other")

    def test_relative_command_cwd_uses_session_directory(self):
        child = self.repo / "child"
        self.git("init", "-q", "child")
        self.write("child/.agents/guard.toml", 'firewall = ["secret"]\n')
        args = {"Cwd": "child", "CommandLine": "cat secret"}
        self.assertEqual(antigravity.handle(self.pre("run_command", args))["decision"], "deny")
        antigravity.handle(self.post("run_command", args | {"CommandLine": "touch a.py"}))
        self.assertEqual(loop.dirty("c1"), [str(child)])

    def test_read_tools(self):
        self.write(".agents/guard.toml", 'firewall = ["secret"]\n')
        for name, args in (("read_file", {"Path": "secret/a"}), ("view_file", {"AbsolutePath": "secret/a"}),
                           ("list_dir", {"DirectoryPath": "secret"}), ("grep_search", {"Query": "x", "SearchPath": "secret"}),
                           ("find_by_name", {"SearchDirectory": ".", "Pattern": "secret/*"}),
                           ("read_notebook", {"NotebookPath": "secret/a.ipynb"}),
                           ("execute_notebook", {"NotebookPath": "secret/a.ipynb"}),
                           ("edit_notebook", {"NotebookPath": "secret/a.ipynb"})):
            self.assertEqual(antigravity.handle(self.pre(name, args))["decision"], "deny", name)

    def test_unknown_tool_defers(self):
        self.assertEqual(antigravity.handle(self.pre("mcp_plug_read", {})), antigravity.NEUTRAL)

    def test_warnings_delivered_once(self):
        loop.queue_warnings("c1", ["warn once"])
        invocation = {"hookEventName": "PreInvocation", "conversationId": "c1", "invocationNum": 1}
        out = antigravity.handle(invocation)
        self.assertEqual(out["injectSteps"][0]["systemMessage"]["systemMessage"], "warn once")
        self.assertEqual(antigravity.handle(invocation), {})

    def test_self_first_then_warnings_only(self):
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        invocation = {"hookEventName": "PreInvocation", "conversationId": "c1", "cwd": str(self.repo)}
        out = antigravity.handle(invocation | {"invocationNum": 0})
        self.assertEqual(out["injectSteps"][0]["systemMessage"]["systemMessage"], f"{brevity.SELF}\n{brevity.PROMPT}")
        loop.queue_warnings("c1", ["w1"])
        out = antigravity.handle(invocation | {"invocationNum": 2})
        self.assertEqual(out["injectSteps"][0]["systemMessage"]["systemMessage"], "w1")
        self.assertEqual(antigravity.handle(invocation | {"invocationNum": 3}), {})
        self.write(".agents/guard.toml", 'disable = ["brevity", "self"]\n')
        self.assertEqual(antigravity.handle(invocation | {"invocationNum": 0}), {})

    def test_limits_from_stop_reach_prompt(self):
        self.write("check.py", "import json\nprint(json.dumps({'passed': True, 'limits': {'line_ideas': 4}}))\n")
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        transcript = self.write("t.jsonl", json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "hi"}) + "\n")
        antigravity.handle({"hookEventName": "Stop", "conversationId": "c1", "cwd": str(self.repo),
                            "transcriptPath": str(transcript), "terminationReason": "NO_TOOL_CALL"})
        first = {"hookEventName": "PreInvocation", "conversationId": "c1", "cwd": str(self.repo), "invocationNum": 0}
        self.assertIn("at most 4 clauses on one line", antigravity.handle(first)["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(antigravity.handle(first | {"invocationNum": 1}), {})

    def test_prose_warns_next_turn_without_double_output(self):
        self.write("check.py", "import json, sys\ntext = sys.stdin.read()\n"
                               "print(json.dumps({'passed': 'good' in text, 'report': 'too dense'}))\n")
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        bad = self.write("bad.jsonl", json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "bad"}) + "\n")
        good = self.write("good.jsonl", json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "good"}) + "\n")

        def stop(path):
            return antigravity.handle({
                "hookEventName": "Stop", "conversationId": "c1", "cwd": str(self.repo),
                "transcriptPath": str(path), "terminationReason": "NO_TOOL_CALL"})

        def pre_msg(num):
            out = antigravity.handle({"hookEventName": "PreInvocation", "conversationId": "c1",
                                      "cwd": str(self.repo), "invocationNum": num})
            return out["injectSteps"][0]["systemMessage"]["systemMessage"] if out else ""

        self.assertEqual(stop(bad), {})
        first = pre_msg(0)
        self.assertIn(prose.NEXT_TURN, first)
        self.assertIn("too dense", first)
        self.assertEqual(stop(bad), {})
        second = pre_msg(1)
        self.assertIn(prose.NEXT_TURN, second)
        self.assertIn("too dense", second)
        self.assertEqual(stop(good), {})
        self.assertEqual(pre_msg(2), "")
        self.assertEqual(stop(good), {})
        self.assertEqual(stop(bad), {})
        self.assertIn(prose.NEXT_TURN, pre_msg(3))

    def test_stop_loop(self):
        self.assertEqual(self.stop(), {})
        self.write("a.py", "x = 1\n")
        antigravity.handle(self.post("write_file", {"Path": "a.py", "Content": "x = 1\n"}))
        out = self.stop()
        self.assertEqual(out["decision"], "continue")
        self.assertIn("gate --dirty \"c1\" --changed --run-tests", out["reason"])
        self.assertEqual(self.stop(active=True)["decision"], "continue")
        self.assertEqual(self.stop(active=True), {})

    def test_stop_ignores_abnormal_end(self):
        antigravity.handle(self.post("write_file", {"Path": "a.py", "Content": "x = 1\n"}))
        for reason in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
            self.assertEqual(self.stop(reason=reason), {}, reason)

    def test_failed_tool_not_recorded(self):
        antigravity.handle(self.post("write_file", {"Path": "a.py", "Content": "x = 1\n"}, error="exit status 1"))
        self.assertEqual(self.stop(), {})


class WiringTest(unittest.TestCase):
    def test_sample_matches_tools(self):
        spec = json.loads(SAMPLE.read_text(encoding="utf-8"))["agent-guard"]

        def matcher(*kinds: str) -> str:
            return "^(" + "|".join(name for name, kind in antigravity.TOOLS.items() if kind in kinds) + ")$"

        self.assertEqual(spec["PreToolUse"][0]["matcher"], matcher("edit", "write", "bash", "read"))
        self.assertEqual(spec["PostToolUse"][0]["matcher"], matcher("edit", "write", "bash"))
        self.assertEqual(set(spec), {"PreToolUse", "PostToolUse", "Stop", "PreInvocation"})


class FailSafeTest(RepoCase):
    def test_malformed_payloads_ask(self):
        for stdin in (b"not json", b"[1]", b'{"hookEventName": "PreToolUse"}', b""):
            self.assertEqual(run_hook(stdin)["decision"], "force_ask", stdin)

    def test_internal_error_asks(self):
        payload = {"hookEventName": "PreToolUse", "cwd": str(self.repo),
                   "toolCall": {"name": "edit_file", "args": {"Path": ["bad"]}}}
        self.assertEqual(run_hook(json.dumps(payload).encode())["decision"], "force_ask")

    def test_stop_error_continues_once(self):
        payload = {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "conversationId": ["bad"]}
        self.assertEqual(run_hook(json.dumps(payload).encode())["decision"], "continue")
        self.assertEqual(run_hook(json.dumps(payload | {"continuationActive": True}).encode()), {})

    def test_end_to_end_deny(self):
        self.write(".agents/guard.toml", 'firewall = ["sealed"]\n')
        payload = {"hookEventName": "PreToolUse", "conversationId": "c1", "cwd": str(self.repo),
                   "toolCall": {"name": "write_file", "args": {"Path": "sealed/a.c", "Content": "x\n"}}}
        self.assertEqual(run_hook(json.dumps(payload).encode())["decision"], "deny")
