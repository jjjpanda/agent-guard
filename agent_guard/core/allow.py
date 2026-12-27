import fnmatch
import os
import re
import shlex
import sys
from collections.abc import Iterator

from .config import ENTRY, RISKY, enabled, for_path, home, recall, resolve, same, task_folder, trusted_repo
from .shell import (
    ASSIGNMENT,
    CHDIR,
    NULL_TARGETS,
    REDIRECT,
    expanded,
    lex_words,
    operands,
    segments,
    split_outside,
    strip_redirects,
    tokens,
    without_redirects,
)

RUNNERS = {"py", "node", "npx", "deno", "bun", "bunx", "tsx", "ts-node", "ruby", "perl", "php", "lua"}
PYTHON_NAME = re.compile(r"^python(?:\d[\d.]*|w)?$")
SUBSTAGE = re.compile(r"&&|\|\||[;|\r\n`]|(?<![<>])&|&(?!(?:\d+|-)(?:[\s;|&<>()`]|$))|[$<>]\(|(?<!\S)[{}](?!\S)")
EXTS = (".exe", ".cmd", ".bat")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd", "eval", "parallel", "iex",
          "invoke-expression", "trap", "su", "runuser", "script", "flock", "taskset", "chrt", "source", "."}
EXEC_FLAGS = {"-exec", "-execdir", "-ok", "-okdir"}
WRAPPERS = {"timeout", "nice", "env", "sudo", "doas", "xargs", "stdbuf", "nohup", "time", "command", "builtin", "exec",
            "ionice", "watch", "coproc", "setsid", "unbuffer", "if", "then", "else", "elif", "do", "while", "until",
            "!"}
FRONTENDS = {"uv": ("run", ""), "poetry": ("run", ""), "npm": ("exec", "npx")}
LAUNCHERS = {"make", "gmake", "nmake", "just", "rake", "pytest", "py.test", "tox", "nox", "npm", "pnpm", "yarn", "cargo",
             "go", "gradle", "gradlew", "mvn", "mvnw", "ant", "dotnet", "cmake", "ctest", "ninja", "meson", "bazel",
             "jest", "vitest", "mocha", "bundle", "rails", "composer", "mix", "sbt", "swift", "stack", "cabal", "uv",
             "poetry", "pipenv", "hatch", "pdm", "pre-commit", "invoke", "pip", "pip3", "pipx"}
GIT_CONFIG = ("-c", "--config-env", "--exec-path")
UNDOES = {"restore", "clean", "reset", "checkout", "switch"}
LEADS = re.compile(r"\s*(?:cd|set-location)\s", re.I)
BOARD = re.compile(r"(?:localhost|(?<![\d.])127\.(?:0\.0\.)?1|(?<![\w:])::1)\W+(?:port\W+)?47821\b", re.I)
TEXT = {"git", "grep", "egrep", "rg", "findstr", "select-string", "sls", "sed", "echo", "printf", "cat"}
SHORT_FLAG = re.compile(r"-(?:[A-Za-z]|\[[^\]]+\])(?:[*?\[].*)?")


def guard_command(*args) -> str:
    exe = sys.executable.replace("\\", "/")
    python = f'"{exe}"' if " " in exe else exe
    return " ".join([python, "-I", "-S", f'"{ENTRY}"', *map(str, args)])


def strip_exe(path: str) -> str:
    return path[:-4] if path.lower().endswith(".exe") else path


def program(token: str, base: str) -> str:
    if "/" in token.replace("\\", "/"):
        return strip_exe(resolve(token, base).replace("\\", "/"))
    return strip_exe(os.path.basename(token).lower())


def path_args(words: list[str], base: str) -> list[str]:
    return recall("args", (tuple(words), base), lambda key: resolved_args(*key))


def resolved_args(words: tuple[str, ...], base: str) -> list[str]:
    args = [words[0]]
    for token in words[1:]:
        path = recall("paths", (token, base), lambda key: resolve(*key))
        if not token.startswith("-") and ("/" in token.replace("\\", "/") or os.path.isfile(path)):
            token = path.replace("\\", "/")
        args.append(token)
    return args


def folded(text: str, i: int, loose: bool) -> str:
    return os.path.normcase(text) if loose or i == 0 or ("/" in text and not text.startswith("-")) else text


def word_fits(word: str, pat: str, index: int, loose: bool) -> bool:
    if not SHORT_FLAG.fullmatch(pat):
        word, pat = folded(word, index, loose), folded(pat, index, loose)
    return fnmatch.fnmatchcase(word, pat)


def fits(words: list[str], pattern: list[str], loose: bool = False) -> bool:
    if not loose:
        if pattern[-1:] == ["*"]:
            return len(words) >= len(pattern) - 1 and fits(words[:len(pattern) - 1], pattern[:-1])
        return len(words) == len(pattern) and all(word_fits(w, p, i, loose) for i, (w, p) in enumerate(zip(words, pattern)))
    wi = pi = 0
    star = -1
    mark = 0
    while wi < len(words):
        if pi < len(pattern) and pattern[pi] == "*":
            star, mark, pi = pi, wi, pi + 1
        elif pi < len(pattern) and word_fits(words[wi], pattern[pi], wi, loose):
            wi, pi = wi + 1, pi + 1
        elif star >= 0:
            mark += 1
            wi, pi = mark, star + 1
        else:
            return False
    while pi < len(pattern) and pattern[pi] == "*":
        pi += 1
    return pi == len(pattern)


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


def invocations(command: str) -> Iterator[str | list[str]]:
    for stage in stages(command):
        for words in lexed(strip_redirects(stage)):
            yield from command_heads(words)


def heads(command: str):
    for item in invocations(command):
        if isinstance(item, str):
            yield from heads(item)
        else:
            yield item


def placed(command: str, cwd: str):
    here = cwd
    for head in heads(command):
        yield head, here
        if names(head[0]) & CHDIR and (dirs := operands(head[1:])):
            here = resolve(dirs[-1], here)


def located(command: str, cwd: str):
    for head, here in placed(command, cwd):
        if cwd != here:
            yield head, cwd
        yield head, here


def write_commands(command: str, cwd: str) -> Iterator[tuple[str, str]]:
    for segment, here in segments(command, cwd):
        yield segment, here
        for item in invocations(without_redirects(segment)):
            if isinstance(item, str):
                yield from write_commands(item, here)
            else:
                yield shlex.join(item), here


def shell_heads(args: list[str]):
    for i, arg in enumerate(args):
        if not arg.startswith("-"):
            yield expanded(arg)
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


def wrapper_heads(found: set[str], rest: list[str]):
    for j, word in enumerate(rest):
        if word.startswith("-") and "=" in word:
            yield word.split("=", 1)[1]
        elif not word.startswith("-"):
            if "watch" in found or ("env" in found and j > 0 and rest[j - 1] in ("-S", "--split-string")):
                yield word
            yield from command_heads(rest[j:])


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
    if found & WRAPPERS:
        yield from wrapper_heads(found, words[i + 1:])


def skips(rest: list[str]):
    for j in range(len(rest) + 1):
        yield j
        if j < len(rest) and not (rest[j].startswith("-") or (j and rest[j - 1].startswith("-"))):
            return


def ask_fits(words: list[str], rule: list[str], cwd: str, anchored: bool = False) -> bool:
    rest = words[1:]
    bare = not (anchored and "/" in words[0].replace("\\", "/"))
    firsts = names(words[0]) if rule and "/" not in rule[0] and bare else {program(words[0], cwd)}
    starts = [0] if anchored else list(skips(rest))
    return any(fits([first] + rest[j:], rule, not anchored) for first in firsts for j in starts)


def matches_rule(words: list[str], pattern: str, base: str, cwd: str, anchored: bool) -> bool:
    rule = tokens(pattern)
    if not rule:
        return False
    rule[0] = program(rule[0], base)
    if ask_fits(words, rule, cwd, anchored):
        return True
    if anchored:
        return False
    if ask_fits([t.replace("\\", "") for t in words], rule, cwd):
        return True
    return ask_fits(path_args(words, cwd), path_args(rule, base), cwd)


def asking(command: str, cwd: str, key: str = "ask") -> dict | None:
    cfg = for_path(resolve(".", cwd))
    return cfg if command and enabled(cfg, key) else None


def git_config(words: list[str]) -> bool:
    return "git" in names(words[0]) and any(w == "config" or w.startswith(GIT_CONFIG) for w in words[1:])


def script(words: list[str]) -> bool:
    head = words[0] if words else ""
    found = names(head)
    return (bool(runner_name(head)) or bool(found & (SHELLS | LAUNCHERS)) or "/" in head.replace("\\", "/")
            or (bool(words) and git_config(words)))


def trusted(base, cfg: dict, key: str, words: list[str]) -> bool:
    return key != "allow" or same(base, home()) or (trusted_repo(cfg) and not script(words))


def git_folder(words: list[str], cwd: str) -> tuple[list[str], str]:
    while len(words) > 3 and words[1] == "-C" and "git" in names(words[0]):
        words, cwd = [words[0], *words[3:]], resolve(words[2], cwd)
    return words, cwd


def ruled(words: list[str], cwd: str, key: str, skip=()) -> bool:
    if (cfg := asking(" ".join(words), cwd, key)) is None:
        return False
    forms = [words, git_folder(words, cwd)[0]] if key == "allow" else [words]
    return any(matches_rule(form, p, str(base), cwd, key == "allow") and trusted(base, cfg, key, form)
               for form in forms for base, p in cfg[key] if p not in skip)


def one_folder(command: str, cwd: str) -> str:
    found = list(placed(command, cwd))
    moves = [words for words, _ in found if names(words[0]) & CHDIR]
    if not moves:
        return cwd
    return found[-1][1] if len(moves) == 1 and LEADS.match(command) and operands(moves[0][1:]) else ""


def undoes_task(words: list[str], cwd: str) -> bool:
    words, folder = git_folder(words, cwd)
    return "git" in names(words[0]) and bool(UNDOES & set(words[1:2])) and task_folder(folder)


def rule_hits(command: str, cwd: str, key: str) -> list[bool]:
    folder = one_folder(command, cwd) if key == "ask" else ""
    return [ruled(words, here, key, RISKY if folder and undoes_task(words, folder) else ()) for words, here in located(command, cwd)]


def rule_hit(command: str, cwd: str, key: str) -> bool:
    return any(any(rule_hits(text, cwd, key)) for text in dict.fromkeys((command, expanded(command))))


def rule_reason(command: str, cwd: str) -> str:
    if rule_hit(command, cwd, "ask"):
        return "agent-guard: command matches an ask rule (built in, or from .agents/guard.toml); confirm before running."
    if any(BOARD.search(" ".join(words)) and not names(words[0]) & TEXT for words, _ in located(command, cwd)):
        return "agent-guard: this command names the user's board, which acts as the user; confirm before running."
    return ""


def deny_reason(command: str, cwd: str) -> str:
    if rule_hit(command, cwd, "deny"):
        return "agent-guard: command matches deny rule in .agents/guard.toml."
    return ""


def redirects(command: str) -> bool:
    return any(t and t.strip("\"'").lower() not in NULL_TARGETS for t in REDIRECT.findall(expanded(command)))


def assigns(command: str) -> bool:
    return any(words and ASSIGNMENT.match(words[0]) for stage in stages(command) for words in lexed(stage))


def runner(command: str, cwd: str) -> str:
    found = (runner_name(words[0]) for text in dict.fromkeys((command, expanded(command)))
             for words, _ in located(text, cwd))
    return next((name for name in found if name), "")
