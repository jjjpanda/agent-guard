import json
import sys

from ..core import brevity, guard, loop, patch
from ..core.event import Decision, Event, strongest
from ..gate.install import ensure_global

TOOLS = {"edit": "edit", "write": "write", "bash": "bash", "read": "read", "glob": "read", "grep": "read",
         "webfetch": "fetch"}
VERDICT = {"approve": "approve", "deny": "deny", "ask": "ask", "force_ask": "force_ask"}
PATTERN_KEY = {"glob": "pattern", "grep": "include"}


def edits(name: str, data: dict) -> list[dict]:
    if name != "edit":
        return []
    return [{"old": data.get("oldString", ""), "new": data.get("newString", ""), "replace_all": bool(data.get("replaceAll"))}]


def to_event(payload: dict) -> Event:
    name = payload.get("tool") or ""
    data = payload.get("args") or {}
    pattern = data.get(PATTERN_KEY.get(name, ""))
    return Event(
        tool=TOOLS.get(name, "tool" if name else ""),
        name=name,
        path=data.get("filePath") or data.get("path") or "",
        edits=edits(name, data),
        content=data.get("content", "") if name == "write" else None,
        command=data.get("command", ""),
        url=data.get("url") or "",
        patterns=[pattern] if isinstance(pattern, str) else [],
        cwd=data.get("workdir") or payload.get("cwd", ""),
        session_id=payload.get("session", ""),
        stop_retry=bool(payload.get("retry")),
        reply=payload.get("reply") or "",
    )


def events(payload: dict) -> list[Event]:
    event = to_event(payload)
    if event.name != "apply_patch":
        return [event]
    return patch.events((payload.get("args") or {}).get("patchText") or "", event)


def pre_output(decision: Decision) -> dict:
    out = {"decision": VERDICT.get(decision.action, "allow"), "reason": decision.reason}
    return out | {"warnings": decision.warnings} if decision.warnings else out


def context(payload: dict) -> dict:
    cwd = payload.get("cwd", "")
    warnings = loop.take_warnings(payload.get("session", ""))
    texts = [brevity.session_prompt(cwd), ensure_global()] if payload.get("first") else []
    return {"text": "\n".join(t for t in [*warnings, *texts, brevity.prompt(cwd)] if t)}


def handle(payload: dict) -> dict:
    kind, event = payload["event"], to_event(payload)
    if kind == "pre":
        found = [guard.decide(e) for e in events(payload)]
        return pre_output(found[0] if len(found) == 1 else strongest(found))
    if kind == "post":
        for each in events(payload):
            loop.record_edit(each)
        return {}
    if kind == "context":
        return context(payload)
    if kind == "stop":
        decision = loop.stop(event)
        return {"block": True, "reason": decision.reason} if decision.action != "allow" else {}
    return {}


def failed(payload, error: Exception) -> dict:
    reason = f"agent-guard: hook failed ({type(error).__name__}: {error}); manual review required."
    fields = payload if isinstance(payload, dict) else {}
    if fields.get("event") == "stop":
        return {} if fields.get("retry") else {"block": True, "reason": reason}
    return {"decision": "ask", "reason": reason} if fields.get("event") == "pre" else {}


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
