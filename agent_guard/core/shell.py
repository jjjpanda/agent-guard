import itertools
import os
import re
import shlex

from .. import scanners
from . import seed
from .config import PLACEMENT, enabled, for_path, matches, misplaced, resolve, sealed_below
from .event import Decision
from .rules import protected

WRITERS = {"set-content", "add-content", "out-file", "tee-object", "tee", "sc", "ac", "new-item", "copy-item", "move-item",
           "rename-item", "remove-item", "cp", "mv", "rm", "rmdir", "del", "erase", "copy", "move", "ren", "touch", "ni",
           "cpi", "mi", "rni", "ri", "truncate", "patch", "install", "rsync", "ln"}
DOTNET_WRITER = re.compile(r"\b(?:writealltext|appendalltext|writealllines|appendalllines|writeallbytes)\b", re.I)
IN_PLACE = {"sed": re.compile(r"^(?:-[A-Za-z]*i|--in-place)"), "perl": re.compile(r"^-[A-Za-z]*i")}
REDIRECT = re.compile(r"\"[^\"]*\"|'[^']*'|(?:\d?<>|(?<![-=<])\d?>(?:[>|]|&(?!\s*(?:\d+|-)(?:[\s;|&<>()`]|$)))?)\s*"
                      r"(\"[^\"]+\"|'[^']+'|[^\s;|&<>()]+)")
NULL_TARGETS = {"/dev/null", "nul", "$null"}
GIT_MUTATORS = {"mv", "rm", "checkout", "restore", "apply", "reset"}
CHDIR = {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}
TOKEN = re.compile(r'"([^"]+)"|\'([^\']+)\'|([^\s"\'<>|;&(),]+)')
SEGMENTS = re.compile(r";|&&|\|\||\n")
PIPE = re.compile(r"\|")
VARIABLE = re.compile(r"\$\{?([A-Za-z_]\w*)\}?")
ASSIGNED = re.compile(r"^\s*(?:export\s+|set\s+|\$)?([A-Za-z_]\w*)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s;|&]*)\s*$", re.I)
DECLARERS = {"export", "declare", "local", "readonly", "typeset"}
REDIRECT_WORD = re.compile(r"^\d?>")
DQUOTE_BAD = set("$`\r\n")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC = re.compile(r"<<-?\s*[\\'\"]?[A-Za-z_]")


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


def escaped(command: str, i: int) -> bool:
    j = i
    while j > 0 and command[j - 1] == "\\":
        j -= 1
    return (i - j) % 2 == 1


def comment_end(command: str, start: int) -> int:
    ends = [command.find("\n", start), command.find("#>", start)]
    return min([e + 2 * (command[e] == "#") for e in ends if e >= 0] or [len(command)])


def masked(command: str) -> str | None:
    if HEREDOC.search(command):
        return None
    out, i, depth = [], 0, 0
    while i < len(command):
        if command.startswith("${", i) and not escaped(command, i):
            depth += 1
            out.append("${")
            i += 2
        elif command[i] == "}" and depth:
            depth -= 1
            out.append("}")
            i += 1
        elif command[i] == "#" and not depth and (i == 0 or (command[i - 1] in " \t\n;&|("
                                                    and not escaped(command, i - 1))):
            end = comment_end(command, i)
            out.append("x" * (end - i))
            i = end
        elif command[i] in "'\"":
            end = quote_end(command, i)
            if end is None:
                return None
            out.append(command[i] + "x" * (end - i - 1) + command[end])
            i = end + 1
        else:
            out.append(command[i])
            i += 1
    return "".join(out)


def split_outside(pattern: re.Pattern, text: str) -> list[str]:
    mask = masked(text)
    if mask is None:
        return pattern.split(text)
    cuts = [0] + [p for m in pattern.finditer(mask) for p in (m.start(), m.end())] + [len(text)]
    return [text[cuts[i]:cuts[i + 1]] for i in range(0, len(cuts), 2)]


def pipes(segment: str) -> list[str]:
    return split_outside(PIPE, segment)


def tokens(text: str) -> list[str]:
    return [next(g for g in groups if g) for groups in TOKEN.findall(text)]


def lex_words(text: str) -> list[str] | None:
    lex = shlex.shlex(text, posix=True, punctuation_chars="()")
    lex.whitespace_split, lex.commenters, lex.escape = True, "", "\\" if '\\"' in text or "\\'" in text else ""
    try:
        return list(lex)
    except ValueError:
        return None


def command(stage: str) -> tuple[str, list[str]]:
    words = tokens(stage)
    while words and ASSIGNMENT.match(words[0]):
        words.pop(0)
    if not words:
        return "", []
    return os.path.basename(words[0]).lower().removesuffix(".exe"), words[1:]


def operands(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def candidates(args: list[str]) -> list[str]:
    found = []
    for arg in args:
        if not arg.startswith("-"):
            found.append(arg)
        elif "=" in arg:
            found.append(arg.split("=", 1)[1])
        elif not arg.startswith("--"):
            found += [arg[k:] for k in range(2, len(arg))]
    return found


def dd_targets(stage: str) -> list[str]:
    return [w[3:] for w in lex_words(stage) or tokens(stage) if w.startswith("of=")]


def write_targets(stage: str) -> list[str]:
    name, args = command(stage)
    if name == "dd":
        return dd_targets(stage)
    if name in WRITERS or DOTNET_WRITER.search(stage) or (name in IN_PLACE and any(IN_PLACE[name].match(a) for a in args)):
        return candidates(args)
    if name == "git" and args[:1] and args[0].lower() in GIT_MUTATORS:
        return candidates(args[1:])
    return []


def is_code(path: str) -> bool:
    return scanners.scanner(path)


def git_help(stage: str) -> bool:
    name, args = command(stage)
    return name == "git" and ("--help" in args or any(a == "help" for a in args[:1]))


class Configs(dict):
    def of(self, path: str) -> dict:
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if directory not in self:
            self[directory] = for_path(path)
        return self[directory]


def write_set(segment: str, cwd: str) -> set[str]:
    targets = {resolve(t, cwd) for t in REDIRECT.findall(segment) if t and t.strip("\"'").lower() not in NULL_TARGETS}
    return targets | {resolve(t, cwd) for stage in pipes(segment) for t in write_targets(stage)}


def written_path(path: str, cfg: dict) -> Decision | None:
    if enabled(cfg, "firewall") and sealed_below(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} contains firewalled path(s); mutation blocked.")
    if enabled(cfg, "protected") and protected(path, cfg):
        return Decision("force_ask", f"agent-guard: shell write to protected file {path}; manual review required.")
    if is_code(path) and enabled(cfg, "shell_write"):
        return Decision("ask", f"agent-guard: shell write to {path} skips the edit and leak checks; use the edit tool.")
    return None


def touched(segment: str, cwd: str, targets: set[str], configs: Configs):
    for token in [*tokens(segment), *sorted(targets)]:
        path = resolve(token, cwd)
        if token.startswith("-") and path not in targets:
            continue
        cfg = configs.of(path)
        if enabled(cfg, "firewall") and matches(path, cfg["firewall"]):
            yield Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")
        elif path in targets and (decision := written_path(path, cfg)):
            yield decision


def files_in(folder: str, limit: int = 2000) -> list[str]:
    found = (os.path.relpath(os.path.join(top, name), folder) for top, _, names in os.walk(folder) for name in names)
    return list(itertools.islice(found, limit))


def landed(targets: set[str], configs: Configs) -> set[str]:
    folders = [t for t in targets if os.path.isdir(t)]
    found = {os.path.join(folder, os.path.basename(t)) for folder in folders for t in targets if t != folder}
    fresh = [t for t in targets if not os.path.exists(t)]
    moved = (src for src in folders if configs.of(src)["placement"])
    return found | {os.path.join(t, rel) for src in moved for rel in files_in(src) for t in fresh}


def placed(targets: set[str], configs: Configs):
    seeded = set()
    for path in sorted(targets | landed(targets, configs)):
        cfg = configs.of(path)
        if misplaced(path, cfg):
            yield Decision("ask", PLACEMENT.format(path=path))
        elif enabled(cfg, "seed_tests") and cfg["root"] not in seeded and (first := seed.check(path, cfg)).action != "allow":
            seeded.add(cfg["root"])
            yield first


def check_segment(segment: str, cwd: str):
    if enabled(for_path(cwd or "."), "git_help") and any(git_help(stage) for stage in pipes(segment)):
        yield Decision("deny", "agent-guard: git --help opens a browser on Windows; use `git <command> -h` instead.")
    targets, configs = write_set(segment, cwd), Configs()
    yield from touched(segment, cwd, targets, configs)
    yield from placed(targets, configs)


def expand(segment: str, values: dict[str, str]) -> str:
    return VARIABLE.sub(lambda m: values.get(m.group(1), m.group(0)), segment)


def assigned(segment: str) -> dict[str, str]:
    if found := ASSIGNED.match(segment):
        return {found.group(1): found.group(2).strip("\"'")}
    words = lex_words(segment) or tokens(segment)
    if words[:1] and words[0].lower() in DECLARERS:
        words = operands(words[1:])
    pairs = [w.split("=", 1) for w in words if ASSIGNMENT.match(w)]
    return dict(pairs) if words and len(pairs) == len(words) else {}


def expanded(command_line: str) -> str:
    mask = masked(command_line) or command_line
    cuts = [m.span() for m in SEGMENTS.finditer(mask)] + [(len(command_line), len(command_line))]
    values, out, last = {}, [], 0
    for start, end in cuts:
        segment = expand(command_line[last:start], values)
        values |= {k: v for k, v in assigned(segment).items() if not set(v) & set("'\"")}
        out.append(segment + command_line[start:end])
        last = end
    return "".join(out)


def joined_word(word: str) -> str:
    if not (found := REDIRECT_WORD.match(word)):
        return shlex.quote(word)
    rest = word[found.end():]
    return found.group() + (shlex.quote(rest) if rest else "")


def joined(words: list[str]) -> str:
    return " ".join(joined_word(w) for w in words)


def check(command_line: str, cwd: str):
    decisions = []
    for segment in split_outside(SEGMENTS, expanded(command_line or "")):
        decisions += check_segment(segment, cwd)
        name, args = command(segment)
        dirs = [a for a in operands(args) if a.lower() != "/d"]
        if name in CHDIR and dirs:
            cwd = resolve(dirs[-1], cwd)
    return decisions
