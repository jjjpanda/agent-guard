import os

from . import allow, seed, shell, syntax
from .config import enabled, for_path, matches, private_below, remembered, resolve, sealed_below, spellings
from .event import Decision, Event, strongest
from .rules import private, protected


def private_file(event: Event) -> Decision:
    return strongest(private(p, for_path(p)) for p in spellings(event.path, event.cwd))


def check_file(event: Event) -> Decision:
    path = resolve(event.path, event.cwd)
    cfg = for_path(path)
    if enabled(cfg, "firewall") and matches(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")
    if event.tool == "read":
        return private_file(event)
    if enabled(cfg, "protected") and protected(path, cfg):
        return Decision("force_ask", f"agent-guard: {path} is a protected rules file; manual review required.")
    return strongest([private_file(event), seed.check(path, cfg) if enabled(cfg, "seed_tests") else Decision()])


def check_read(event: Event) -> Decision:
    base = event.path or event.cwd
    paths = [base] + [os.path.join(base, p) for p in event.patterns]
    decisions = [check_file(Event("read", path=p, cwd=event.cwd)) for p in paths]
    root = resolve(base, event.cwd)
    cfg = for_path(root)
    sealed = sealed_below(root, cfg["firewall"]) if enabled(cfg, "firewall") else []
    if sealed:
        decisions.append(Decision("ask", f"agent-guard: search of {root} reaches firewalled path(s) {', '.join(sealed)}; "
                                         "confirm it skips them."))
    hidden = private_below(root, cfg["private"]) if enabled(cfg, "private") else []
    if hidden:
        decisions.append(Decision("ask", f"agent-guard: search of {root} reaches private path(s) {', '.join(hidden)}; "
                                         "confirm it skips them."))
    return strongest(decisions)


def hits_firewall(path: str, cwd_cfg: dict) -> bool:
    return any(enabled(cfg, "firewall") and (matches(path, cfg["firewall"]) or sealed_below(path, cfg["firewall"]))
               for cfg in (for_path(path), cwd_cfg))


def hits_private(path: str, cwd_cfg: dict) -> bool:
    return any(enabled(cfg, "private") and (matches(path, cfg["private"]) or private_below(path, cfg["private"]))
               for cfg in (for_path(path), cwd_cfg))


def reach(command: str, cwd: str) -> tuple[str, str]:
    for words, here in allow.located(command, cwd):
        cwd_path = resolve(".", here)
        cwd_cfg = for_path(cwd_path)
        explicit = [p for token in words[1:] for p in shell.operand_paths(token, here, collapse_glob=True)]
        if hit := next((p for p in (*explicit, cwd_path) if hits_firewall(p, cwd_cfg)), ""):
            return "firewalled", hit
        if allow.names(words[0]) & shell.CHDIR:
            continue
        if hit := next((p for p in explicit if hits_private(p, cwd_cfg)), ""):
            return "private", hit
    return "", ""


def all_listed(command: str, cwd: str) -> bool:
    hits = allow.rule_hits(command, cwd, "allow")
    return bool(hits) and all(hits)


def needs_reach(found: Decision, command: str, cwd: str, allow_on: bool) -> bool:
    if found.action == "allow":
        return True
    if found.action != "pass":
        return False
    return "chain" in syntax.kinds(command) or (allow_on and all_listed(command, cwd))


def permit(decision: Decision, event: Event) -> Decision:
    if decision.action == "deny":
        return decision
    cfg = for_path(resolve(".", event.cwd))
    allow_on = enabled(cfg, "allow")
    table = cfg["syntax"] if enabled(cfg, "syntax") else None
    found = syntax.decide(event.command, event.cwd, table, allow_on, event.session_id) or decision
    if found.action == "deny":
        return Decision("deny", found.reason, decision.warnings)
    if decision.action != "pass":
        return decision
    if reason := allow.rule_reason(event.command, event.cwd):
        return Decision("ask", reason, decision.warnings)
    if needs_reach(found, event.command, event.cwd, allow_on):
        kind, path = reach(event.command, event.cwd)
        if path:
            return Decision("ask", f"agent-guard: command reaches {kind} path {path}; confirm before running.", decision.warnings)
    return Decision(found.action, found.reason, decision.warnings)


def check_shell(command: str, cwd: str) -> list[Decision]:
    commands = dict.fromkeys((text, base) for text, here in allow.write_commands(command, cwd) for base in (here, cwd))
    return [d for text, here in commands for d in shell.check_segment(text, here)]


def denied(command: str, cwd: str) -> list[Decision]:
    reason = allow.deny_reason(command, cwd)
    return [Decision("deny", reason)] if reason else []


def screen(event: Event) -> Decision:
    with remembered():
        return strongest(check_shell(event.command, event.cwd) + denied(event.command, event.cwd))


def decide(event: Event) -> Decision:
    with remembered():
        return judge(event)


def judge(event: Event) -> Decision:
    if event.tool == "bash":
        return permit(screen(event), event)
    if event.tool == "unparsed":
        return Decision("ask", f"agent-guard: could not parse {event.name or 'tool input'}; confirm before running.")
    if event.tool in ("edit", "write"):
        return check_file(event)
    if event.tool == "read":
        return check_read(event)
    return Decision()
