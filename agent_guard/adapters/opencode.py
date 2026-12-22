import json
import sys
from dataclasses import replace

from ..core import brevity, db, guard, loop, patch
from ..core.event import Decision, Event, explained, strongest
from ..gate.install import sync_global
from . import working_directory

TOOLS = {"edit": "edit", "write": "write", "shell": "bash", "bash": "bash", "read": "read", "glob": "read", "grep": "read"}
VERDICT = {"pass": "pass", "allow": "allow", "deny": "deny", "ask": "ask", "force_ask": "force_ask"}
PATTERN_KEY = {"glob": "pattern", "grep": "include"}


def to_event(payload: dict) -> Event:
    name = payload.get("tool") or ""
    data = payload.get("args") or {}
    pattern = data.get(PATTERN_KEY.get(name, ""))
    return Event(
        tool=TOOLS.get(name, "tool" if name else ""),
        name=name,
        path=data.get("filePath") or data.get("path") or "",
        command=data.get("command", ""),
        patterns=[pattern] if isinstance(pattern, str) else [],
        cwd=working_directory(payload.get("cwd", ""), data.get("workdir")),
        session_id=payload.get("session", ""),
        stop_retry=bool(payload.get("retry")),
        reply=payload.get("reply") or "",
        app="opencode",
    )


def events(payload: dict) -> list[Event]:
    event = to_event(payload)
    if event.name not in ("patch", "apply_patch"):
        return [event]
    return patch.events((payload.get("args") or {}).get("patchText") or "", event)


def pre_output(decision: Decision) -> dict:
    out = {"decision": VERDICT.get(decision.action, "ask"), "reason": explained(decision)}
    return out | {"warnings": decision.warnings} if decision.warnings else out


def context(payload: dict) -> dict:
    cwd = payload.get("cwd", "")
    session = payload.get("session", "")
    warnings = [*loop.take_warnings(session), db.freeze_note("opencode", session)]
    texts = [brevity.session_prompt(cwd), sync_global(cwd)] if payload.get("first") else []
    return {"text": "\n".join(t for t in [*warnings, *texts, brevity.prompt(cwd)] if t)}


def handle(payload: dict) -> dict:
    kind, event = payload["event"], to_event(payload)
    if kind == "pre":
        found = [guard.decide(e) for e in events(payload)]
        decision = found[0] if len(found) == 1 else strongest(found)
        blocked = payload.get("codemode") and decision.action in ("ask", "force_ask")
        return pre_output(replace(decision, action="deny") if blocked else decision)
    if kind == "post":
        for each in events(payload):
            if each.tool == "bash" or not payload.get("error"):
                loop.record_edit(each)
        return {}
    if kind == "context":
        return context(payload)
    if kind == "stop":
        decision = loop.stop(event)
        return {"block": True, "reason": decision.reason} if decision.action != "pass" else {}
    return {}


def failed(payload, error: Exception) -> dict:
    reason = f"agent-guard: hook failed ({type(error).__name__}: {error}); manual review required."
    fields = payload if isinstance(payload, dict) else {}
    if fields.get("event") == "stop":
        return {} if fields.get("retry") else {"block": True, "reason": reason}
    return {"decision": "ask", "reason": reason}


def main() -> int:
    payload = None
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        out = handle(payload)
    except Exception as error:
        out = failed(payload, error)
    sys.stdout.write(json.dumps(out))
    return 0
