import fnmatch
import os
import re
import sys
from pathlib import Path

from .config import GUARD_ROOT, STRATA, enabled, for_path, resolve
from .shell import tokens

DQUOTE_BAD = set("$`\r\n")
UNSAFE = re.compile(r"[`<>()\r]|\$\(|(?<!&)&(?!&)|[^\s;&|]([\"'])x*\1|([\"'])x*\2[^\s;&|]")
SPLIT = re.compile(r"&&|\|\||;|\||\n")
HELPERS = ("echo *", "printf *")
RUNNERS = {"py", "node", "npx", "deno", "bun", "bunx", "tsx", "ts-node", "ruby", "perl", "php", "lua"}
PYTHON_NAME = re.compile(r"^python(?:\d[\d.]*|w)?$")
SUBSTAGE = re.compile(r"&&|\|\||[;|\n&`]|\$\(")
EXTS = (".exe", ".cmd", ".bat")
SHELL_FLAGS = {"-c", "-command", "/c", "/k"}


def quote_end(command: str, start: int) -> int | None:
    if start > 0 and (command[start - 1] == "\\" or command[start - 1 : start + 1] == "$'"):
        return None
    end = command.find(command[start], start + 1)
    if end < 0:
        return None
    inner = command[start + 1 : end]
    if command[start] == '"' and (inner.endswith("\\") or any(ch in DQUOTE_BAD for ch in inner)):
        return None
    return end


def masked(command: str) -> str | None:
    out, i = [], 0
    while i < len(command):
        if command[i] in "'\"":
            end = quote_end(command, i)
            if end is None:
                return None
            out.append(command[i] + "x" * (end - i - 1) + command[end])
            i = end + 1
        else:
            out.append(command[i])
            i += 1
    return "".join(out)


def segments(command: str) -> list[str] | None:
    mask = masked(command)
    if mask is None or UNSAFE.search(mask):
        return None
    cuts = [0] + [p for m in SPLIT.finditer(mask) for p in (m.start(), m.end())] + [len(command)]
    parts = [command[cuts[i]:cuts[i + 1]].strip() for i in range(0, len(cuts), 2)]
    return [p for p in parts if p]


def word(token: str, base: str) -> str:
    if token == "-" or token.startswith("-"):
        return token
    path = resolve(token, base)
    return path.replace("\\", "/") if os.path.isfile(path) else token


def strip_exe(path: str) -> str:
    return path[:-4] if path.lower().endswith(".exe") else path


def program(token: str, base: str) -> str:
    if "/" in token.replace("\\", "/"):
        return strip_exe(resolve(token, base).replace("\\", "/"))
    return strip_exe(os.path.basename(token).lower())


def normalize(words: list[str], base: str) -> list[str]:
    return [program(words[0], base)] + [word(t, base) for t in words[1:]] if words else []


def normal(text: str, base: str) -> list[str]:
    return normalize(tokens(text), base)


def fits(words: list[str], pattern: list[str]) -> bool:
    if pattern and pattern[-1] == "*":
        return len(words) >= len(pattern) - 1 and fits(words[:len(pattern) - 1], pattern[:-1])
    fold = os.path.normcase
    return len(words) == len(pattern) and all(fnmatch.fnmatchcase(fold(w), fold(p)) for w, p in zip(words, pattern))


def builtin_patterns() -> list[list[str]]:
    base = str(GUARD_ROOT)
    exe = Path(sys.executable).as_posix()
    guard = (GUARD_ROOT / "guard.py").as_posix()
    strata = STRATA.as_posix()
    raw = (
        ["python*", "-I", "-S", guard, "gate", "*"],
        ["python*", guard, "gate", "*"],
        [exe, "-I", "-S", guard, "gate", "*"],
        [exe, guard, "gate", "*"],
        [strata, "check", "*"],
        [strata, "score", "*"],
    )
    return [normalize(parts, base) for parts in raw]


def patterns(cfg: dict) -> list[list[str]]:
    return builtin_patterns() + [normal(p, str(base)) for base, p in cfg["allow"]]


def approved(command: str, cwd: str) -> bool:
    cfg = for_path(resolve(".", cwd))
    parts = segments(command or "")
    if not parts or not enabled(cfg, "allow"):
        return False
    known, helpers = patterns(cfg), [normal(p, cwd) for p in HELPERS]
    found = [normal(p, cwd) for p in parts]
    if not all(any(fits(w, p) for p in known + helpers) for w in found):
        return False
    return any(any(fits(w, p) for p in known) for w in found)


def strip_ext(name: str) -> str:
    low = name.lower()
    for ext in EXTS:
        if low.endswith(ext):
            return name[:-len(ext)]
    return name


def runner_name(token: str) -> str:
    name = strip_ext(os.path.basename(token.replace("\\", "/")).lower())
    return name if name in RUNNERS or PYTHON_NAME.match(name) else ""


def stages(command: str) -> list[str]:
    mask = masked(command)
    if mask is None:
        parts = SUBSTAGE.split(command)
    else:
        cuts = [0] + [p for m in SUBSTAGE.finditer(mask) for p in (m.start(), m.end())] + [len(command)]
        parts = [command[cuts[i]:cuts[i + 1]] for i in range(0, len(cuts), 2)]
    return [p.strip() for p in parts if p.strip()]


def heads(command: str):
    for stage in stages(command):
        words = tokens(stage)
        for i, prev in enumerate([""] + words[:-1]):
            yield words[i:]
            if prev.lower() in SHELL_FLAGS:
                yield from heads(words[i])


def matches_ask(words: list[str], pattern: list[str]) -> bool:
    if pattern and pattern[-1] == "*":
        return len(words) >= len(pattern) - 1 and matches_ask(words[:len(pattern) - 1], pattern[:-1])
    fold = os.path.normcase
    if words and pattern and "/" not in pattern[0]:
        words = [strip_ext(os.path.basename(words[0].replace("\\", "/")).lower())] + words[1:]
    return len(words) == len(pattern) and all(fnmatch.fnmatchcase(fold(w), fold(p)) for w, p in zip(words, pattern))


def asking(command: str, cwd: str) -> dict | None:
    cfg = for_path(resolve(".", cwd))
    return cfg if command and enabled(cfg, "ask") else None


def rule_reason(command: str, cwd: str) -> str:
    if (cfg := asking(command, cwd)) is None:
        return ""
    rules = [normal(p, str(base)) for base, p in cfg["ask"]]
    if any(matches_ask(normalize(words, cwd), p) for words in heads(command) for p in rules):
        return "agent-guard: command matches ask rule in .agents/guard.toml; confirm before running."
    return ""


def runner(command: str) -> str:
    return next((name for words in heads(command) if (name := runner_name(words[0]))), "")


def runner_reason(command: str, cwd: str) -> str:
    if asking(command, cwd) is None or not (name := runner(command)):
        return ""
    return f"agent-guard: {name} is not allow-listed; confirm before running."
