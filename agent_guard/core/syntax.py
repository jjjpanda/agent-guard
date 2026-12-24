import os
import re
import sys

from ..gate.files import toplevel
from ..gate.install import installed
from . import allow, verification
from .config import ENTRY, STRATA, load, resolve, same
from .event import Decision
from .shell import HEREDOC, masked, without_text

NULL_OUT = re.compile(r"\d?>>?\s*(?:/dev/null|nul|\$null)\b|\d?>&\d|&>\s*/dev/null", re.I)
PATTERNS = {
    "heredoc": (False, re.compile(r"<<-?\s*[\\'\"]?[A-Za-z_]|@['\"]\s*$", re.M)),
    "comment": (False, re.compile(r"(?:^|[\s;&|(])#|<#")),
    "subst": (False, re.compile(r"\$\(|`|[<>]\(")),
    "argvar": (False, re.compile(r"\$[\w{@*#?!-]|%\w+%")),
    "quote": (False, re.compile(r"['\"]")),
    "chain": (True, re.compile(r"&&|\|\||;|\n|\r")),
    "pipe": (True, re.compile(r"(?<!\|)\|(?!\|)")),
    "bg": (True, re.compile(r"(?<![&>])&(?![&>])")),
    "group": (True, re.compile(r"[(){}]")),
    "func": (True, re.compile(r"\w\s*\(\s*\)|\bfunction\s")),
    "cmdvar": (True, re.compile(r"(?:^|[;&|(\n])\s*[$%]")),
    "fileout": (True, re.compile(r"<>")),
}
SUDO = {"sudo", "doas", "su", "runuser", "pkexec", "gsudo"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "for", "case", "esac", "!", "{", "}"}
GATE_FLAGS = {"--changed", "--staged", "--run-tests", "--check-hooks"}
GATE_VALUES = {"--repo", "--push"}
ALWAYS_ASK = {"gate_exec", "user_only"}
USER_TEAM = {"start", "head"}
PYTHON_FLAGS = {"-I", "-S", "-B", "-E", "-s"}
REASONS = {
    "plain": "This command is allow-listed",
    "unlisted": "This command is missing from the allow list",
    "gate": "This is one of the guard's own commands",
    "install": "This command installs Git hooks",
    "strata": "This command runs Strata",
    "fileout": "This command redirects output to a file",
    "argvar": "An argument uses a variable",
    "cmdvar": "A variable supplies the command name",
    "envpre": "This command sets environment variables",
    "subst": "This command uses shell substitution",
    "chain": "This command chains multiple commands",
    "wrap": "This command uses a shell or wrapper",
    "malformed": "The shell input could not be parsed reliably",
}
UNTRUSTED = ("Verification can run code from an untrusted repository. Review it before approving this run "
             "or adding the exact repository root to trusted_repos in ~/.agents/guard.toml.")
USER_ONLY = "Only the user restarts a goal, gives it a new head, or runs a command as the user."


def word_kinds(command: str) -> set[str]:
    found = set()
    if allow.assigns(command):
        found.add("envpre")
    if allow.redirects(command):
        found.add("fileout")
    for words in allow.heads(command):
        name = allow.names(words[0])
        found |= {"sudo"} if name & SUDO else {"wrap"} if name & (allow.SHELLS | allow.WRAPPERS) - KEYWORDS else set()
        found |= {"group"} if name & KEYWORDS else set()
    return found


def kinds(command: str) -> list[str]:
    stripped = NULL_OUT.sub(" ", command)
    mask = masked(stripped)
    found = word_kinds(command)
    if mask is None:
        found.add("heredoc" if HEREDOC.search(command) else "malformed")
        mask = stripped
    found |= {k for k, (on_mask, rx) in PATTERNS.items() if rx.search(mask if on_mask else stripped)}
    if NULL_OUT.search(command):
        found.add("nullout")
    return sorted(found)


def guard_args(args: list[str], cwd: str) -> list[str] | None:
    i = 0
    while i < len(args) and args[i] in PYTHON_FLAGS:
        i += 1
    if i + 1 >= len(args) or not same(resolve(args[i], cwd), ENTRY):
        return None
    return args[i + 1:]


def gate_kind(rest: list[str]) -> str:
    i, kind = 0, "gate"
    while i < len(rest):
        if rest[i] == "--install-hooks":
            kind = "install"
        elif rest[i] in GATE_VALUES and i + 1 < len(rest):
            if rest.count(rest[i]) > 1 or not rest[i + 1]:
                return ""
            i += 1
        elif rest[i] not in GATE_FLAGS:
            return ""
        i += 1
    return "" if kind == "install" and GATE_VALUES & set(rest) else kind


def gate_repo_exec(rest: list[str], cwd: str) -> bool:
    if "--check-hooks" in rest or "--install-hooks" in rest:
        return False
    named = rest[rest.index("--repo") + 1] if "--repo" in rest[:-1] else "."
    root = toplevel(resolve(named, cwd))
    return root is None or verification.plan(load(root), bool({"--run-tests", "--push"} & set(rest))) is None


def interpreter(token: str, cwd: str) -> bool:
    folder, name = os.path.split(token)
    named = bool(allow.PYTHON_NAME.fullmatch(allow.strip_exe(name).lower()))
    if "/" not in token.replace("\\", "/"):
        return named
    return same(allow.program(token, cwd), allow.strip_exe(sys.executable)) or (named and same(resolve(folder, cwd), STRATA.parent))


def guard_kind(rest: list[str], cwd: str) -> str:
    if rest[0] == "team" and rest[1:]:
        as_user = "--as=user" in rest or ("--as", "user") in zip(rest, rest[1:])
        return "user_only" if as_user or rest[1] in USER_TEAM else "gate"
    if rest[0] != "gate":
        return "gate" if rest == ["freezes"] or rest[0] in ("review", "feedback", "message") or (rest[0] == "report" and len(rest) == 3) else ""
    kind = gate_kind(rest[1:])
    return "gate_exec" if kind == "gate" and gate_repo_exec(rest[1:], cwd) else kind


def own(words: list[str], cwd: str) -> str:
    if not words:
        return ""
    if same(allow.program(words[0], cwd) + (".exe" if STRATA.suffix else ""), STRATA):
        return "strata" if words[1:2] in (["check"], ["score"]) and "--ask" not in words else ""
    if interpreter(words[0], cwd) and (rest := guard_args(words[1:], cwd)):
        return guard_kind(rest, cwd)
    return ""


def policy(words: list[str], here: str, kind: str, table: dict | None, allow_enabled: bool) -> tuple[bool, dict]:
    key = "gate" if kind in ALWAYS_ASK else kind
    values = {key: table.get(key, "ask")} if key and table is not None else {}
    if kind == "install" and values.get(key) == "ask" and installed(here):
        values[key] = "yes"
    if kind in ALWAYS_ASK:
        values[kind] = "ask"
    listed = allow_enabled and (bool(kind) or allow.ruled(words, here, "allow"))
    return listed, values


def reason(key: str, runner: str, level: str) -> str:
    if key in ALWAYS_ASK:
        return UNTRUSTED if key == "gate_exec" else USER_ONLY
    subject = f"{runner} is not allow-listed" if key == "runner" else REASONS.get(key, f"This command uses {key} syntax")
    return f"{subject}. [syntax] in guard.toml sets {key} to {level}."


def verdict(values: dict, approved: bool, runner: str = "") -> Decision | None:
    for level, action in (("no", "deny"), ("ask", "ask")):
        flagged = [k for k, v in values.items() if v == level]
        if flagged:
            details = " ".join(reason(k, runner, level) for k in flagged)
            return Decision(action, f"agent-guard: {details}")
    return Decision("allow") if approved and "pass" not in values.values() else None


def decide(command: str, cwd: str, table: dict | None, allow_enabled: bool = True) -> Decision | None:
    values = {k: table.get(k, "ask") for k in kinds(command)} if table is not None else {}
    parts, owned = [], []
    for words, here in allow.located(command, cwd):
        kind = own(words, here)
        if kind == "user_only" and (words, here) not in allow.located(without_text(command), cwd):
            kind = ""
        listed, checks = policy(words, here, kind, table, allow_enabled)
        parts.append(listed)
        owned.append(kind in ("gate", "strata"))
        values.update(checks)
    if table is None:
        if values:
            return verdict(values, False)
        return Decision("allow") if allow_enabled and owned and all(owned) else None
    approved = bool(parts) and all(parts)
    runner = "" if approved else allow.runner(command, cwd)
    key = "plain" if approved else "runner" if runner else "unlisted"
    return verdict(values | {key: table[key]}, approved, runner)
