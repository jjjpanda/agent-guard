import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from agent_guard.adapters import opencode
from agent_guard.core import loop, prose
from agent_guard.core.event import FIX, USER, Decision

from .helpers import RepoCase

ENTRY = Path(__file__).resolve().parents[1] / "guard.py"
PLUGIN = ENTRY.parent / "opencode.js"
SETUP = """
const hooks = {}
const hook = (name, fn) => { hooks[name] = fn }
const session = { hook, context: async () => [], synthetic: async ({ text }) => console.log(`blocked ${text}`) }
await plugin.setup({ tool: { hook }, permission: { hook }, session, location: { directory: process.cwd() } })
const before = (event) => hooks["execute.before"]({ id: "1", sessionID: "s1", ...event }).then(() => "passed", (e) => `threw ${e.message}`)
const after = (event) => hooks["execute.after"]({ id: "1", sessionID: "s1", status: "completed", ...event })
const idle = (background = []) => hooks["experimental.idle"]({ sessionID: "s1", background })
const effect = (action) => { const e = { source: { type: "tool", id: "1" }, action, effect: "none" }; hooks.evaluate(e); return e.effect }
"""


class AdapterTest(RepoCase):
    def call(self, event, tool="", args=None, **extra):
        return opencode.handle({"event": event, "tool": tool, "args": args or {}, "session": "o1", "cwd": str(self.repo)}
                               | extra)

    def test_edit_write_args_map_and_boundaries(self):
        self.write("CLAUDE.md", "rules\n")
        self.write(".agents/guard.toml", 'firewall = ["secret/**"]\n')
        for tool, args in (("edit", {"filePath": "a.py", "oldString": "x", "newString": "y"}),
                           ("edit", {"path": "a.py", "oldString": "x", "newString": "y"}),
                           ("write", {"path": "b.py", "content": "x\n"})):
            event = opencode.to_event({"event": "pre", "tool": tool, "cwd": "/w", "args": args})
            self.assertEqual((event.tool, event.path), (tool, args.get("filePath") or args["path"]))
        self.assertEqual(self.call("pre", "edit", {"path": "secret/k.py"})["decision"], "deny")
        self.assertEqual(self.call("pre", "write", {"path": "CLAUDE.md", "content": "x\n"})["decision"], "force_ask")

    def test_patch_checks_each_file(self):
        self.write("a.py", "x = 1\ny = 2\n")
        self.write("CLAUDE.md", "rules\n")
        self.write(".agents/guard.toml", 'firewall = ["secret/**"]\n')
        body = ["*** Update File: a.py", "@@", " x = 1", "-y = 2", "+y = 3", "*** Add File: b.py", "+z = 1"]
        def wrap(lines):
            return "\n".join(["*** Begin Patch", *lines, "*** End Patch"])
        cases = {
            wrap(body): "pass",
            wrap([*body, "*** Delete File: CLAUDE.md"]): "force_ask",
            wrap(["*** Update File: a.py", "*** Move to: c.py"]): "pass",
            wrap(["*** Update File: a.py", "*** Move to: CLAUDE.md"]): "force_ask",
            wrap(["*** Add File: secret/k.py", "+k = 1"]): "deny",
            wrap([*body, " *** Add File: secret/k.py", "+k = 1"]): "deny",
            wrap(["*** Update File: a.py", "  *** Move to: CLAUDE.md"]): "force_ask",
            wrap(["*** Add File: tests/test_a.py", "+def test_x(): pass"]): "force_ask",
            "garbage": "deny",
        }
        for tool in ("patch", "apply_patch"):
            found = {k: self.call("pre", tool, {"patchText": k})["decision"] for k in cases}
            self.assertEqual(found, cases, tool)
        bad = self.call("pre", "patch", {"patchText": "garbage"})
        self.assertIn("*** Update File", bad["reason"])
        self.assertTrue(bad["reason"].startswith(FIX))

    def test_pre_decisions_shell_and_bash_alias(self):
        self.write("CLAUDE.md", "rules\n")
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\ndeny = ["rm -rf *"]\n')
        cases = {
            ("write", json.dumps({"filePath": "CLAUDE.md", "content": "x\n"})): "force_ask",
            ("shell", json.dumps({"command": "git status"})): "allow",
            ("shell", json.dumps({"command": "ls"})): "pass",
            ("shell", json.dumps({"command": "python a.py"})): "pass",
            ("shell", json.dumps({"command": "rm -rf /tmp/x"})): "deny",
            ("bash", json.dumps({"command": "git status"})): "allow",
            ("bash", json.dumps({"command": "git push"})): "ask",
            ("other_write", "{}"): "pass",
        }
        found = {k: self.call("pre", k[0], json.loads(k[1]))["decision"] for k in cases}
        self.assertEqual(found, cases)

    def test_shell_firewall_denies(self):
        self.write(".agents/guard.toml", 'firewall = ["secret/**"]\n')
        self.assertEqual(self.call("pre", "shell", {"command": "cat secret/k.txt"})["decision"], "deny")

    def test_read_glob_grep_and_workdir_map(self):
        self.write(".agents/guard.toml", 'firewall = ["secret/**"]\n')
        self.write("secret/k.txt", "k\n")
        cases = {
            "read": ({"filePath": "a.py"}, "read", [], "a.py"),
            "glob": ({"path": "src", "pattern": "*.py"}, "read", ["*.py"], "src"),
            "grep": ({"path": "src", "include": "*.ts"}, "read", ["*.ts"], "src"),
        }
        for name, (args, tool, patterns, path) in cases.items():
            event = opencode.to_event({"event": "pre", "tool": name, "cwd": "/w", "args": args})
            self.assertEqual((event.tool, event.patterns, event.path), (tool, patterns, path), name)
        self.assertEqual(self.call("pre", "read", {"path": "secret/k.txt"})["decision"], "deny")
        self.assertEqual(self.call("pre", "glob", {"path": ".", "pattern": "*.txt"})["decision"], "ask")
        self.assertEqual(self.call("pre", "grep", {"path": ".", "include": "*.txt"})["decision"], "ask")
        folder = str(self.repo / "sub")
        event = opencode.to_event({"tool": "shell", "cwd": str(self.repo), "args": {"command": "ls", "workdir": folder}})
        self.assertEqual(event.cwd, folder)
        self.assertEqual(self.call("pre", "shell", {"workdir": "secret", "command": "cat k.txt"})["decision"], "deny")
        event = opencode.to_event({"event": "stop", "retry": True, "reply": "done"})
        self.assertEqual((event.stop_retry, event.reply), (True, "done"))

    def test_pre_forwards_warnings(self):
        with mock.patch("agent_guard.core.guard.decide", return_value=Decision("pass", warnings=["w1"])):
            out = self.call("pre", "write", {"filePath": str(self.repo / "a.rb"), "content": "x\n"})
        self.assertEqual(out, {"decision": "pass", "reason": "", "warnings": ["w1"]})

    def test_post_records_edit_and_patch(self):
        self.write(".agents/guard.toml", 'disable = ["prose"]\nstop_retries = 1\n')
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.write("a.py", "x = 1\n")
        self.call("post", "edit", {"path": str(self.repo / "a.py"), "oldString": "x = 1", "newString": "x = 2"})
        self.assertTrue(self.call("stop")["block"])
        self.assertEqual(self.call("stop", retry=True), {})
        self.call("post", "patch", {"patchText": "*** Begin Patch\n*** Add File: b.py\n+y = 1\n*** End Patch"})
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
        self.write("a.py", "x = 1\n")
        self.call("post", "write", {"filePath": "a.py", "content": "x = 1\n"})
        out = self.call("stop")
        self.assertTrue(out["block"])
        self.assertIn('gate --dirty "o1" --changed --run-tests', out["reason"])

    def test_crash_fails_closed(self):
        def run(payload):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            out = subprocess.run([sys.executable, "-I", "-S", str(ENTRY), "opencode"], check=False, input=data,
                                 capture_output=True, timeout=30)
            return json.loads(out.stdout)
        self.assertEqual(run(b"{bad")["decision"], "ask")
        self.assertEqual(opencode.pre_output(Decision("odd", "")).get("decision"), "ask")
        self.assertEqual(run({"event": "pre", "tool": "write", "args": {"filePath": 1}})["decision"], "ask")
        self.assertTrue(run({"event": "stop", "session": ["bad"]})["block"])
        self.assertEqual(run({"event": "stop", "session": ["bad"], "retry": True}), {})

    def test_plugin_v2_wiring(self):
        text = PLUGIN.read_text(encoding="utf-8")
        for needle in ("export const plugin", "guard.py", '"opencode"',
                       'ctx.tool.hook("execute.before"', 'ctx.permission.hook("evaluate"',
                       'ctx.tool.hook("execute.after"', 'ctx.session.hook("context"',
                       'ctx.session.hook("experimental.idle"', "ctx.session.synthetic"):
            self.assertIn(needle, text)

    def _run_plugin_node(self, body: str, **extra: str) -> list[str]:
        source = f"import {{ plugin }} from {json.dumps(PLUGIN.as_uri())}\n" + body
        env = os.environ | {"AGENT_GUARD_PYTHON": sys.executable} | extra
        env.pop("NoDefaultCurrentDirectoryInExePath".upper(), None)
        run = subprocess.run(["node", "--input-type=module"], input=source, env=env,
                             cwd=self.repo, capture_output=True, text=True, check=True)
        return run.stdout.splitlines()

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_scopes_permissions_to_the_evaluated_action(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *"]\n')
        out = self._run_plugin_node("""
const hooks = {}
const hook = (name, fn) => { hooks[name] = fn }
await plugin.setup({ tool: { hook }, permission: { hook }, session: { hook }, location: { directory: process.cwd() } })
await hooks["execute.before"]({ id: "1", tool: "shell", input: { command: "git status" } })
for (const [action, effect] of [["external_directory", "ask"], ["shell", "ask"], ["shell", "deny"]]) {
  const event = { source: { type: "tool", id: "1" }, action, effect }
  hooks.evaluate(event)
  console.log(event.effect)
}
""")
        self.assertEqual(out, ["ask", "allow", "deny"])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_execute_after_error_records_shell_only(self):
        self.write("a.py", "x = 1\n")
        self._run_plugin_node("""
const hooks = {}
const hook = (name, fn) => { hooks[name] = fn }
await plugin.setup({ tool: { hook }, permission: { hook }, session: { hook }, location: { directory: process.cwd() } })
await hooks["execute.after"]({ id: "1", sessionID: "o1", status: "error", tool: "write", input: { filePath: "a.py", content: "x = 2\\n" } })
await hooks["execute.after"]({ id: "2", sessionID: "o1", status: "error", tool: "edit", input: { filePath: "a.py", oldString: "x = 1", newString: "x = 2" } })
await hooks["execute.after"]({ id: "3", sessionID: "o2", status: "error", tool: "shell", input: { command: "echo x > a.py" } })
await hooks["execute.after"]({ id: "4", sessionID: "o3", status: "error", tool: "bash", input: { command: "echo x > a.py" } })
await hooks["execute.after"]({ id: "5", sessionID: "o4", status: "completed", tool: "shell", input: { command: "echo x > a.py" } })
""")
        self.assertEqual(loop.dirty("o1"), [])
        self.assertEqual(len(loop.dirty("o2")), 1)
        self.assertEqual(len(loop.dirty("o3")), 1)
        self.assertEqual(len(loop.dirty("o4")), 1)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_clears_blocked_on_interrupt_and_failure(self):
        self.write("a.py", "x = 1\n")
        self.write("../.agents/guard.toml", "stop_retries = 1\n")
        out = self._run_plugin_node("""
const hooks = {}
const hook = (name, fn) => { hooks[name] = fn }
const events = []
let notify = null
const emit = (ev) => { events.push(ev); if (notify) { const r = notify; notify = null; r() } }
const event = {
  subscribe({ signal }) {
    return {
      [Symbol.asyncIterator]() {
        return {
          async next() {
            while (!events.length) {
              if (signal.aborted) return { done: true }
              await new Promise((resolve) => {
                notify = resolve
                signal.addEventListener("abort", resolve, { once: true })
              })
            }
            return { value: events.shift(), done: false }
          }
        }
      }
    }
  }
}
const session = {
  hook,
  context: async () => [],
  synthetic: async () => { console.log("blocked") },
}
const cleanup = await plugin.setup({
  tool: { hook }, permission: { hook }, session, event, location: { directory: process.cwd() }
})
await hooks["execute.after"]({ id: "1", sessionID: "s1", status: "completed", tool: "shell", input: { command: "echo x > a.py" } })
await hooks["experimental.idle"]({ sessionID: "s1", background: [] })
emit({ type: "session.execution.failed", data: { sessionID: "s1" } })
await new Promise((r) => setTimeout(r, 20))
await hooks["experimental.idle"]({ sessionID: "s1", background: [] })
emit({ type: "session.execution.interrupted", data: { sessionID: "s1" } })
await new Promise((r) => setTimeout(r, 20))
await hooks["experimental.idle"]({ sessionID: "s1", background: [] })
await cleanup()
""")
        self.assertEqual(out, ["blocked", "blocked", "blocked"])

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "needs Windows and node")
    def test_plugin_ignores_python_planted_in_repo(self):
        self.write("../.agents/guard.toml", 'deny = ["rm -rf *"]\n')
        shutil.copy(Path(os.environ["SYSTEMROOT"]) / "System32" / "whoami.exe", self.repo / "python.exe")
        path = os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])
        out = self._run_plugin_node(SETUP + """
console.log(await before({ tool: "shell", input: { command: "rm -rf /tmp/x" } }))
""", AGENT_GUARD_PYTHON="python", PATH=path)
        self.assertTrue(out[0].startswith("threw "), out)
        self.assertNotIn("hook failed", out[0])

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "needs Windows and node")
    def test_plugin_skips_batch_shims(self):
        self.write("../.agents/guard.toml", 'deny = ["rm -rf *"]\n')
        shim = self.write("shim/python.bat", "@echo off\n").parent
        path = os.pathsep.join([str(shim), str(Path(sys.executable).parent), os.environ["PATH"]])
        out = self._run_plugin_node(SETUP + """
console.log(await before({ tool: "shell", input: { command: "rm -rf /tmp/x" } }))
""", AGENT_GUARD_PYTHON="python", PATH=path)
        self.assertTrue(out[0].startswith("threw "), out)
        self.assertNotIn("hook failed", out[0])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_stop_waits_for_subagents_only(self):
        self.write("a.py", "x = 1\n")
        out = self._run_plugin_node(SETUP + """
await after({ tool: "shell", input: { command: "echo x > a.py" } })
await idle([{ kind: "subagent", sessionID: "s1" }])
console.log("waited")
await idle([{ kind: "shell", sessionID: "s1" }])
""")
        self.assertEqual(out[0], "waited")
        self.assertIn("not verified", out[1])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_blocks_once_when_an_edit_is_not_recorded(self):
        out = self._run_plugin_node(SETUP + """
await after({ tool: "write", input: { filePath: 1 } })
await idle()
await after({ tool: "write", input: { filePath: 1 } })
await idle()
console.log("released")
await idle()
""")
        self.assertEqual([line.split()[0] for line in out], ["blocked", "released", "blocked"])
        self.assertIn("may be unrecorded", out[0])
        self.assertIn(sys.executable.replace("\\", "/"), out[0])
        self.assertNotIn("`python -I", out[0])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_unrecorded_prompt_avoids_bare_python(self):
        if os.name == "nt":
            shutil.copy(Path(os.environ["SYSTEMROOT"]) / "System32" / "whoami.exe", self.repo / "python.exe")
            path = os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])
            out = self._run_plugin_node(SETUP + """
await after({ tool: "write", input: { filePath: 1 } })
await idle()
""", AGENT_GUARD_PYTHON="python", PATH=path)
            self.assertIn(sys.executable.replace("\\", "/").lower(), out[0].lower())
            self.assertNotIn("`python -I", out[0])
        unresolved = self._run_plugin_node(SETUP + """
await after({ tool: "write", input: { filePath: 1 } })
await idle()
""", AGENT_GUARD_PYTHON="nonexistent-python-binary-xyz")
        self.assertIn("set AGENT_GUARD_PYTHON", unresolved[0])
        self.assertNotIn("`nonexistent-python-binary-xyz", unresolved[0])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_asks_when_guard_exits_before_reading(self):
        out = self._run_plugin_node(SETUP + """
console.log(await before({ tool: "write", input: { filePath: "a.py", content: "x".repeat(1 << 20) } }), effect("edit"))
""", AGENT_GUARD_PYTHON=shutil.which("node") or "")
        self.assertEqual(out, ["passed ask"])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_code_mode_crash_names_user(self):
        out = self._run_plugin_node(SETUP + """
console.log(await before({ codemode: true, tool: "shell", input: { command: "git status" } }))
""", AGENT_GUARD_PYTHON="nonexistent-python-binary-xyz")
        self.assertTrue(out[0].startswith(f"threw {USER}"), out)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_logs_helper_calls_under_the_main_session(self):
        copy = self.write("fake/opencode.js", PLUGIN.read_text(encoding="utf-8"))
        self.write("fake/guard.py", "import json, sys\nopen('seen.txt', 'a').write(json.load(sys.stdin)['session'])\n"
                                    "print('{\"decision\": \"pass\"}')\n")
        with mock.patch(f"{__name__}.PLUGIN", copy):
            self._run_plugin_node(SETUP.replace("const session = {", """const session = {
  get: async ({ sessionID }) => (sessionID === "s1" ? { parentID: "main" } : {}),""") + """
await before({ tool: "shell", input: { command: "ls" } })
""")
        self.assertEqual((copy.parent / "seen.txt").read_text(), "main")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_lets_a_hung_guard_through(self):
        source = PLUGIN.read_text(encoding="utf-8")
        copy = self.write("fake/opencode.js", source.replace("_MS = 15000", "_MS = 300").replace("_MS = 30000", "_MS = 300"))
        self.write("fake/guard.py", "import time\ntime.sleep(20)\n")
        with mock.patch(f"{__name__}.PLUGIN", copy):
            out = self._run_plugin_node(SETUP + """
console.log(await before({ tool: "shell", input: { command: "rm x" } }), effect("shell"))
await after({ tool: "write", input: { filePath: "a.py" } })
await idle()
console.log("stopped")
""")
        self.assertEqual(out, ["passed none", "stopped"])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plugin_code_mode_throws_on_ask(self):
        self.write("CLAUDE.md", "rules\n")
        out = self._run_plugin_node(SETUP + """
console.log(await before({ codemode: true, tool: "shell", input: { command: "git push" } }))
console.log(await before({ codemode: true, tool: "write", input: { filePath: "CLAUDE.md", content: "x" } }))
console.log(await before({ codemode: true, tool: "shell", input: { command: "ls" } }))
""")
        found = [line.split()[0] for line in out if line.startswith(("threw", "passed"))]
        self.assertEqual(found, ["threw", "threw", "passed"])
        self.assertTrue(out[0].startswith(f"threw {USER}"), out)

    def test_prose_warns_next_turn_without_blocking_stop(self):
        self.write("check.py", "import json, sys\ntext = sys.stdin.read()\n"
                               "print(json.dumps({'passed': 'good' in text, 'report': 'too dense'}))\n")
        self.write("../.agents/guard.toml", 'prose_command = "python check.py"\n')
        self.assertEqual(self.call("stop", reply="bad"), {})
        first = self.call("context")["text"]
        self.assertIn(prose.NEXT_TURN, first)
        self.assertIn("too dense", first)
        self.assertEqual(self.call("stop", reply="bad"), {})
        second = self.call("context")["text"]
        self.assertIn(prose.NEXT_TURN, second)
        self.assertIn("too dense", second)
