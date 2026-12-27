from dataclasses import dataclass, field

RANK = {"pass": 0, "allow": 0, "ask": 1, "force_ask": 2, "deny": 3}
FIX = "agent-guard: fix this yourself, don't ask the user."
USER = "agent-guard: this needs the user. Don't work around it. Ask, and go on with other work."


@dataclass
class Event:
    tool: str
    name: str = ""
    path: str = ""
    command: str = ""
    patterns: list[str] = field(default_factory=list)
    cwd: str = ""
    session_id: str = ""
    reply: str = ""
    app: str = ""
    agent_id: str = ""
    chat: str = ""
    home: str = ""

    @property
    def caller(self) -> str:
        return self.agent_id or self.session_id


@dataclass
class Decision:
    action: str = "pass"
    reason: str = ""
    warnings: list[str] = field(default_factory=list)
    fix: bool = False


def strongest(decisions) -> Decision:
    items = list(decisions)
    best = max(items, key=lambda d: RANK[d.action], default=Decision())
    top = [d for d in items if d.action == best.action]
    reasons = [d.reason for d in top if d.reason]
    return Decision(best.action, " ".join(dict.fromkeys(reasons)), [w for d in items for w in d.warnings],
                    bool(top) and all(d.fix for d in top))


def explained(decision: Decision) -> str:
    if decision.action != "deny":
        return decision.reason
    return f"{FIX if decision.fix else USER}\n{decision.reason}"
