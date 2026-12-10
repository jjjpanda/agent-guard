import re
import sys
from pathlib import Path

from . import allow
from .config import ENTRY, STRATA, load, repo_root, resolve, same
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


def gate_args(args: list[str]) -> list[str] | None:
    i = 0
    while i < len(args) and args[i] in PYTHON_FLAGS:
        i += 1
    if i + 1 >= len(args) or not same(args[i], ENTRY) or args[i + 1] != "gate":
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
        from . import loop
        roots = [Path(r) for r in loop.dirty(rest[i + 1])] or [repo_root(resolve(".", cwd))]
    elif "--repo" in rest and (i := rest.index("--repo")) + 1 < len(rest):
        roots = [repo_root(resolve(rest[i + 1], cwd))]
    else:
        roots = [repo_root(resolve(".", cwd))]
    return any(load(r)["repo_exec"] for r in roots if r is not None)


def interpreter(token: str, cwd: str) -> bool:
    if "/" not in token.replace("\\", "/"):
        return bool(allow.runner_name(token))
    return same(allow.program(token, cwd), allow.strip_exe(sys.executable))


def own(words: list[str], cwd: str, session_id: str = "") -> str:
    if not words:
        return ""
    if same(allow.program(words[0], cwd) + (".exe" if STRATA.suffix else ""), STRATA):
        return "strata" if words[1:2] in (["check"], ["score"]) and "--ask" not in words else ""
    if interpreter(words[0], cwd) and (rest := gate_args([allow.word(w, cwd) for w in words[1:]])) is not None:
        kind = gate_kind(rest, session_id)
        return "gate_exec" if kind == "gate" and gate_repo_exec(rest, cwd) else kind
    return ""


def installed(cwd: str) -> bool:
    from ..gate.files import toplevel
    from ..gate.install import pending

    root = toplevel(Path(cwd or "."))
    return root is not None and not pending(root)


def listed_part(words: list[str], here: str, table: dict, allow_enabled: bool = True, session_id: str = "") -> bool:
    if allow_enabled and allow.ruled(words, here, "allow"):
        return True
    kind = own(words, here, session_id)
    if not allow_enabled or not kind or kind == "gate_exec":
        return False
    return table.get(kind) == "yes" or (kind == "install" and table.get(kind) == "ask" and installed(here))


def refused(command: str, cwd: str, table: dict, session_id: str = "") -> list[str]:
    found = []
    for words, here in allow.located(command, cwd):
        kind = own(words, here, session_id)
        key = "gate" if kind == "gate_exec" else kind
        if table.get(key) == "no":
            found.append(key)
    return found


def listed(command: str, cwd: str, table: dict, allow_enabled: bool = True, session_id: str = "") -> bool:
    hits = [listed_part(words, here, table, allow_enabled, session_id) for words, here in allow.located(command, cwd)]
    return bool(hits) and all(hits)


def all_own_deferred(command: str, cwd: str, session_id: str = "") -> bool:
    parts = list(allow.located(command, cwd))
    if not parts:
        return False
    kinds_seen = [own(words, here, session_id) for words, here in parts]
    return "gate_exec" in kinds_seen and all(
        kind in ("gate", "gate_exec", "strata") or allow.ruled(words, here, "allow")
        for (words, here), kind in zip(parts, kinds_seen)
    )


def verdict(value: str, reason: str) -> Decision | None:
    if value == "no":
        return Decision("deny", reason.replace("confirm before running", "denied by [syntax] in guard.toml"))
    return Decision("ask", reason) if value == "ask" else None


def decide(command: str, cwd: str, table: dict, allow_enabled: bool = True, session_id: str = "") -> Decision | None:
    found = kinds(command)
    values = {k: table.get(k, "ask") for k in found}
    flagged = [k for k, v in values.items() if v != "yes"]
    if flagged:
        worst = "no" if "no" in values.values() else "ask"
        return verdict(worst, f"agent-guard: command uses {', '.join(flagged)} ([syntax] in guard.toml); confirm before running.")
    if no := refused(command, cwd, table, session_id):
        return verdict("no", f"agent-guard: {', '.join(no)} is set to no ([syntax] in guard.toml); confirm before running.")
    if listed(command, cwd, table, allow_enabled, session_id):
        plain = table.get("plain", "ask")
        return Decision("approve") if plain == "yes" else verdict(plain, "agent-guard: plain command; confirm before running.")
    if all_own_deferred(command, cwd, session_id):
        return None
    if name := allow.runner(command, cwd):
        return verdict(table.get("runner", "ask"), f"agent-guard: {name} is not allow-listed; confirm before running.")
    return verdict(table.get("unlisted", "yes"), "agent-guard: command is not on the allow list in guard.toml; confirm before running.")
