import difflib
import os
import re
import subprocess

from . import allow, leak, seed, shell, syntax
from .config import GLOB, PLACEMENT, enabled, for_path, matches, misplaced, repo_root, resolve, sealed_below
from .event import Decision, Event, strongest
from .rules import protected


def read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def normalize(text: str) -> str:
    return re.sub(r"[ \t]+$", "", text.replace("\r\n", "\n"), flags=re.M)


def simulate(event: Event, path: str) -> tuple[str, str]:
    before = read(path)
    if event.content is not None:
        return before, event.content
    before = normalize(before)
    after, spots = before, []
    for edit in event.edits:
        old, new = normalize(edit.get("old", "")), normalize(edit.get("new", ""))
        if not old or old not in (before if event.parallel else after):
            return "", "\n".join(e.get("new", "") for e in event.edits)
        if event.parallel:
            found = [m.start() for m in re.finditer(re.escape(old), before)]
            spots += [(start, start + len(old), new) for start in (found if edit.get("replace_all") else found[:1])]
        else:
            after = after.replace(old, new) if edit.get("replace_all") else after.replace(old, new, 1)
    for start, end, new in sorted(spots, reverse=True):
        after = after[:start] + new + after[end:]
    return before, after


def changed_lines(before: str, after: str) -> set[int]:
    matcher = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False)
    return {j + 1 for tag, _, _, j1, j2 in matcher.get_opcodes() if tag in ("replace", "insert") for j in range(j1, j2)}


def ignored(path: str, root) -> bool:
    try:
        return subprocess.run(["git", "-C", str(root), "check-ignore", "-q", path], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def check_leaks(path: str, after: str, lines: set[int], cfg: dict, event: Event) -> Decision:
    if cfg["root"] is None:
        return Decision()
    added = "\n".join(line for k, line in enumerate(after.splitlines(), 1) if k in lines)
    found = leak.scan(added, leak.patterns(cfg, leak.identity(cfg["root"], event.session_id)))
    if not found or ignored(path, cfg["root"]):
        return Decision()
    return Decision("deny", f"agent-guard: {path} would leak personal or private data: {', '.join(found)}.")


def check_file(event: Event) -> Decision:
    path = resolve(event.path, event.cwd)
    cfg = for_path(path)
    if enabled(cfg, "firewall") and matches(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")
    if event.tool == "read":
        return Decision()
    if enabled(cfg, "protected") and protected(path, cfg):
        return Decision("force_ask", f"agent-guard: {path} is a protected rules file; manual review required.")
    if misplaced(path, cfg):
        return Decision("deny", PLACEMENT.format(path=path))
    checks = [seed.check(path, cfg)] if enabled(cfg, "seed_tests") else []
    if enabled(cfg, "leak"):
        before, after = simulate(event, path)
        checks.append(check_leaks(path, after, changed_lines(before, after), cfg, event))
    return strongest(checks)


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


DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")


def operand_paths(token: str, here: str) -> list[str]:
    token = token.split("=", 1)[1] if token.startswith("-") and "=" in token else token
    if token.startswith("-") or not token:
        return []
    git_object = ":" in token and not DRIVE_PATH.match(token)
    token = token.split(":", 1)[1] if git_object else token
    if glob := GLOB.search(token):
        token = os.path.dirname(token[:glob.start()]) or "."
    root = repo_root(resolve(".", here))
    bases = [here] + ([str(root)] if git_object and root is not None else [])
    return [resolve(token, base) for base in bases]


def sealed_reach(command: str, cwd: str) -> str:
    for words, here in allow.located(command, cwd):
        paths = [p for token in words[1:] for p in operand_paths(token, here)]
        paths.append(resolve(".", here))
        for path in paths:
            for cfg in (for_path(path), for_path(resolve(".", here))):
                if enabled(cfg, "firewall") and (matches(path, cfg["firewall"]) or sealed_below(path, cfg["firewall"])):
                    return path
    return ""


def approve(decision: Decision, event: Event) -> Decision:
    if decision.action == "deny":
        return decision
    cfg = for_path(resolve(".", event.cwd))
    allow_on = enabled(cfg, "allow")
    if decision.action == "allow" and allow_on and allow.approved(event.command, event.session_id, event.cwd):
        return Decision("approve", decision.reason, decision.warnings)
    if enabled(cfg, "syntax"):
        found = syntax.decide(event.command, event.cwd, cfg["syntax"], allow_on, event.session_id) or decision
    else:
        reason = "" if decision.action != "allow" else allow.runner_reason(event.command, event.cwd)
        found = Decision("ask", reason, decision.warnings) if reason else decision
    if found.action == "deny":
        return Decision("deny", found.reason, decision.warnings)
    if decision.action != "allow":
        return decision
    if reason := allow.rule_reason(event.command, event.cwd):
        return Decision("ask", reason, decision.warnings)
    if found.action == "approve" and (path := sealed_reach(event.command, event.cwd)):
        return Decision("ask", f"agent-guard: command reaches firewalled path {path}; confirm before running.", decision.warnings)
    return Decision(found.action, found.reason, decision.warnings)


def check_shell(command: str, cwd: str) -> list[Decision]:
    command = shell.expanded(command)
    found = shell.check(command, cwd)
    for words, here in allow.located(command, cwd):
        found += shell.check(shell.joined(words), here)
    return found


def check_tool(event: Event) -> Decision:
    cfg = for_path(resolve(".", event.cwd))
    if enabled(cfg, "allow_tools") and allow.tool_allowed(event.name, event.cwd):
        return Decision("approve")
    return Decision()


def denied(command: str, cwd: str) -> list[Decision]:
    reason = allow.deny_reason(command, cwd)
    return [Decision("deny", reason)] if reason else []


def screen(event: Event) -> Decision:
    return strongest(check_shell(event.command, event.cwd) + denied(event.command, event.cwd))


def decide(event: Event) -> Decision:
    if event.tool == "bash":
        return approve(screen(event), event)
    if event.tool == "tool":
        return check_tool(event)
    if event.tool == "unparsed":
        return Decision("ask", f"agent-guard: could not parse {event.name or 'tool input'}; confirm before running.")
    if event.tool in ("edit", "write"):
        return check_file(event)
    if event.tool == "read":
        return check_read(event)
    return Decision()
