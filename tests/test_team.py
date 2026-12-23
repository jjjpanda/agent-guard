from agent_guard.adapters import antigravity, claude, codex, opencode

from .helpers import RepoCase


class TeamCase(RepoCase):
    def verdicts(self, command, cwd=""):
        cwd = str(cwd or self.repo)
        shell = {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}}
        found = {app.__name__.rsplit(".", 1)[1]: app.handle(shell).get("hookSpecificOutput", {}).get("permissionDecision", "pass")
                 for app in (claude, codex)}
        out = antigravity.handle({"hookEventName": "PreToolUse", "conversationId": "s1", "cwd": cwd,
                                  "toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
        found["antigravity"] = "pass" if out == antigravity.NEUTRAL else out["decision"].removeprefix("force_")
        out = opencode.handle({"event": "pre", "session": "s1", "cwd": cwd, "tool": "shell", "args": {"command": command}})
        return found | {"opencode": out["decision"]}

    def every(self, action):
        return dict.fromkeys(("claude", "antigravity", "opencode"), action) | {"codex": {"ask": "deny", "allow": "pass"}.get(action, action)}


class FullPathTest(TeamCase):
    def test_allow_rules_see_past_a_named_folder(self):
        self.write("../.agents/guard.toml", 'allow = ["git status *", "git add *"]\ndeny = ["git -C * fetch"]\n')
        folder = self.repo.as_posix()
        cases = {f"git -C {folder} status": "allow", f'git -C "{folder}" status -s && git -C sub add a.py': "allow",
                 "git -C a -C b status": "allow", f"git -C {folder} -c core.fsmonitor=x status": "pass",
                 f"git -C {folder} log": "pass", f"git -C {folder} push": "ask", f"git -C {folder} clean -fd": "ask",
                 "git -C a fetch": "deny", "git -C": "pass", "git -C a": "pass"}
        self.assertEqual({c: self.verdicts(c) for c in cases}, {c: self.every(action) for c, action in cases.items()})

    def test_a_trusted_repo_can_allow_it_too(self):
        self.write(".agents/guard.toml", 'allow = ["git status *"]\n')
        self.assertEqual(self.verdicts("git -C sub status"), self.every("pass"))
        self.write("../.agents/guard.toml", 'trusted_repos = ["~/repo"]\n')
        self.assertEqual(self.verdicts("git -C sub status"), self.every("allow"))
