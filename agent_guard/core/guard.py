import difflib
import os
import re
import subprocess

from .. import scanners
from . import allow, complexity, github, leak, ratchet, seed, shell, syntax
from .config import PLACEMENT, enabled, for_path, matches, misplaced, relative, resolve, sealed_below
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


def check_comments(path: str, after: str, lines: set[int]) -> Decision:
    if scanners.scanner(path) is None:
        if scanners.exempt(path) or not lines:
            return Decision()
        label = scanners.kind(path) or os.path.basename(path)
        return Decision(warnings=[f"agent-guard: no comment scanner for {label}, edit not checked"])
    hits = [c for c in scanners.comments(path, after) if lines & set(range(c.start, c.end + 1))]
    if not hits:
        return Decision()
    shown = "; ".join(f"line {c.start}: {c.text.strip().splitlines()[0][:60]}" for c in hits[:5])
    return Decision("deny", f"agent-guard: comments are banned in {path} ({shown}). Remove them; code must be self-explanatory.")


def check_complexity(path: str, before: str, after: str, cfg: dict) -> Decision:
    hits = complexity.worse(path, before, after, cfg)
    if not hits:
        return Decision()
    shown = "; ".join(complexity.describe(s) for s in hits[:5])
    return Decision("deny", f"agent-guard: this edit makes {path} too complex ({shown}). Split the function.")


def check_limits(path: str, before: str, after: str, lines: set[int], cfg: dict) -> Decision:
    if scanners.scanner(path) is None or cfg["root"] is None:
        return Decision()
    rel = relative(path, cfg["root"]) or os.path.basename(path)
    errors = ratchet.ratchet(rel, after, lines) if enabled(cfg, "ratchet") else []
    if enabled(cfg, "length"):
        errors += ratchet.length(rel, after, lines, cfg, len(before.splitlines()))
    if not errors or ignored(path, cfg["root"]):
        return Decision()
    return Decision("deny", f"agent-guard: this edit breaks repo limits ({'; '.join(errors[:5])}).")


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
    before, after = simulate(event, path)
    lines = changed_lines(before, after)
    checks = [seed.check(path, cfg)] if enabled(cfg, "seed_tests") else []
    if enabled(cfg, "comments"):
        checks.append(check_comments(path, after, lines))
    if enabled(cfg, "complexity"):
        checks.append(check_complexity(path, before, after, cfg))
    checks.append(check_limits(path, before, after, lines, cfg))
    if enabled(cfg, "leak"):
        checks.append(check_leaks(path, after, lines, cfg, event))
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


def approve(decision: Decision, event: Event) -> Decision:
    if decision.action == "deny":
        return decision
    cfg = for_path(resolve(".", event.cwd))
    if not enabled(cfg, "allow"):
        reason = "" if decision.action != "allow" else allow.rule_reason(event.command, event.cwd) or allow.runner_reason(event.command, event.cwd)
        return Decision("ask", reason, decision.warnings) if reason else decision
    if decision.action == "allow" and allow.approved(event.command, event.session_id):
        return Decision("approve", decision.reason, decision.warnings)
    found = syntax.decide(event.command, event.cwd, cfg["syntax"]) or decision
    if found.action == "deny":
        return Decision("deny", found.reason, decision.warnings)
    if decision.action != "allow":
        return decision
    if reason := allow.rule_reason(event.command, event.cwd):
        return Decision("ask", reason, decision.warnings)
    return Decision(found.action, found.reason, decision.warnings)


def check_shell(command: str, cwd: str) -> list[Decision]:
    command = shell.expanded(command)
    found = shell.check(command, cwd)
    for words, here in allow.located(command, cwd):
        found += shell.check(shell.joined(words), here)
    return found


def check_tool(event: Event) -> Decision:
    if not enabled(for_path(resolve(".", event.cwd)), "allow_tools"):
        return Decision()
    if allow.tool_allowed(event.name, event.cwd):
        return Decision("approve")
    return Decision("ask", f"agent-guard: {event.name} is not in allow_tools in .agents/guard.toml; confirm before running.")


def denied(command: str, cwd: str) -> list[Decision]:
    reason = allow.deny_reason(command, cwd)
    return [Decision("deny", reason)] if reason else []


def screen(event: Event) -> Decision:
    gh = enabled(for_path(resolve(".", event.cwd)), "gh")
    found = check_shell(event.command, event.cwd) + denied(event.command, event.cwd)
    return strongest(found + (github.check(event.command) if gh else []))


def decide(event: Event) -> Decision:
    gh = event.tool == "fetch" and enabled(for_path(resolve(".", event.cwd)), "gh")
    if event.tool == "bash":
        return approve(screen(event), event)
    if event.tool == "tool":
        return check_tool(event)
    if event.tool == "fetch":
        return github.check_url(event.url) if gh else Decision()
    if event.tool in ("edit", "write"):
        return check_file(event)
    if event.tool == "read":
        return check_read(event)
    return Decision()
