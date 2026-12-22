from ..core import guard, loop, patch
from ..core.event import Decision, Event, strongest
from . import claude

CANNOT_ASK = "agent-guard: Codex cannot ask, so this is denied; ask the user to run it, or to change the rule in ~/.agents/guard.toml."


def events(payload: dict) -> list[Event]:
    event = claude.to_event(payload, "codex")
    if event.name != "apply_patch":
        return [event]
    return patch.events((payload.get("tool_input") or {}).get("command") or "", event)


def pre(payload: dict) -> dict:
    found = [guard.decide(e) for e in events(payload)]
    decision = found[0] if len(found) == 1 else strongest(found)
    if decision.action == "allow":
        return claude.pre_output(Decision(warnings=decision.warnings))
    if decision.action in ("ask", "force_ask"):
        decision = Decision("deny", f"{CANNOT_ASK} {decision.reason}", decision.warnings)
    return claude.pre_output(decision)


def handle(payload: dict) -> dict:
    event_name = payload["hook_event_name"]
    if event_name == "PreToolUse":
        return pre(payload)
    if event_name == "PostToolUse":
        ok = claude.succeeded(payload)
        for event in events(payload):
            if ok or event.tool == "bash":
                loop.record_edit(event)
        return {}
    if event_name == "Stop":
        decision = loop.stop(claude.to_event(payload, "codex"))
        return {"decision": "block", "reason": decision.reason} if decision.action != "pass" else {}
    return claude.handle(payload, "codex")


def main() -> int:
    return claude.run(handle, "deny")
