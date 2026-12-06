import json
import sys
from pathlib import Path

from ..core import brevity, guard, loop
from ..core.config import resolve
from ..core.event import Decision, Event
from ..core.rules import MANUAL_ONLY
from ..gate.install import ensure_global

TOOLS = {
    "edit_file": "edit", "replace_file_content": "edit",
    "write_file": "write", "write_to_file": "write",
    "run_command": "bash",
    "read_file": "read", "view_file": "read", "list_dir": "read", "grep_search": "read", "find_by_name": "read",
    "read_url_content": "fetch",
    "notebook_edit": "edit", "edit_notebook": "edit", "read_notebook": "read", "execute_notebook": "read",
}
PATH_KEYS = ("Path", "TargetFile", "AbsolutePath", "DirectoryPath", "SearchPath", "SearchDirectory", "NotebookPath")
STOP_REASONS = ("NO_TOOL_CALL",)
NEUTRAL = {"decision": "ask"}
DECISIONS = {"deny": "deny", "ask": "force_ask", "force_ask": "force_ask", "approve": "allow"}
APPROVED = "agent-guard: allow-listed command."


def edits(data: dict) -> list[dict]:
    if "TargetContent" in data:
        return [{"old": data["TargetContent"], "new": data.get("ReplacementContent", ""), "replace_all": bool(data.get("AllowMultiple"))}]
    items = data["Edits"] if "Edits" in data else [data]
    return [{"old": e.get("Target", ""), "new": e.get("Replacement", ""), "replace_all": True} for e in items]


def content(data: dict, path: str, cwd: str) -> str:
    text = data.get("Content", data.get("CodeContent", ""))
    return guard.read(resolve(path, cwd)) + text if data.get("Append") else text


def last_reply(path: str) -> str:
    try:
        rows = Path(path).read_text(encoding="utf-8").splitlines() if path else []
    except OSError:
        return ""
    for line in reversed(rows):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("source") == "MODEL" and row.get("type") == "PLANNER_RESPONSE":
            content = row.get("content")
            return content if isinstance(content, str) else ""
    return ""


def tool_name(payload: dict) -> str:
    return payload["toolCall"]["name"] if payload.get("hookEventName") in ("PreToolUse", "PostToolUse") else ""


def search_patterns(data: dict) -> list[str]:
    patterns = data.get("Includes") or ([data["Pattern"]] if data.get("Pattern") else [])
    return [p for p in patterns if isinstance(p, str)]


def stop_reply(payload: dict) -> str:
    return last_reply(payload.get("transcriptPath", "")) if payload.get("hookEventName") == "Stop" else ""


def to_event(payload: dict) -> Event | None:
    name = tool_name(payload)
    data = (payload.get("toolCall") or {}).get("args") or {}
    tool = TOOLS.get(name)
    if tool is None and name:
        return None
    cwd = data.get("Cwd") or payload.get("cwd", "")
    path = next((data[k] for k in PATH_KEYS if data.get(k)), "")
    return Event(
        tool=tool or "",
        path=path,
        edits=edits(data) if tool == "edit" else [],
        parallel="TargetContent" not in data,
        content=content(data, path, cwd) if tool == "write" else None,
        command=data.get("CommandLine", ""),
        url=data.get("Url") or "",
        patterns=search_patterns(data),
        cwd=cwd,
        session_id=payload.get("conversationId", ""),
        stop_retry=bool(payload.get("continuationActive")),
        reply=stop_reply(payload),
    )


def pre_output(decision: Decision) -> dict:
    if decision.action == "allow":
        return NEUTRAL
    return {"decision": DECISIONS[decision.action], "reason": decision.reason or APPROVED}


def pre_invocation(payload: dict) -> dict:
    messages = loop.take_warnings(payload.get("conversationId", ""))
    first = payload.get("invocationNum", 0) == 0
    cwd = payload.get("cwd", "")
    texts = [brevity.session_prompt(cwd) if first else "", ensure_global() if first else "", brevity.prompt(cwd)]
    messages += [text for text in texts if text]
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(messages)}}]} if messages else {}


def pre_tool(event: Event | None) -> dict:
    if event is None:
        return NEUTRAL
    decision = guard.decide(event)
    if decision.action == "force_ask" and event.tool in ("edit", "write"):
        decision = Decision("deny", f"{MANUAL_ONLY} {decision.reason}", decision.warnings)
    loop.queue_warnings(event.session_id, decision.warnings)
    return pre_output(decision)


def handle(payload: dict) -> dict:
    event_name = payload["hookEventName"]
    if event_name == "PreInvocation":
        return pre_invocation(payload)
    event = to_event(payload)
    if event_name == "PreToolUse":
        return pre_tool(event)
    if event_name == "PostToolUse":
        if event and not payload.get("error"):
            loop.record_edit(event)
        return {}
    if event_name == "Stop" and payload.get("terminationReason") in STOP_REASONS:
        decision = loop.stop(event)
        return {"decision": "continue", "reason": decision.reason} if decision.action != "allow" else {}
    return {}


def main() -> int:
    payload = None
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        out = handle(payload)
    except Exception as error:
        reason = f"agent-guard: hook failed ({type(error).__name__}: {error}); manual review required."
        fields = payload if isinstance(payload, dict) else {}
        event_name = fields.get("hookEventName")
        if event_name == "Stop":
            out = {} if fields.get("continuationActive") else {"decision": "continue", "reason": reason}
        else:
            out = {} if event_name in ("PostToolUse", "PreInvocation") else pre_output(Decision("ask", reason))
    sys.stdout.write(json.dumps(out))
    return 0
