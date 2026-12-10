import difflib
import os
import re
import subprocess

from . import allow, github, leak, seed, shell, syntax
from .config import GLOB, PLACEMENT, enabled, for_path, matches, misplaced, relative, repo_root, resolve, sealed_below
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


SEARCHERS = {"rg", "ag", "ack", "fd", "fdfind", "find"}
PATTERN_FIRST = {"rg", "ag", "ack", "fd", "fdfind", "grep", "egrep", "fgrep"}
PATTERN_FLAGS = re.compile(r"^(?:-[a-zA-Z]*[ef]|--regexp|--file)(?:=|$)")


def recursive(words: list[str]) -> tuple[str, list[str]]:
    found = allow.names(words[0])
    if "git" in found and words[1:2] == ["grep"]:
        return "grep", words[2:]
    name = next((n for n in found if n in SEARCHERS | PATTERN_FIRST), "")
    flagged = any(re.match(r"^-[a-zA-Z]*[rR]", t) or t in ("--recursive", "--dereference-recursive") for t in words[1:])
    return (name, words[1:]) if name in SEARCHERS or (name and flagged) else ("", [])


GREP_VALUES = ("efmABCdD", {"--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context",
                            "--include", "--exclude", "--exclude-dir", "--exclude-from", "--devices", "--directories",
                            "--label", "--binary-files", "--max-depth", "--threads"})
VALUE_FLAGS = {
    "grep": GREP_VALUES, "egrep": GREP_VALUES, "fgrep": GREP_VALUES,
    "rg": ("ABCdefgjmMrtTE", {"--regexp", "--file", "--glob", "--iglob", "--type", "--type-not", "--type-add",
                              "--type-clear", "--max-count", "--max-columns", "--max-depth", "--maxdepth", "--replace",
                              "--threads", "--encoding", "--pre", "--pre-glob", "--sort", "--sortr", "--context-separator",
                              "--field-match-separator", "--field-context-separator", "--path-separator",
                              "--max-filesize", "--dfa-size-limit", "--regex-size-limit", "--ignore-file",
                              "--after-context", "--before-context", "--context", "--colors", "--color", "--engine",
                              "--hostname-bin", "--hyperlink-format"}),
    "ag": ("ABCGgmpW", {"--after", "--before", "--context", "--file-search-regex", "--ignore", "--ignore-dir",
                        "--max-count", "--path-to-ignore", "--depth", "--pager", "--width", "--color-line-number",
                        "--color-match", "--color-path"}),
    "ack": ("ABCm", {"--after-context", "--before-context", "--context", "--max-count", "--type", "--ignore-dir",
                     "--noignore-dir", "--ignore-file", "--output", "--match", "--type-set", "--type-add", "--type-del",
                     "--files-from", "--pager", "--color-filename", "--color-match", "--color-lineno", "--ackrc"}),
    "fd": ("etEdcjSo", {"--extension", "--type", "--exclude", "--max-depth", "--min-depth", "--exact-depth", "--color",
                        "--threads", "--size", "--changed-within", "--changed-before", "--change-newer-than",
                        "--change-older-than", "--newer", "--older", "--owner", "--max-results", "--max-buffer-time",
                        "--path-separator", "--base-directory", "--search-path", "--ignore-file", "--format",
                        "--batch-size", "--and"}),
}
VALUE_FLAGS["fdfind"] = VALUE_FLAGS["fd"]
EXEC_FLAGS = {"-x", "-X", "--exec", "--exec-batch"}


def find_roots(args: list[str]) -> list[str]:
    i = 0
    while i < len(args) and (args[i] in ("-H", "-L", "-P", "-D") or args[i].startswith("-O")):
        i += 2 if args[i] == "-D" else 1
    roots = []
    for t in args[i:]:
        if t.startswith("-") or t in ("(", "!", ","):
            break
        roots.append(t)
    return roots


def operands(name: str, args: list[str]) -> list[str]:
    if name == "find":
        return find_roots(args)
    short, long = VALUE_FLAGS.get(name, ("", set()))
    out, skip = [], False
    for k, t in enumerate(args):
        if skip:
            skip = False
        elif t == "--":
            return out + args[k + 1:]
        elif name in ("fd", "fdfind") and t in EXEC_FLAGS:
            break
        elif t.startswith("--"):
            skip = "=" not in t and t in long
        elif t.startswith("-") and len(t) > 1:
            hit = next((j for j, ch in enumerate(t[1:]) if ch in short), None)
            skip = hit == len(t) - 2
        elif t != "-":
            out.append(t)
    return out


def implicit_here(words: list[str], here: str) -> bool:
    name, args = recursive(words)
    if not name:
        return False
    positional = operands(name, args)
    if name in PATTERN_FIRST and not any(PATTERN_FLAGS.match(t) for t in args):
        positional = positional[1:]
    return not any(os.path.exists(resolve(t, here)) for t in positional)


def sealed_reach(command: str, cwd: str) -> str:
    for words, here in allow.located(command, cwd):
        paths = [p for token in words[1:] for p in operand_paths(token, here)]
        paths += [resolve(".", here)] if words and implicit_here(words, here) else []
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
    gh = enabled(for_path(resolve(".", event.cwd)), "gh")
    found = check_shell(event.command, event.cwd) + denied(event.command, event.cwd)
    return strongest(found + (github.check(event.command) if gh else []))


def decide(event: Event) -> Decision:
    gh = event.tool == "fetch" and enabled(for_path(resolve(".", event.cwd)), "gh")
    if event.tool == "bash":
        return approve(screen(event), event)
    if event.tool == "tool":
        return check_tool(event)
    if event.tool == "unparsed":
        return Decision("ask", f"agent-guard: could not parse {event.name or 'tool input'}; confirm before running.")
    if event.tool == "fetch":
        return github.check_url(event.url) if gh else Decision()
    if event.tool in ("edit", "write"):
        return check_file(event)
    if event.tool == "read":
        return check_read(event)
    return Decision()
