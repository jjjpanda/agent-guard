from dataclasses import dataclass, field

RANK = {"allow": 0, "ask": 1, "force_ask": 2, "deny": 3}


@dataclass
class Event:
    tool: str
    name: str = ""
    path: str = ""
    edits: list[dict] = field(default_factory=list)
    parallel: bool = False
    content: str | None = None
    command: str = ""
    url: str = ""
    patterns: list[str] = field(default_factory=list)
    cwd: str = ""
    session_id: str = ""
    stop_retry: bool = False
    reply: str = ""


@dataclass
class Decision:
    action: str = "allow"
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


def strongest(decisions) -> Decision:
    items = list(decisions)
    best = max(items, key=lambda d: RANK[d.action], default=Decision())
    reasons = [d.reason for d in items if d.action == best.action and d.reason]
    return Decision(best.action, " ".join(reasons), [w for d in items for w in d.warnings])
