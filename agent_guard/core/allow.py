import fnmatch
import os
import re
import sys
from pathlib import Path

from . import prose
from .config import DEFAULTS, ENTRY, enabled, for_path, resolve, same
from .shell import ASSIGNMENT, CHDIR, NULL_TARGETS, REDIRECT, expanded, lex_words, operands, split_outside, tokens

RUNNERS = {"py", "node", "npx", "deno", "bun", "bunx", "tsx", "ts-node", "ruby", "perl", "php", "lua"}
PYTHON_NAME = re.compile(r"^python(?:\d[\d.]*|w)?$")
SUBSTAGE = re.compile(r"&&|\|\||[;|\n`]|(?<![<>])&|&(?!(?:\d+|-)(?:[\s;|&<>()`]|$))|[$<>]\(")
EXTS = (".exe", ".cmd", ".bat")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd", "eval", "parallel", "iex",
          "invoke-expression", "trap", "su", "runuser", "script", "flock", "taskset", "chrt"}
EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir"}
WRAPPERS = {"timeout", "nice", "env", "sudo", "doas", "xargs", "stdbuf", "nohup", "time", "command", "builtin", "exec",
            "ionice", "watch", "coproc", "setsid", "unbuffer", "if", "then", "else", "elif", "do", "while", "until",
            "!", "{"}
FRONTENDS = {"uv": ("run", ""), "poetry": ("run", ""), "npm": ("exec", "npx")}
LAUNCHERS = {"make", "gmake", "nmake", "just", "rake", "pytest", "py.test", "tox", "nox", "npm", "pnpm", "yarn", "cargo",
             "go", "gradle", "gradlew", "mvn", "mvnw", "ant", "dotnet", "cmake", "ctest", "ninja", "meson", "bazel",
             "jest", "vitest", "mocha", "bundle", "rails", "composer", "mix", "sbt", "swift", "stack", "cabal", "uv",
             "poetry", "pipenv", "hatch", "pdm", "pre-commit", "invoke"}
GIT_CONFIG = ("-c", "--config-env", "--exec-path")


def verify_command(session_id: str) -> str:
    exe = sys.executable.replace("\\", "/")
    python = f'"{exe}"' if " " in exe else exe
    return f'{python} -I -S "{ENTRY}" gate --dirty "{session_id}" --changed --run-tests'


def repo_exec_for_session(session_id: str, cwd: str) -> bool:
    from pathlib import Path
    from . import loop
    from .config import load, repo_root

    roots = [Path(r) for r in loop.dirty(session_id)] or [repo_root(resolve(".", cwd))]
    return any(load(r)["repo_exec"] for r in roots if r is not None)


def approved(command: str, session_id: str, cwd: str = "") -> bool:
    text = command.strip()
    if session_id and text == verify_command(session_id) and not repo_exec_for_session(session_id, cwd):
        return True
    draft = prose.check_command(prose.split(DEFAULTS["prose_command"]))
    return bool(draft) and text in (draft, f"{draft} --detail")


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


def folded(text: str, i: int, loose: bool) -> str:
    return os.path.normcase(text) if loose or i == 0 or ("/" in text and not text.startswith("-")) else text


def fits(words: list[str], pattern: list[str], loose: bool = False) -> bool:
    if pattern and pattern[-1] == "*":
        return len(words) >= len(pattern) - 1 and fits(words[:len(pattern) - 1], pattern[:-1], loose)
    return len(words) == len(pattern) and all(
        fnmatch.fnmatchcase(folded(w, i, loose), folded(p, i, loose)) for i, (w, p) in enumerate(zip(words, pattern)))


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
    return [p.strip() for p in split_outside(SUBSTAGE, command) if p.strip()]


def lexed(stage: str) -> list[list[str]]:
    words = next((w for text in (stage, stage + '"', stage + "'") if (w := lex_words(text)) is not None), None)
    if words is None:
        return [tokens(stage)]
    groups = [[]]
    for w in words:
        if w and not w.strip("()"):
            groups.append([])
        else:
            groups[-1].append(w)
    return groups


def heads(command: str):
    for stage in stages(command):
        for words in lexed(stage):
            yield from command_heads(words)


def located(command: str, cwd: str):
    here = cwd
    for stage in stages(command):
        for words in lexed(stage):
            for head in command_heads(words):
                yield from ((head, d) for d in dict.fromkeys((cwd, here)))
                if names(head[0]) & CHDIR and (dirs := operands(head[1:])):
                    here = resolve(dirs[-1], here)


def shell_heads(args: list[str]):
    for i, arg in enumerate(args):
        if not arg.startswith("-"):
            yield from heads(expanded(arg))
            yield from command_heads(args[i:])


def frontend_heads(found: set[str], rest: list[str]):
    for sub, implied in (FRONTENDS[n] for n in found if n in FRONTENDS):
        for k in (k for k in skips(rest) if k < len(rest) and rest[k] == sub):
            yield from run_heads(implied, rest[k + 1:])


def run_heads(implied: str, inner: list[str]):
    if implied:
        yield [implied] + inner
    for j in skips(inner):
        yield from command_heads(inner[j:])
        if j < len(inner) and inner[j].lower().endswith((".py", ".pyw")):
            yield ["python"] + inner[j:]


def named_heads(found: set[str], rest: list[str]):
    if "function" in found or ("coproc" in found and rest[1:2] and rest[1] in WRAPPERS):
        yield from command_heads(rest[1:])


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
    yield from named_heads(found, words[i + 1:])
    if not found & WRAPPERS:
        return
    for j in range(i + 1, len(words)):
        if words[j].startswith("-") and "=" in words[j]:
            yield from heads(words[j].split("=", 1)[1])
        elif not words[j].startswith("-"):
            yield from heads(words[j])
            yield from command_heads(words[j:])


def skips(rest: list[str]):
    for j in range(len(rest) + 1):
        yield j
        if j < len(rest) and not (rest[j].startswith("-") or (j and rest[j - 1].startswith("-"))):
            return


def ask_fits(words: list[str], rule: list[str], cwd: str, anchored: bool = False) -> bool:
    rest = [word(t, cwd) for t in words[1:]]
    bare = not (anchored and "/" in words[0].replace("\\", "/"))
    firsts = names(words[0]) if rule and "/" not in rule[0] and bare else {program(words[0], cwd)}
    starts = [0] if anchored else list(skips(rest))
    return any(fits([first] + rest[j:], rule, not anchored) for first in firsts for j in starts)


def matches_ask(words: list[str], rule: list[str], cwd: str, anchored: bool = False) -> bool:
    return any(ask_fits(w, rule, cwd, anchored) for w in (words, [t.replace("\\", "") for t in words]))


def asking(command: str, cwd: str, key: str = "ask") -> dict | None:
    cfg = for_path(resolve(".", cwd))
    return cfg if command and enabled(cfg, key) else None


def git_config(words: list[str]) -> bool:
    return "git" in names(words[0]) and any(w.startswith(GIT_CONFIG) for w in words[1:])


def script(words: list[str]) -> bool:
    head = words[0] if words else ""
    found = names(head)
    return (bool(runner_name(head)) or bool(found & (SHELLS | LAUNCHERS)) or "/" in head.replace("\\", "/")
            or (bool(words) and git_config(words)))


def trusted(base, key: str, words: list[str]) -> bool:
    return key != "allow" or same(base, Path.home()) or not script(words)


def ruled(words: list[str], cwd: str, key: str) -> bool:
    if (cfg := asking(" ".join(words), cwd, key)) is None:
        return False
    return any(matches_ask(words, normal(p, str(base)), cwd, key == "allow") for base, p in cfg[key]
               if trusted(base, key, words))


def rule_hits(command: str, cwd: str, key: str) -> list[bool]:
    return [ruled(words, here, key) for words, here in located(command, cwd)]


def rule_hit(command: str, cwd: str, key: str) -> bool:
    return any(any(rule_hits(text, cwd, key)) for text in dict.fromkeys((command, expanded(command))))


def rule_reason(command: str, cwd: str) -> str:
    if rule_hit(command, cwd, "ask"):
        return "agent-guard: command matches ask rule in .agents/guard.toml; confirm before running."
    return ""


def deny_reason(command: str, cwd: str) -> str:
    if rule_hit(command, cwd, "deny"):
        return "agent-guard: command matches deny rule in .agents/guard.toml."
    return ""


def redirects(command: str) -> bool:
    return any(t and t.strip("\"'").lower() not in NULL_TARGETS for t in REDIRECT.findall(expanded(command)))


def assigns(command: str) -> bool:
    return any(words and ASSIGNMENT.match(words[0]) for stage in stages(command) for words in lexed(stage))


def tool_allowed(name: str, cwd: str) -> bool:
    cfg = for_path(resolve(".", cwd))
    return any(fnmatch.fnmatchcase(name, p) for _, p in cfg["allow_tools"])


def runner(command: str, cwd: str) -> str:
    found = (runner_name(words[0]) for text in dict.fromkeys((command, expanded(command)))
             for words, here in located(text, cwd) if asking(text, here) is not None)
    return next((name for name in found if name), "")


def runner_reason(command: str, cwd: str) -> str:
    if not (name := runner(command, cwd)):
        return ""
    return f"agent-guard: {name} is not allow-listed; confirm before running."
