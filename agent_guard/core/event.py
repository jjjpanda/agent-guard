from dataclasses import dataclass, field

RANK = {"pass": 0, "ask": 1, "force_ask": 2, "deny": 3}


@dataclass
class Event:
    tool: str
    name: str = ""
    path: str = ""
    command: str = ""
    patterns: list[str] = field(default_factory=list)
    cwd: str = ""
    session_id: str = ""
    stop_retry: bool = False
    reply: str = ""


@dataclass
class Decision:
    action: str = "pass"
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


def strongest(decisions) -> Decision:
    items = list(decisions)
    best = max(items, key=lambda d: RANK[d.action], default=Decision())
    reasons = [d.reason for d in items if d.action == best.action and d.reason]
    return Decision(best.action, " ".join(dict.fromkeys(reasons)), [w for d in items for w in d.warnings])
