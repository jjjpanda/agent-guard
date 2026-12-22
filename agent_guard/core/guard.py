import os
import re

from . import allow, db, push, risk, seed, shell, syntax
from .config import enabled, for_path, matches, remembered, resolve, sealed_below, spellings
from .event import Decision, Event, strongest
from .rules import private, protected

MOVES = re.compile(r"\b(?:cd|chdir|sl|set-location|pushd|push-location|popd|pop-location)\b|[()]", re.I)
LEADS = re.compile(r"\s*(?:cd|set-location)\s", re.I)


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
    return strongest(decisions)


def firewall_below(command: str, cwd: str) -> str:
    for words, here in allow.located(command, cwd):
        if allow.names(words[0]) & shell.CHDIR:
            continue
        cwd_cfg = for_path(resolve(".", here))
        for path in (p for token in words[1:] for p in shell.operand_paths(token, here)):
            if any(enabled(cfg, "firewall") and sealed_below(path, cfg["firewall"]) for cfg in (for_path(path), cwd_cfg)):
                return path
    return ""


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
    if reason := allow.rule_reason(shell.without_heredocs(event.command), event.cwd):
        return Decision("ask", reason, decision.warnings)
    if found.action == "allow" and (path := firewall_below(event.command, event.cwd)):
        return Decision("ask", f"agent-guard: {path} contains firewalled path(s); confirm before running.", decision.warnings)
    action = "pass" if found.action == "allow" and shell.wildcard(event.command) else found.action
    if action == "pass" and (reason := risk.check(event, cfg)):
        return Decision("ask", reason, decision.warnings)
    return Decision(action, found.reason, decision.warnings)


def check_shell(command: str, cwd: str) -> list[Decision]:
    bare = shell.without_heredocs(command)
    lasting = bool(LEADS.match(bare)) and len(MOVES.findall(bare)) == 1
    commands = dict.fromkeys((text, base) for text, here in allow.write_commands(bare, cwd)
                             for base in ((here,) if lasting and os.path.isdir(here) else (here, cwd)))
    bases = {base for _, base in commands} if bare != command else ()
    named = (d for base in bases for d in shell.touched(command, base, set(), shell.Configs()))
    return [*(d for text, here in commands for d in shell.check_segment(text, here)), *named]


def denied(command: str, cwd: str) -> list[Decision]:
    reason = allow.deny_reason(shell.without_heredocs(command), cwd)
    return [Decision("deny", reason)] if reason else []


def screen(event: Event) -> Decision:
    with remembered():
        return strongest(check_shell(event.command, event.cwd) + denied(event.command, event.cwd))


def decide(event: Event) -> Decision:
    with db.logged(event), remembered():
        return judge(event)


def judge(event: Event) -> Decision:
    if event.tool == "bash":
        found, rest = push.check(event), permit(screen(event), event)
        return rest if found.action == "pass" else strongest([found, rest])
    if event.tool == "unparsed":
        return Decision("deny", f"agent-guard: could not read this {event.name or 'patch'} call. Name each file on its own line, "
                                "such as `*** Update File: <path>`.", fix=True)
    if event.tool in ("edit", "write"):
        return check_file(event)
    if event.tool == "read":
        return check_read(event)
    return Decision()
