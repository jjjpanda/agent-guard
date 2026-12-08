import fnmatch
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from .config import GUARD_ROOT, STRATA, enabled, for_path, resolve
from .shell import ASSIGNMENT, tokens

DQUOTE_BAD = set("$`\r\n")
NON_ASCII = re.compile(r"[^\x20-\x7e\t\n]")
UNSAFE = re.compile(r"[^A-Za-z0-9_ \t\n./:=@+'\";&|-]|(?<!&)&(?!&)|[^\s;&|]([\"'])x*\1|([\"'])x*\2[^\s;&|]|([\"'])\3")
SPLIT = re.compile(r"&&|\|\||;|\||\n")
HELPERS = ("echo *",)
RUNNERS = {"py", "node", "npx", "deno", "bun", "bunx", "tsx", "ts-node", "ruby", "perl", "php", "lua"}
PYTHON_NAME = re.compile(r"^python(?:\d[\d.]*|w)?$")
SUBSTAGE = re.compile(r"&&|\|\||[;|\n&`]|\$\(")
EXTS = (".exe", ".cmd", ".bat")
BATCH = (".cmd", ".bat")
BATCH_BAD = re.compile(r'[%!^&|<>"()]')
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd", "eval", "parallel", "iex",
          "invoke-expression"}
EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir"}
WRAPPERS = {"timeout", "nice", "env", "sudo", "doas", "xargs", "stdbuf", "nohup", "time", "command", "builtin", "exec",
            "ionice", "watch", "if", "then", "else", "elif", "do", "while", "until", "!", "{"}
VALUE_FLAGS = {"-a", "-c", "-C", "-d", "-D", "-e", "-E", "-g", "-h", "-i", "-I", "-k", "-l", "-L", "-n", "-o", "-p", "-P",
               "-r", "-s", "-S", "-t", "-u", "-U"}
FRONTENDS = {"uv": ("run", ""), "poetry": ("run", ""), "npm": ("exec", "npx")}
DURATION = re.compile(r"^[\d.]+[smhd]?$")
VERIFY = ["gate", "--dirty", "*", "--changed", "--run-tests"]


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
    if mask is None or NON_ASCII.search(command) or UNSAFE.search(mask):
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


def exact_exe(path: str) -> str:
    return path if os.path.isfile(strip_exe(path)) else strip_exe(path)


def program(token: str, base: str) -> str:
    if "/" in token.replace("\\", "/"):
        return exact_exe(resolve(token, base).replace("\\", "/"))
    return strip_exe(os.path.basename(token).lower())


def batch_unsafe(part: str) -> bool:
    words = tokens(part)
    head = (shutil.which(words[0]) or "") if words else ""
    return any(t.lower().endswith(BATCH) for t in [head, *words]) and bool(BATCH_BAD.search(part))


def normalize(words: list[str], base: str) -> list[str]:
    return [program(words[0], base)] + [word(t, base) for t in words[1:]] if words else []


def normal(text: str, base: str) -> list[str]:
    return normalize(tokens(text), base)


def folded(text: str, i: int, loose: bool) -> str:
    return os.path.normcase(text) if loose or i == 0 or ("/" in text and not text.startswith("-")) else text


def fits(words: list[str], pattern: list[str], loose: bool = False) -> bool:
    if pattern and pattern[-1] == "*":
        return len(words) >= len(pattern) - 1 and fits(words[:len(pattern) - 1], pattern[:-1], loose)
    return len(words) == len(pattern) and all(
        fnmatch.fnmatchcase(folded(w, i, loose), folded(p, i, loose)) for i, (w, p) in enumerate(zip(words, pattern)))


def builtin_patterns() -> list[list[str]]:
    base = str(GUARD_ROOT)
    exe = Path(sys.executable).as_posix()
    guard = (GUARD_ROOT / "guard.py").as_posix()
    strata = STRATA.as_posix()
    prefixes = (["python*", "-I", "-S", guard], ["python*", guard], [exe, "-I", "-S", guard], [exe, guard])
    raw = [p + VERIFY for p in prefixes] + [[strata, "check", "*"], [strata, "score", "*"]]
    return [normalize(parts, base) for parts in raw]


def patterns(cfg: dict) -> list[list[str]]:
    return builtin_patterns() + [normal(p, str(base)) for base, p in cfg["allow"]]


def approved(command: str, cwd: str) -> bool:
    cfg = for_path(resolve(".", cwd))
    parts = segments(command or "")
    if not parts or not enabled(cfg, "allow"):
        return False
    known, helpers = patterns(cfg), [normal(p, cwd) for p in HELPERS]
    if any(batch_unsafe(p) for p in parts):
        return False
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


def names(token: str) -> set[str]:
    return {strip_ext(os.path.basename(t).lower()) for t in (token.replace("\\", "/"), token.replace("\\", ""))}


def runner_name(token: str) -> str:
    return next((n for n in names(token) if n in RUNNERS or PYTHON_NAME.match(n)), "")


def stages(command: str) -> list[str]:
    mask = masked(command)
    if mask is None:
        parts = SUBSTAGE.split(command)
    else:
        cuts = [0] + [p for m in SUBSTAGE.finditer(mask) for p in (m.start(), m.end())] + [len(command)]
        parts = [command[cuts[i]:cuts[i + 1]] for i in range(0, len(cuts), 2)]
    return [p.strip() for p in parts if p.strip()]


def lexed(stage: str) -> list[list[str]]:
    lex = shlex.shlex(stage, posix=True, punctuation_chars="()")
    lex.whitespace_split, lex.commenters, lex.escape = True, "", ""
    try:
        words = list(lex)
    except ValueError:
        return [tokens(stage)]
    groups = [[]]
    for w in words:
        if w in ("(", ")"):
            groups.append([])
        else:
            groups[-1].append(w)
    return groups


def heads(command: str):
    for stage in stages(command):
        for words in lexed(stage):
            yield from command_heads(words)


def shell_heads(args: list[str]):
    for i, arg in enumerate(args):
        if not arg.startswith(("-", "/")):
            yield from heads(arg)
            yield from command_heads(args[i:])


def frontend_heads(found: set[str], rest: list[str]):
    for sub, implied in (FRONTENDS[n] for n in found if n in FRONTENDS):
        k = next((k for k, w in enumerate(rest) if not w.startswith("-")), len(rest))
        if k == len(rest) or rest[k] != sub:
            continue
        inner = rest[k + 1:]
        if implied:
            yield [implied] + inner
        for j in skips(inner):
            yield from command_heads(inner[j:])


def command_heads(words: list[str]):
    i = 0
    while i < len(words) and ASSIGNMENT.match(words[i]):
        i += 1
    if i == len(words):
        return
    yield words[i:]
    found = names(words[i])
    if found & SHELLS:
        yield from shell_heads(words[i + 1:])
    if "find" in found:
        for j, w in enumerate(words[i + 1:], i + 2):
            if w in EXEC_FLAGS:
                yield from command_heads(words[j:])
    yield from frontend_heads(found, words[i + 1:])
    if not found & WRAPPERS:
        return
    i += 1
    while i < len(words) and (words[i].startswith("-") or DURATION.match(words[i])):
        if "=" in words[i]:
            yield from heads(words[i].split("=", 1)[1])
        if words[i] in VALUE_FLAGS and i + 1 < len(words):
            i += 1
            yield from heads(words[i])
            yield from command_heads(words[i:])
        i += 1
    yield from command_heads(words[i:])


def skips(rest: list[str]):
    for j in range(len(rest) + 1):
        yield j
        if j < len(rest) and not (rest[j].startswith("-") or (j and rest[j - 1].startswith("-"))):
            return


def ask_fits(words: list[str], rule: list[str], cwd: str) -> bool:
    rest = [word(t, cwd) for t in words[1:]]
    firsts = names(words[0]) if rule and "/" not in rule[0] else {program(words[0], cwd)}
    return any(fits([first] + rest[j:], rule, True) for first in firsts for j in skips(rest))


def matches_ask(words: list[str], rule: list[str], cwd: str) -> bool:
    return any(ask_fits(w, rule, cwd) for w in (words, [t.replace("\\", "") for t in words]))


def asking(command: str, cwd: str) -> dict | None:
    cfg = for_path(resolve(".", cwd))
    return cfg if command and enabled(cfg, "ask") else None


def rule_reason(command: str, cwd: str) -> str:
    if (cfg := asking(command, cwd)) is None:
        return ""
    rules = [normal(p, str(base)) for base, p in cfg["ask"]]
    if any(matches_ask(words, p, cwd) for words in heads(command) for p in rules):
        return "agent-guard: command matches ask rule in .agents/guard.toml; confirm before running."
    return ""


def runner(command: str) -> str:
    return next((name for words in heads(command) if (name := runner_name(words[0]))), "")


def runner_reason(command: str, cwd: str) -> str:
    if asking(command, cwd) is None or not (name := runner(command)):
        return ""
    return f"agent-guard: {name} is not allow-listed; confirm before running."
