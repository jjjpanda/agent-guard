import re
import sys

from ..gate.files import toplevel
from ..gate.install import installed
from . import allow, loop, verification
from .config import ENTRY, STRATA, load, resolve, same
from .event import Decision
from .shell import HEREDOC, masked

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
GATE_VALUES = {"--repo", "--dirty"}
PYTHON_FLAGS = {"-I", "-S", "-B", "-E", "-s"}
REASONS = {
    "plain": "This command is allow-listed",
    "unlisted": "This command is missing from the allow list",
    "gate": "This command runs the verification gate",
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
FIXED_REASONS = {
    "piece": "Part of this chain is missing from the allow list.",
    "gate_exec": "Verification can run code from an untrusted repository. Review it before approving this run "
                 "or adding the exact repository root to trusted_repos in ~/.agents/guard.toml.",
}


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


def gate_args(args: list[str], cwd: str) -> list[str] | None:
    i = 0
    while i < len(args) and args[i] in PYTHON_FLAGS:
        i += 1
    if i + 1 >= len(args) or not same(resolve(args[i], cwd), ENTRY) or args[i + 1] != "gate":
        return None
    return args[i + 2:]


def valid_gate_value(flag: str, value: str, session_id: str) -> bool:
    return bool(value) and not (flag == "--dirty" and session_id and value != session_id)


def gate_kind(rest: list[str], session_id: str = "") -> str:
    i, kind = 0, "gate"
    while i < len(rest):
        if rest[i] == "--install-hooks":
            kind = "install"
        elif rest[i] in GATE_VALUES and i + 1 < len(rest):
            if rest.count(rest[i]) > 1 or not valid_gate_value(rest[i], rest[i + 1], session_id):
                return ""
            i += 1
        elif rest[i] not in GATE_FLAGS:
            return ""
        i += 1
    return "" if kind == "install" and GATE_VALUES & set(rest) else kind


def gate_repo_exec(rest: list[str], cwd: str) -> bool:
    if "--check-hooks" in rest or "--install-hooks" in rest:
        return False
    if "--dirty" in rest and (i := rest.index("--dirty")) + 1 < len(rest):
        roots = [toplevel(r) for r in loop.dirty(rest[i + 1])] or [toplevel(resolve(".", cwd))]
    elif "--repo" in rest and (i := rest.index("--repo")) + 1 < len(rest):
        roots = [toplevel(resolve(rest[i + 1], cwd))]
    else:
        roots = [toplevel(resolve(".", cwd))]
    return any(r is None or verification.plan(load(r), "--run-tests" in rest) is None for r in roots)


def interpreter(token: str, cwd: str) -> bool:
    if "/" not in token.replace("\\", "/"):
        return bool(allow.PYTHON_NAME.fullmatch(allow.strip_exe(token).lower()))
    return same(allow.program(token, cwd), allow.strip_exe(sys.executable))


def own(words: list[str], cwd: str, session_id: str = "") -> str:
    if not words:
        return ""
    if same(allow.program(words[0], cwd) + (".exe" if STRATA.suffix else ""), STRATA):
        return "strata" if words[1:2] in (["check"], ["score"]) and "--ask" not in words else ""
    if interpreter(words[0], cwd) and (rest := gate_args(words[1:], cwd)) is not None:
        kind = gate_kind(rest, session_id)
        return "gate_exec" if kind == "gate" and gate_repo_exec(rest, cwd) else kind
    return ""


def policy(words: list[str], here: str, kind: str, table: dict | None, allow_enabled: bool) -> tuple[bool, dict]:
    key = "gate" if kind == "gate_exec" else kind
    values = {key: table.get(key, "ask")} if key and table is not None else {}
    if kind == "install" and values.get(key) == "ask" and installed(here):
        values[key] = "yes"
    if kind == "gate_exec":
        values["gate_exec"] = "ask"
    listed = allow_enabled and (bool(kind) or allow.ruled(words, here, "allow"))
    return listed, values


def reason(key: str, runner: str, level: str) -> str:
    if key in FIXED_REASONS:
        return FIXED_REASONS[key]
    subject = f"{runner} is not allow-listed" if key == "runner" else REASONS.get(key, f"This command uses {key} syntax")
    return f"{subject}. [syntax] in guard.toml sets {key} to {level}."


def verdict(values: dict, approved: bool, runner: str = "") -> Decision | None:
    for level, action in (("no", "deny"), ("ask", "ask")):
        flagged = [k for k, v in values.items() if v == level]
        if flagged:
            details = " ".join(reason(k, runner, level) for k in flagged)
            return Decision(action, f"agent-guard: {details}")
    return Decision("allow") if approved else None


def listing(table: dict, approved: bool, runner: str, chained: bool) -> dict:
    key = "plain" if approved else "runner" if runner else "unlisted"
    return {"piece": "ask"} if chained and key == "unlisted" and table[key] == "yes" else {key: table[key]}


def decide(command: str, cwd: str, table: dict | None, allow_enabled: bool = True, session_id: str = "") -> Decision | None:
    values = {k: table.get(k, "ask") for k in kinds(command)} if table is not None else {}
    parts, owned = [], []
    for words, here in allow.located(command, cwd):
        kind = own(words, here, session_id)
        listed, checks = policy(words, here, kind, table, allow_enabled)
        parts.append(listed)
        owned.append(kind in ("gate", "strata"))
        values.update(checks)
    if table is None:
        if values:
            return verdict(values, False)
        if allow_enabled and owned and all(owned):
            return Decision("allow")
        return Decision("ask", message) if (message := allow.runner_reason(command, cwd)) else None
    approved = bool(parts) and all(parts)
    runner = "" if approved else allow.runner(command, cwd)
    return verdict(values | listing(table, approved, runner, "chain" in values), approved, runner)
