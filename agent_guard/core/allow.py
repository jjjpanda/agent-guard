import fnmatch
import os
import re
import shlex
import sys

from . import prose
from .config import DEFAULTS, ENTRY, enabled, for_path, resolve
from .shell import ASSIGNMENT, tokens

DQUOTE_BAD = set("$`\r\n")
RUNNERS = {"py", "node", "npx", "deno", "bun", "bunx", "tsx", "ts-node", "ruby", "perl", "php", "lua"}
PYTHON_NAME = re.compile(r"^python(?:\d[\d.]*|w)?$")
SUBSTAGE = re.compile(r"&&|\|\||[;|\n&`]|\$\(")
EXTS = (".exe", ".cmd", ".bat")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd", "eval", "parallel", "iex",
          "invoke-expression"}
EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir"}
WRAPPERS = {"timeout", "nice", "env", "sudo", "doas", "xargs", "stdbuf", "nohup", "time", "command", "builtin", "exec",
            "ionice", "watch", "if", "then", "else", "elif", "do", "while", "until", "!", "{"}
VALUE_FLAGS = {"-a", "-c", "-C", "-d", "-D", "-e", "-E", "-g", "-h", "-i", "-I", "-k", "-l", "-L", "-n", "-o", "-p", "-P",
               "-r", "-s", "-S", "-t", "-u", "-U"}
FRONTENDS = {"uv": ("run", ""), "poetry": ("run", ""), "npm": ("exec", "npx")}
DURATION = re.compile(r"^[\d.]+[smhd]?$")


def verify_command(session_id: str) -> str:
    exe = sys.executable.replace("\\", "/")
    python = f'"{exe}"' if " " in exe else exe
    return f'{python} -I -S "{ENTRY}" gate --dirty "{session_id}" --changed --run-tests'


def approved(command: str, session_id: str) -> bool:
    text = command.strip()
    if session_id and text == verify_command(session_id):
        return True
    draft = prose.check_command(prose.split(DEFAULTS["prose_command"]))
    return bool(draft) and text in (draft, f"{draft} --detail")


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
    return any(fits([first] + rest[j:], rule) for first in firsts for j in skips(rest))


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
