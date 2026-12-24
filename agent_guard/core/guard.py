import os
import re
import threading
import time

from . import allow, db, mail, merge, pr, push, repos, risk, shell, syntax
from .config import enabled, for_path, matches, remembered, resolve, sealed_below, spellings, under
from .event import Decision, Event, strongest
from .rules import private, protected

BACK = re.compile(r"\b(?:cd|chdir|sl|set-location)\s+(?:-(?=[\s;|&)]|$)|[\"']?[$`])", re.I)
FIRST_CD = re.compile(r"(?:(?:[^()|]|\|(?!\|))*?(?:;|&&|\n))??\s*(?:cd|set-location)\s", re.I)
BOARD = re.compile(r"(?:localhost|127\.0\.0\.1)\W+(?:port\W+)?47821\b", re.I)
BOARD_ASK = "agent-guard: this command names the user's board, which acts as the user; confirm before running."
TIMEOUT = 10
TIMED_OUT = "I couldn't check this in time. Try it once more. If it happens again, split it up, or write files with the edit tool."


def private_file(event: Event) -> Decision:
    return strongest(private(p, for_path(p)) for p in spellings(event.path, event.cwd))


def check_file(event: Event) -> Decision:
    path = resolve(event.path, event.cwd)
    cfg = for_path(path)
    if enabled(cfg, "firewall") and matches(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")
    if event.tool != "read" and enabled(cfg, "protected") and protected(path, cfg):
        return Decision("force_ask", f"agent-guard: {path} is a protected rules file; manual review required.")
    return private_file(event)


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
        words, here = allow.git_folder(words, here)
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
    found = syntax.decide(event.command, event.cwd, table, allow_on) or decision
    if found.action == "deny":
        return Decision("deny", found.reason, decision.warnings)
    if decision.action != "pass":
        return decision
    if reason := allow.rule_reason(shell.without_heredocs(event.command), event.cwd):
        return Decision("ask", reason, decision.warnings)
    if BOARD.search(shell.without_text(event.command)):
        return Decision("ask", BOARD_ASK, decision.warnings)
    if found.action == "allow" and (path := firewall_below(event.command, event.cwd)):
        return Decision("ask", f"agent-guard: {path} contains firewalled path(s); confirm before running.", decision.warnings)
    action = "pass" if found.action == "allow" and shell.wildcard(event.command) else found.action
    if action == "pass" and (reason := risk.check(event, cfg)):
        return Decision("ask", reason, decision.warnings)
    return Decision(action, found.reason, decision.warnings)


def first_folder(bare: str, placed: list[tuple[str, str]], cwd: str) -> str:
    lead = FIRST_CD.match(bare)
    if not lead or BACK.search(bare, lead.end()):
        return cwd
    first = next((here for _, here in placed if here != cwd), cwd)
    before = (shell.command(text) for text, here in placed if here == cwd)
    made = (resolve(arg, cwd) for name, args in before if name == "mkdir" for arg in shell.operands(args))
    exists = os.path.isdir(first) or ("$" not in first and any(under(folder, first) for folder in made))
    return first if exists and "[" not in first else cwd


def check_shell(command: str, cwd: str) -> list[Decision]:
    bare = shell.without_heredocs(command)
    placed = list(allow.write_commands(bare, cwd))
    start = first_folder(bare, placed, cwd)
    commands = dict.fromkeys((text, base) for text, here in placed for base in (here, start))
    bases = {base for _, base in commands} if bare != command else ()
    named = (d for base in bases for d in shell.touched(command, base, set(), shell.Configs()))
    return [*(d for text, here in commands for d in shell.check_segment(text, here)), *named]


def denied(command: str, cwd: str) -> list[Decision]:
    bare = shell.without_heredocs(command)
    reason = allow.deny_reason(bare, cwd)
    return [Decision("deny", reason)] if reason else repos.check(bare, cwd)


def screen(event: Event) -> Decision:
    with remembered():
        return strongest(check_shell(event.command, event.cwd) + denied(event.command, event.cwd))


def decide(*events: Event) -> Decision:
    end = time.monotonic() + TIMEOUT
    db.seen(events)
    mail.learn(events[0])
    with db.logged(events[0]):
        found = []

        def work():
            try:
                with remembered():
                    found.append((strongest([judge(event) for event in events]), None))
            except BaseException as error:
                found.append((None, error))

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(max(0, end - time.monotonic()))
        if not found:
            return Decision("deny", TIMED_OUT, fix=True)
        decision, error = found[0]
        if error is not None:
            raise error
        if events[0].app != "opencode":
            decision.warnings += mail.for_caller(events[0])
        return decision


def judge(event: Event) -> Decision:
    if event.tool == "bash":
        found = strongest([push.check(event), pr.check(event), merge.check(event)])
        rest = permit(screen(event), event)
        return rest if found.action == "pass" else strongest([found, rest])
    if event.tool == "unparsed":
        return Decision("deny", f"agent-guard: could not read this {event.name or 'patch'} call. Name each file on its own line, "
                                "such as `*** Update File: <path>`.", fix=True)
    if event.tool in ("edit", "write"):
        return check_file(event)
    if event.tool == "read":
        return check_read(event)
    return Decision()
