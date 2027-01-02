import json
import sys
from dataclasses import replace

from ..core import brevity, db, guard, loop, mail, notes, patch
from ..core.event import USER, Decision, Event, explained
from ..gate.install import sync_global
from . import working_directory

TOOLS = {"edit": "edit", "write": "write", "shell": "bash", "bash": "bash", "read": "read", "glob": "read", "grep": "read"}
VERDICT = {"pass": "pass", "allow": "allow", "deny": "deny", "ask": "ask", "force_ask": "force_ask"}
PATTERN_KEY = {"glob": "pattern", "grep": "include"}


def to_event(payload: dict) -> Event:
    name = payload.get("tool") or ""
    data = payload.get("args") or {}
    pattern = data.get(PATTERN_KEY.get(name, ""))
    helper = payload.get("agent_id") or ""
    return Event(
        tool=TOOLS.get(name, "tool" if name else ""),
        name=name,
        path=data.get("filePath") or data.get("path") or "",
        command=data.get("command", ""),
        patterns=[pattern] if isinstance(pattern, str) else [],
        cwd=working_directory(payload.get("cwd", ""), data.get("workdir")),
        session_id=payload.get("session", ""),
        reply=payload.get("reply") or "",
        app="opencode",
        agent_id=helper,
        chat="" if helper else payload.get("session", ""),
        home=payload.get("cwd", ""),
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
    event = to_event(payload)
    db.clear_stopped("opencode", session)
    warnings = [*loop.take_warnings(session), db.freeze_note("opencode", session), *mail.for_caller(event), *notes.context(event)]
    texts = [brevity.session_prompt(cwd), notes.start(cwd, session), sync_global(cwd)] if payload.get("first") else []
    return {"text": "\n".join(t for t in [*warnings, *texts, brevity.prompt(cwd, "opencode")] if t)}


def handle(payload: dict) -> dict:
    kind, event = payload["event"], to_event(payload)
    if kind == "pre":
        decision = guard.decide(*events(payload))
        blocked = payload.get("codemode") and decision.action in ("ask", "force_ask")
        return pre_output(replace(decision, action="deny") if blocked else decision)
    if kind == "context":
        return context(payload)
    if kind == "stop":
        loop.score_reply(event)
    return {}


def failed(payload, error: Exception) -> dict:
    if isinstance(payload, dict) and payload.get("event") == "stop":
        return {}
    return {"decision": "ask", "reason": f"{USER} The hook failed ({type(error).__name__}: {error})."}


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
