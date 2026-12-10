import os
import re
import shlex

from .. import scanners
from . import seed
from .config import PLACEMENT, enabled, for_path, matches, misplaced, resolve, sealed_below
from .event import Decision
from .rules import protected

WRITERS = {"set-content", "add-content", "out-file", "tee-object", "tee", "sc", "ac"}
TEE = {"tee", "tee-object"}
PATH_FLAGS = {"-path", "-filepath", "-literalpath", "-lp", "-pspath"}
VALUE_FLAGS = {"-value", "-inputobject", "-encoding", "-width", "-stream", "-filter", "-include", "-exclude"}
DOTNET_WRITER = re.compile(r"\b(?:writealltext|appendalltext|writealllines|appendalllines|writeallbytes)\b", re.I)
IN_PLACE = {"sed": re.compile(r"^(?:-[A-Za-z]*i|--in-place)"), "perl": re.compile(r"^-[A-Za-z]*i")}
SCRIPT_FLAG = re.compile(r"^(?:--expression|--file|-[A-Za-z]*[eEf])")
REDIRECT = re.compile(r"\"[^\"]*\"|'[^']*'|(?:\d?<>|(?<![-=<])\d?>(?:[>|]|&(?!\s*(?:\d+|-)(?:[\s;|&<>()`]|$)))?)\s*"
                      r"(\"[^\"]+\"|'[^']+'|[^\s;|&<>()]+)")
NULL_TARGETS = {"/dev/null", "nul", "$null"}
MUTATORS = {"new-item", "copy-item", "move-item", "rename-item", "remove-item", "cp", "mv", "rm", "rmdir", "del", "erase",
            "copy", "move", "ren", "touch", "ni", "cpi", "mi", "rni", "ri", "truncate", "patch"}
COPIERS = {"cp", "copy", "copy-item", "cpi", "install", "rsync", "ln"}
COPY_FLAGS = {"install": {"-m", "-o", "-g"}, "rsync": {"-e", "-f"}}
COPY_LONG = {"--mode", "--owner", "--group", "--suffix", "--exclude", "--include", "--filter", "--rsh",
             "--exclude-from", "--include-from", "--files-from"}
TARGET_T = {"cp", "install", "ln"}
SHORT_VALUE = {"install": "mogS"}
MOVERS = {"mv", "move", "move-item", "mi", "ren", "rename-item", "rni"}
CREATORS = {"new-item", "ni", "touch"}
RENAMERS = {"ren", "rename-item", "rni"}
NEW_ITEM_FLAGS = PATH_FLAGS | {"-name", "-itemtype", "-type", "-value"}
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
LISTING = {"ls", "dir", "gci", "get-childitem", "test-path", "wc", "measure", "measure-object"}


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


def positional(args: list[str], skip: set[str]) -> list[str]:
    return [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1].lower() not in skip)]


def short_target(name: str, flag: str) -> str | None:
    if name not in TARGET_T or flag.startswith("--") or not flag.startswith("-"):
        return None
    for i, letter in enumerate(flag[1:], 1):
        if letter == "t":
            return flag[i + 1:]
        if letter in SHORT_VALUE.get(name, "S"):
            return None
    return None


def targets_dir(name: str, flag: str) -> bool:
    return flag.lower() == "-destination" or flag == "--target-directory" or short_target(name, flag) == ""


def copy_paths(name: str, args: list[str]) -> tuple[list[str], str | None]:
    files, target, skip = [], None, COPY_FLAGS.get(name, set()) | COPY_LONG
    for i, arg in enumerate(args):
        prev = args[i - 1] if i else ""
        if targets_dir(name, prev):
            target = arg
        elif arg.startswith("--target-directory="):
            target = arg.split("=", 1)[1]
        elif short_target(name, arg):
            target = short_target(name, arg)
        elif not arg.startswith("-") and prev.lower() not in VALUE_FLAGS and prev not in skip:
            files.append(arg)
    if target is not None:
        return files, target
    return files[:-1], files[-1] if files else None


def dd_targets(stage: str) -> list[str]:
    return [w[3:] for w in lex_words(stage) or tokens(stage) if w.startswith("of=")]


def write_targets(stage: str) -> list[str]:
    name, args = command(stage)
    if name == "dd":
        return dd_targets(stage)
    return named_targets(name, args, stage)


def edited_in_place(args: list[str]) -> list[str]:
    files, skip, scripted = [], False, False
    for arg in args:
        if skip:
            skip = False
        elif found := SCRIPT_FLAG.match(arg):
            skip, scripted = found.end() == len(arg), True
        elif not arg.startswith("-"):
            files.append(arg)
    return files if scripted else files[1:]


def named_targets(name: str, args: list[str], stage: str) -> list[str]:
    if name in COPIERS:
        return [t for t in copy_paths(name, args)[1:] if t is not None]
    if name in WRITERS or name in MUTATORS or DOTNET_WRITER.search(stage):
        return args
    if name in IN_PLACE and any(IN_PLACE[name].match(a) for a in args):
        return edited_in_place(args)
    if name == "git" and args[:1] and args[0].lower() in GIT_MUTATORS:
        return args[1:]
    return []


def destination(sources: list[str], target: str, cwd: str) -> list[str]:
    path = resolve(target, cwd)
    found = []
    for source in sources:
        top = os.path.join(path, os.path.basename(source)) if os.path.isdir(path) else path
        found.append(top)
        source = resolve(source, cwd)
        for folder, _, names in os.walk(source) if os.path.isdir(source) else ():
            found += [os.path.join(top, os.path.relpath(os.path.join(folder, n), source)) for n in names]
    return found or [path]


def moved(name: str, args: list[str]) -> tuple[str, list[str]]:
    if name == "git" and args[:1] and args[0].lower() == "mv":
        return "mv", args[1:]
    return name, args


def renamed(files: list[str], cwd: str) -> list[str]:
    return [os.path.join(os.path.dirname(resolve(files[0], cwd)), files[-1])] if len(files) > 1 else []


def new_item(args: list[str], leaf: str, cwd: str) -> list[str]:
    folder = flag_value(args, PATH_FLAGS) or next(iter(positional(args, NEW_ITEM_FLAGS)), ".")
    return [resolve(os.path.join(folder, leaf), cwd)]


def copied(name: str, args: list[str], cwd: str) -> list[str]:
    sources, target = copy_paths(name, args)
    return destination(sources, target, cwd) if sources and target is not None else []


def written(name: str, args: list[str], stage: str) -> list[str]:
    files = operands(args)
    if name == "dd":
        return dd_targets(stage)
    if name in IN_PLACE and any(IN_PLACE[name].match(a) for a in args):
        return edited_in_place(args)
    if name in WRITERS and name not in TEE:
        return path_argument(args)
    if name in WRITERS or name in CREATORS or DOTNET_WRITER.search(stage):
        return files
    return []


def created(stage: str, cwd: str) -> list[str]:
    name, args = moved(*command(stage))
    if name in RENAMERS:
        return renamed(operands(args), cwd)
    if name in {"new-item", "ni"} and (leaf := flag_value(args, {"-name"})) is not None:
        return new_item(args, leaf, cwd)
    if name in COPIERS or name in MOVERS:
        return copied(name, args, cwd)
    return [resolve(a, cwd) for a in written(name, args, stage)]


def flag_value(args: list[str], flags: set[str]) -> str | None:
    return next((value for flag, value in zip(args, args[1:]) if flag.lower() in flags), None)


def path_argument(args: list[str]) -> list[str]:
    found = flag_value(args, PATH_FLAGS)
    return [found] if found is not None else positional(args, VALUE_FLAGS)[:1]


def listing_only(segment: str) -> bool:
    return all(command(stage)[0] in LISTING for stage in pipes(segment))


def is_code(path: str) -> bool:
    return scanners.scanner(path) is not None


def git_help(stage: str) -> bool:
    name, args = command(stage)
    return name == "git" and ("--help" in args or any(a == "help" for a in args[:1]))


class Configs(dict):
    def of(self, path: str) -> dict:
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if directory not in self:
            self[directory] = for_path(path)
        return self[directory]


def write_sets(segment: str, cwd: str) -> tuple[set[str], set[str]]:
    targets = {resolve(t, cwd) for t in REDIRECT.findall(segment) if t and t.strip("\"'").lower() not in NULL_TARGETS}
    creates = set(targets)
    for stage in pipes(segment):
        targets |= {resolve(t, cwd) for t in write_targets(stage)}
        creates |= set(created(stage, cwd))
    return targets, creates


def firewalled(path: str, segment: str, targets: set[str]) -> Decision:
    if listing_only(segment) and not targets:
        return Decision("ask", f"agent-guard: shell listing of firewalled path {path}; confirm it only lists.")
    return Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")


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
            yield firewalled(path, segment, targets)
        elif path in targets and (decision := written_path(path, cfg)):
            yield decision


def new_test(path: str, cfg: dict, seeded: set) -> bool:
    return (enabled(cfg, "seed_tests") and cfg["root"] not in seeded and not os.path.exists(path)
            and bool(seed.TEST_FILE.search(path.replace("\\", "/"))))


def placed(creates: set[str], configs: Configs):
    seeded = set()
    for path in creates:
        cfg = configs.of(path)
        if misplaced(path, cfg):
            yield Decision("deny", PLACEMENT.format(path=path))
        elif new_test(path, cfg, seeded):
            seeded.add(cfg["root"])
            if (costly := seed.check(path, cfg)).action != "allow":
                yield costly


def check_segment(segment: str, cwd: str):
    if enabled(for_path(cwd or "."), "git_help") and any(git_help(stage) for stage in pipes(segment)):
        yield Decision("deny", "agent-guard: git --help opens a browser on Windows; use `git <command> -h` instead.")
    targets, creates = write_sets(segment, cwd)
    configs = Configs()
    yield from touched(segment, cwd, targets, configs)
    yield from placed(creates, configs)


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
