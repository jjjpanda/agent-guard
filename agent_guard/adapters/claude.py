import json
import sys

from ..core import brevity, db, guard, loop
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
    name = payload["tool_name"] if payload.get("hook_event_name") in ("PreToolUse", "PostToolUse") else ""
    data = payload.get("tool_input") or {}
    tool = TOOLS.get(name, "tool" if name else "")
    pattern = data.get(PATTERN_KEY.get(name, ""))
    command = data.get("command", "")
    return Event(
        tool=tool,
        name=name,
        path=next((data[k] for k in PATH_KEYS if data.get(k)), ""),
        command=without_arrows(command) if name == "PowerShell" else command,
        patterns=[pattern] if isinstance(pattern, str) else [],
        cwd=payload.get("cwd", ""),
        session_id=payload.get("session_id", ""),
        stop_retry=bool(payload.get("stop_hook_active")),
        reply=payload.get("last_assistant_message") or "",
        app=app,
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


def context(event_name: str, cwd: str, session_id: str, app: str) -> dict:
    if event_name == "SessionStart":
        texts = [brevity.session_prompt(cwd), sync_global(cwd)]
    else:
        texts = [*loop.take_warnings(session_id), db.freeze_note(app, session_id), brevity.prompt(cwd)]
    text = "\n".join(t for t in texts if t)
    return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}} if text else {}


def succeeded(payload: dict) -> bool:
    result = payload.get("tool_response")
    if not isinstance(result, dict):
        return not payload.get("error")
    return not (payload.get("error") or result.get("is_error") or result.get("interrupted")
                or result.get("exit_code") or result.get("exitCode"))


def handle(payload: dict, app: str = "claude") -> dict:
    event_name = payload["hook_event_name"]
    event = to_event(payload, app)
    if event_name == "PreToolUse":
        decision = guard.decide(event)
        if decision.action == "force_ask" and payload.get("permission_mode", "default") != "default":
            decision = Decision("deny", f"{MANUAL_ONLY} {decision.reason}", decision.warnings)
        return pre_output(decision)
    if event_name == "PostToolUse" and (event.tool == "bash" or succeeded(payload)):
        loop.record_edit(event)
        return {}
    if event_name in ("UserPromptSubmit", "SessionStart"):
        return context(event_name, payload.get("cwd", ""), payload.get("session_id", ""), app)
    if event_name == "Stop":
        decision = loop.stop(event)
        return {"decision": "block", "reason": decision.reason} if decision.action != "pass" else {}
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
        if event_name == "Stop":
            out = {} if fields.get("stop_hook_active") else {"decision": "block", "reason": reason}
        else:
            out = {} if event_name in ("PostToolUse", "UserPromptSubmit", "SessionStart") else pre_output(Decision(crash, reason))
    sys.stdout.write(json.dumps(out) if out else "")
    return 0
