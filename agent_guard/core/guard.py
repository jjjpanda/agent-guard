import os
import re

from . import allow, seed, shell, syntax
from .config import GLOB, enabled, for_path, matches, remembered, repo_root, resolve, sealed_below, sealed_under, under
from .event import Decision, Event, strongest
from .rules import protected


def check_file(event: Event) -> Decision:
    path = resolve(event.path, event.cwd)
    cfg = for_path(path)
    if enabled(cfg, "firewall") and matches(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")
    if event.tool == "read":
        return Decision()
    if enabled(cfg, "protected") and protected(path, cfg):
        return Decision("force_ask", f"agent-guard: {path} is a protected rules file; manual review required.")
    return seed.check(path, cfg) if enabled(cfg, "seed_tests") else Decision()


def check_read(event: Event) -> Decision:
    base = event.path or event.cwd
    paths = [base] + [os.path.join(base, p) for p in event.patterns]
    decisions = [check_file(Event("read", path=p, cwd=event.cwd)) for p in paths]
    root = resolve(base, event.cwd)
    roots = [root] + [r for p in paths[1:] if not under(r := resolve(shell.fixed_part(p), event.cwd), root)]
    if sealed := [entry for r in dict.fromkeys(roots) for entry in sealed_under(r)]:
        decisions.append(Decision("ask", f"agent-guard: search of {root} reaches firewalled path(s) {', '.join(sealed)}; "
                                         "confirm it skips them."))
    return strongest(decisions)


DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
REMOTE = re.compile(r"^(?!file:)[a-z][a-z0-9+.-]+://", re.I)
QUOTED_GLOB = re.compile(r"""(['"])([^'"\n]*[*?\[][^'"\n]*)\1""")


def operand_paths(token: str, here: str) -> list[str]:
    token = token.split("=", 1)[1] if token.startswith("-") and "=" in token else token
    if token.startswith("-") or not token or REMOTE.match(token):
        return []
    git_object = ":" in token and not DRIVE_PATH.match(token)
    token = token.split(":", 1)[1] if git_object else token
    if glob := GLOB.search(token):
        token = os.path.dirname(token[:glob.start()]) or "."
    root = repo_root(resolve(".", here))
    bases = [here] + ([str(root)] if git_object and root is not None else [])
    return [resolve(token, base) for base in bases]


def sealed_reach(command: str, cwd: str) -> str:
    deep = {}
    for words, here in allow.located(command, cwd):
        folder = resolve(".", here)
        paths = [p for token in words[1:] for p in operand_paths(token, here)] + [folder]
        for path in paths:
            for cfg in (for_path(path), for_path(folder)):
                if enabled(cfg, "firewall") and (matches(path, cfg["firewall"]) or sealed_below(path, cfg["firewall"])):
                    return f"command reaches firewalled path {path}"
        if allow.searches(words):
            deep |= dict.fromkeys(paths[allow.leading_pattern(words):])
    return next((f"search of {path} reaches {', '.join(sealed)}" for path in deep if (sealed := sealed_under(path))), "")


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
    if found.action == "allow" and (reach := sealed_reach(event.command, event.cwd)):
        return Decision("ask", f"agent-guard: {reach}; confirm before running.", decision.warnings)
    return Decision(found.action, found.reason, decision.warnings)


def check_shell(command: str, cwd: str) -> list[Decision]:
    commands = dict.fromkeys((text, base) for text, here in allow.write_commands(command, cwd) for base in (here, cwd))
    return [d for text, here in commands for d in shell.check_segment(text, here)]


def denied(command: str, cwd: str) -> list[Decision]:
    reason = allow.deny_reason(command, cwd)
    return [Decision("deny", reason)] if reason else []


def screen(event: Event) -> Decision:
    commands = [event.command]
    if event.name.lower() == "powershell":
        commands.append(QUOTED_GLOB.sub(lambda m: m[2].replace(" ", "?"), event.command))
    with remembered():
        return strongest([d for c in dict.fromkeys(commands) for d in check_shell(c, event.cwd)] + denied(event.command, event.cwd))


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
