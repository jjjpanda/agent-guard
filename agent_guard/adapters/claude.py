import json
import os
import sys

from ..core import brevity, db, guard, loop, notes
from ..core.event import Decision, Event, explained
from ..core.rules import MANUAL_ONLY
from ..core.shell import without_arrows
from ..gate.install import sync_global

TOOLS = {"Write": "write", "Edit": "edit", "MultiEdit": "edit", "Bash": "bash", "PowerShell": "bash", "Read": "read", "Glob": "read", "Grep": "read",
         "NotebookEdit": "edit"}
VERDICT = {"deny": "deny", "allow": "allow"}
PATTERN_KEY = {"Glob": "pattern", "Grep": "glob"}
PATH_KEYS = ("file_path", "notebook_path", "path")


def to_event(payload: dict, app: str = "claude") -> Event:
    name = payload["tool_name"] if payload.get("hook_event_name") == "PreToolUse" else ""
    data = payload.get("tool_input") or {}
    tool = TOOLS.get(name, "tool" if name else "")
    pattern = data.get(PATTERN_KEY.get(name, ""))
    command = data.get("command", "")
    helper = payload.get("agent_id") or ""
    started = os.environ.get("CLAUDE_PROJECT_DIR") if app == "claude" else ""
    return Event(
        tool=tool,
        name=name,
        path=next((data[k] for k in PATH_KEYS if data.get(k)), ""),
        command=without_arrows(command) if name == "PowerShell" else command,
        patterns=[pattern] if isinstance(pattern, str) else [],
        cwd=payload.get("cwd", ""),
        session_id=payload.get("session_id", ""),
        reply=payload.get("last_assistant_message") or "",
        app=app,
        agent_id=helper,
        chat="" if helper else payload.get("session_id", ""),
        home=started or payload.get("cwd", ""),
    )


def pre_output(decision: Decision) -> dict:
    specific = {"hookEventName": "PreToolUse"}
    if decision.action != "pass":
        specific["permissionDecision"] = VERDICT.get(decision.action, "ask")
        specific["permissionDecisionReason"] = explained(decision)
    out = {}
    if decision.warnings:
        specific["additionalContext"] = "\n".join(decision.warnings)
        out["systemMessage"] = "\n".join(decision.warnings)
    if len(specific) > 1:
        out["hookSpecificOutput"] = specific
    return out


def agent_title(payload: dict) -> str:
    if payload.get("session_title") or not payload.get("session_id"):
        return ""
    found = db.run("SELECT name FROM agents WHERE app = 'claude' AND caller = ? ORDER BY last_seen DESC, rowid DESC LIMIT 1",
                   payload["session_id"])
    return found[0][0] if found else ""


def context(event_name: str, cwd: str, session_id: str, app: str, title: str = "") -> dict:
    if event_name == "SessionStart":
        texts = [brevity.session_prompt(cwd), notes.start(cwd, session_id), sync_global(cwd)]
    else:
        db.clear_stopped(app, session_id)
        texts = [*loop.take_warnings(session_id), db.freeze_note(app, session_id), brevity.prompt(cwd, app)]
    text = "\n".join(t for t in texts if t)
    specific = {key: value for key, value in (("additionalContext", text), ("sessionTitle", title)) if value}
    return {"hookSpecificOutput": {"hookEventName": event_name, **specific}} if specific else {}


def handle(payload: dict, app: str = "claude") -> dict:
    event_name = payload["hook_event_name"]
    event = to_event(payload, app)
    if event_name == "PreToolUse":
        decision = guard.decide(event)
        if decision.action == "force_ask" and payload.get("permission_mode", "default") != "default":
            decision = Decision("deny", f"{MANUAL_ONLY} {decision.reason}", decision.warnings)
        return pre_output(decision)
    if event_name in ("UserPromptSubmit", "SessionStart"):
        title = agent_title(payload) if app == "claude" else ""
        return context(event_name, payload.get("cwd", ""), payload.get("session_id", ""), app, title)
    if event_name == "Stop":
        loop.score_reply(event)
    return {}


def main() -> int:
    return run(handle)


def run(handler, crash: str = "ask") -> int:
    payload = None
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        if not isinstance(payload, dict):
            raise TypeError("payload is not an object")
        out = handler(payload)
    except Exception as error:
        reason = f"agent-guard: hook failed ({type(error).__name__}: {error}); manual review required."
        fields = payload if isinstance(payload, dict) else {}
        event_name = fields.get("hook_event_name")
        silent = ("Stop", "PostToolUse", "UserPromptSubmit", "SessionStart")
        out = {} if event_name in silent else pre_output(Decision(crash, reason))
    sys.stdout.write(json.dumps(out) if out else "")
    return 0
