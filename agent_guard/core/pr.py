import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from itertools import groupby
from pathlib import Path

from . import allow, prose, shell
from .config import enabled, for_path, resolve, same
from .event import Decision, Event

BREAKS = ";&|()<>\n"
PASTED = re.compile(r"\"\$\(\s*cat\s+" + shell.HEREDOC_BODY.pattern + r"\s*\)\"", re.DOTALL)
HERE_STRING = re.compile(r"@(['\"])[ \t]*\r?\n(.*?)\n\1@", re.DOTALL)
UNKNOWN = re.compile(r"\$[A-Za-z_({]|^\$\d")
TEXT_FLAGS = ("--body", "-b")
FILE_FLAGS = ("--body-file", "-F")
WORKERS = 8
LIMIT = 4


def marked(command: str) -> tuple[str, dict[str, str]]:
    texts = {}

    def keep(text: str, rest: str = "") -> str:
        mark = f"heredoc:{len(texts)}"
        texts[mark] = text
        return f"{mark}{rest}"

    for pattern in (PASTED, shell.HEREDOC_BODY):
        command = pattern.sub(lambda m: keep(m[0].split("\n", 1)[1].rpartition(m[1])[0], m[2]), command)
    return HERE_STRING.sub(lambda m: keep(m[2]), command), texts


def pr_commands(command: str, cwd: str, verbs: tuple[str, ...] = ("create", "edit")) -> Iterator[tuple[list[str], str]]:
    words = shell.lex_words(command.replace("\\\n", " "), BREAKS) or []
    for apart, group in groupby(words, lambda word: bool(word) and not word.strip(BREAKS)):
        found = list(group)
        if apart:
            continue
        if allow.names(found[0]) & shell.CHDIR and (folders := shell.operands(found[1:])):
            cwd = resolve(folders[-1], cwd)
        for i in range(len(found) - 2):
            if "gh" in allow.names(found[i]) and found[i + 1] == "pr" and found[i + 2] in verbs:
                yield found[i + 3:], cwd


def flag_value(args: list[str], flags: tuple[str, ...]) -> str:
    for arg, after in zip(args, [*args[1:], ""]):
        flag, equals, value = arg.partition("=")
        if flag in flags:
            return value if equals else after
    return ""


def mentions(file: str, cwd: str, command: str) -> int:
    name = re.escape(Path(file).name)
    found = re.findall(rf"""(?<![\w.-])(?:{re.escape(file)}|[^\s"'=<>;&|()]*(?<![\w.-]){name})(?![\w.-])""", command)
    target = resolve(file, cwd)
    return sum("/" not in path.replace("\\", "/") or same(resolve(path, cwd), target) for path in found)


def body(args: list[str], cwd: str, command: str, texts: dict[str, str]) -> str:
    if text := flag_value(args, TEXT_FLAGS):
        return texts.get(text) or ("" if UNKNOWN.search(text) else text.replace("\\`", "`"))
    file = flag_value(args, FILE_FLAGS)
    if file == "-":
        return next((texts[arg] for arg in args if arg in texts), "")
    uses = mentions(file, cwd, command) if file else 0
    if uses == 2 and (made := re.search(rf"""(?<!>)> ?["']?{re.escape(file)}["']? (heredoc:\d+)""", command)):
        return texts.get(made[1], "")
    if uses != 1:
        return ""
    try:
        return Path(resolve(file, cwd)).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return ""


def problems(text: str, cwd: str) -> list[str]:
    cfg = for_path(resolve(".", cwd))
    args = prose.doc_args(cfg) if enabled(cfg, "prose") else []
    parts = [(start, part) for start, _, part in prose.sections(text) if part.strip()] if args else []
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(lambda part: prose.score(part[1], args, cwd, LIMIT), parts))
    return [f"From line {start}:{prose.fixes(result, 'All of it')}"
            for (start, _), result in zip(parts, results) if result.get("passed") is False]


def check(event: Event) -> Decision:
    if "gh" not in event.command or not re.search(r"\spr\s", event.command):
        return Decision()
    command, texts = marked(event.command)
    command = shell.expanded(command)
    found = [line for args, cwd in pr_commands(command, event.cwd)
             if (text := body(args, cwd, command, texts)) for line in problems(text, cwd)]
    if not found:
        return Decision()
    return Decision("deny", "agent-guard: strata found PR text that is hard to read. Fix the text, then run the command again.\n"
                    + "\n".join(found), fix=True)
