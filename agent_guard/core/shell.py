import glob
import os
import re
import shlex
from itertools import islice

from . import seed
from .config import GLOB, enabled, for_path, matches, plain, resolve, sealed_below, sealed_under
from .event import Decision
from .rules import protected

MOVES = {"mv", "move", "move-item", "mi"}
TARGET_DIRECTORY = {"cp", "mv", "install", "ln"}
TRANSFERS = MOVES | {"cp", "copy", "copy-item", "cpi", "install", "rsync", "ln"}
WRITERS = TRANSFERS | {"set-content", "add-content", "out-file", "tee-object", "tee", "sc", "ac", "new-item",
                       "rename-item", "remove-item", "rm", "rmdir", "del", "erase", "ren", "touch", "ni",
                       "rni", "ri", "truncate", "patch"}
COPY_LIMIT = 128
RECURSIVE_COPY = re.compile(r"^(?:-[a-z]*[ra]|--[ra])", re.I)
GLOB_LIMIT = 2000
DOTNET_WRITER = re.compile(r"\b(?:writealltext|appendalltext|writealllines|appendalllines|writeallbytes)\b", re.I)
IN_PLACE = {"sed": re.compile(r"^(?:-[A-Za-z]*i|--in-place)"), "perl": re.compile(r"^-[A-Za-z]*i")}
FD_REDIRECT = r"[<>]&\s*(?:\d+|-)(?=[\s;|&<>()`]|$)"
FILE_REDIRECT = r"(?:<>|(?<![-=<])>[>|&]?)"
REDIRECT = re.compile(r"\"[^\"]*\"|'[^']*'|(?:(?<!\S)\d+)?"
                      rf"(?:{FD_REDIRECT}|{FILE_REDIRECT}\s*(\"[^\"]+\"|'[^']+'|[^\s;|&<>()]+))")
NULL_TARGETS = {"/dev/null", "nul", "$null"}
GIT_MUTATORS = {"mv", "rm", "checkout", "restore", "apply", "reset"}
GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
CONFIG_READS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool", "--list", "-l", "-h"}
CONFIG_VALUES = {"-f", "--file", "--blob", "--type", "--default", "--comment", "--value", "--url"}
CONFIG_CHANGE = re.compile(r"^(?:-e|--(?:uns|rem|ren|rep|ad|ed)[a-z-]*)$")
EMPTY = re.compile(r"(?<!\S)(?:\"\"|'')(?!\S)")
PART = re.compile(r"""(?P<gap>[ \t\r]+)|(?P<mark>[();<>|&\n]+)|\\(?P<escape>.)|'(?P<single>[^']*)'"""
                  r"""|"(?P<double>(?:[^"\\]|\\.)*)"|(?P<bare>[^\s\\'"();<>|&]+|.)""", re.S)
CHAR_CLASS = re.compile(r"\[(?:[^\[\]]|\[([:.=])[^\]]+\1\])*\[([:.=])[^\]]+\2\](?:[^\[\]]|\[([:.=])[^\]]+\3\])*\]")
ANY_DEPTH = re.compile(r"(?:^|/)\*\*(?:/|$)")
GLOB_START = re.compile(r"[*?\[{]")
CHDIR = {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}
TOKEN = re.compile(r'"([^"]+)"|\'([^\']+)\'|([^\s"\'<>|;&(),]+)')
SEGMENTS = re.compile(r";|&&|\|\||\n")
PIPE = re.compile(r"\|")
VARIABLE = re.compile(r"\$\{?([A-Za-z_]\w*)\}?")
ASSIGNED = re.compile(r"^\s*(?:export\s+|set\s+|\$)?([A-Za-z_]\w*)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s;|&]*)\s*$", re.I)
DECLARERS = {"export", "declare", "local", "readonly", "typeset"}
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


def in_place_files(name: str, args: list[str]) -> list[str]:
    option = r"-[a-zA-Z]*[ef]" if name == "sed" else r"-[a-zA-Z]*[eE]"
    script = False
    words = iter(args)
    for arg in words:
        if arg == "--":
            break
        if not arg.startswith("-"):
            return [arg, *words] if script else list(words)
        if arg in ("--expression", "--file") or re.fullmatch(option, arg):
            next(words, None)
            script = True
        elif arg.startswith(("-e", "-f", "--expression=", "--file=")):
            script = True
    paths = list(words)
    return paths if script else paths[1:]


def write_targets(stage: str, cwd: str, after: bool) -> list[str]:
    name, args = command(stage)
    if name == "dd":
        return dd_targets(stage)
    if after and name in TRANSFERS:
        return transfer_edits(name, args, cwd)
    if name in IN_PLACE and any(IN_PLACE[name].match(a) for a in args):
        return in_place_files(name, args) if after else candidates(args)
    if name in WRITERS or DOTNET_WRITER.search(stage):
        return candidates(args)
    if name == "git" and args[:1] and args[0].lower() in GIT_MUTATORS:
        return ["."] if after else candidates(args[1:]) or ["."]
    return []


def git_help(stage: str) -> bool:
    name, args = command(stage)
    return name == "git" and ("--help" in args or any(a == "help" for a in args[:1]))


def git_config_write(stage: str) -> bool:
    name, args = command(EMPTY.sub("x", without_redirects(stage)))
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GIT_VALUES else 1
    if name != "git" or args[i:i + 1] != ["config"]:
        return False
    rest = args[i + 1:]
    kept = [a for a, before in zip(rest, ["", *rest]) if before not in CONFIG_VALUES]
    words = operands(kept)
    if any(CONFIG_CHANGE.match(a) for a in kept) or words == ["edit"]:
        return True
    return len(words) > 1 and not (set(kept) & CONFIG_READS or words[0] in ("get", "list"))


class Configs(dict):
    def of(self, path: str) -> dict:
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if directory not in self:
            self[directory] = for_path(path)
        return self[directory]


def fixed_part(pattern: str) -> str:
    found = GLOB_START.search(pattern)
    return pattern if found is None else os.path.dirname(pattern[:found.start()]) or "."


def spelled(text: str):
    raw = literal = pattern = ""
    wild = False
    for m in PART.finditer(text):
        kind, value = m.lastgroup, m[m.lastgroup]
        if kind in ("gap", "mark"):
            if raw:
                yield raw, literal, pattern if wild else ""
            yield m[0], None, ""
            raw, literal, pattern, wild = "", "", "", False
            continue
        if kind == "double":
            value = re.sub(r'\\(["\\$`])', r"\1", value)
        raw, literal = raw + m[0], literal + value
        pattern += value if kind == "bare" else glob.escape(value)
        wild = wild or (kind == "bare" and GLOB.search(value) is not None)
    if raw:
        yield raw, literal, pattern if wild else ""


def guarded(path: str, configs: "Configs") -> bool:
    cfg = configs.of(path)
    sealed = enabled(cfg, "firewall") and (matches(path, cfg["firewall"]) or sealed_below(path, cfg["firewall"]))
    return bool(sealed) or (enabled(cfg, "protected") and protected(path, cfg))


def found_by(pattern: str, cwd: str, limit: int) -> list[str]:
    pattern = CHAR_CLASS.sub("?", plain(pattern)).replace("[^", "[!")
    return list(islice(glob.iglob(pattern, root_dir=cwd or None), limit))


def globbed(pattern: str, cwd: str, copies: bool) -> list[str]:
    hits, configs = found_by(pattern, cwd, GLOB_LIMIT), Configs()
    risky = dict.fromkeys(hit for hit in hits if guarded(resolve(hit, cwd), configs))
    return [*risky, *[hit for hit in hits if hit not in risky][:COPY_LIMIT + 1 if copies else 1]]


def respelled(text: str, cwd: str) -> str:
    parts = list(spelled(text))
    copies = any(literal and os.path.basename(literal).lower() in TRANSFERS for _, literal, _ in parts)
    out, first = [], True
    for raw, literal, pattern in parts:
        if literal is None:
            first = not set(raw) & set("<>") if raw.strip() else first
            out.append(raw)
            continue
        hits = globbed(pattern, cwd, copies) if pattern and not first else []
        out.append(shlex.join(hits) if hits else raw if literal == raw else shlex.quote(literal))
        first = False
    return "".join(out)


def respellings(text: str, cwd: str) -> list[str]:
    found = [text, respelled(text, cwd)]
    if os.name == "nt" and "\\" in text and GLOB.search(text):
        found.append(respelled(text.replace("\\", "/"), cwd))
    return list(dict.fromkeys(found))


def without_redirects(segment: str) -> str:
    return REDIRECT.sub(lambda m: m[0] if m[0][0] in "\"'" else " ", segment)


def write_set(segment: str, cwd: str, *, after: bool = False) -> set[str]:
    targets = {resolve(t, cwd) for t in REDIRECT.findall(segment) if t and t.strip("\"'").lower() not in NULL_TARGETS}
    stages = pipes(without_redirects(segment))
    return targets | {resolve(t, cwd) for stage in stages for t in write_targets(stage, cwd, after)}


def written_path(path: str, cfg: dict) -> Decision | None:
    if enabled(cfg, "firewall") and sealed_below(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} contains firewalled path(s); mutation blocked.")
    if enabled(cfg, "protected") and protected(path, cfg):
        return Decision("force_ask", f"agent-guard: shell write to protected file {path}; manual review required.")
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


def wide_globs(segment: str, cwd: str):
    for _, _, pattern in spelled(segment):
        if pattern and len(found_by(pattern, cwd, GLOB_LIMIT + 1)) > GLOB_LIMIT:
            yield Decision("ask", f"agent-guard: {pattern} matches over {GLOB_LIMIT} paths; confirm before running.")
        if ANY_DEPTH.search(pattern) and (sealed := sealed_under(resolve(fixed_part(pattern), cwd))):
            yield Decision("ask", f"agent-guard: {pattern} reaches {', '.join(sealed)}; confirm before running.")


def destinations(name: str, args: list[str]) -> tuple[list[str], str, bool]:
    for i, arg in enumerate(args):
        if arg == "--":
            break
        if arg.lower() == "-destination" and i + 1 < len(args):
            return operands(args[:i] + args[i + 2:]), args[i + 1], False
        if name not in TARGET_DIRECTORY or arg.lower() in ("-path", "-literalpath"):
            continue
        if arg == "--target-directory" or re.fullmatch(r"-[a-zA-Z]*t", arg):
            if i + 1 < len(args):
                return operands(args[:i] + args[i + 2:]), args[i + 1], True
        elif match := re.fullmatch(r"(?:-[a-zA-Z]*?t|--target-directory=)(.+)", arg):
            return operands(args), match[1], True
    paths = operands(args)
    return (paths[:-1], paths[-1], False) if len(paths) >= 2 else ([], "", False)


def transfer(name: str, args: list[str], cwd: str):
    if name not in TRANSFERS:
        return
    paths, dest, explicit = destinations(name, args)
    folder = resolve(dest, cwd)
    no_target = name in TARGET_DIRECTORY and ("-T" in args or "--no-target-directory" in args)
    nest = not no_target and (explicit or os.path.isdir(folder))
    for item in paths:
        source = resolve(item, cwd)
        contents = item.endswith(("/.", "\\.")) or (name == "rsync" and item.endswith("/"))
        path = resolve(os.path.basename(source), folder) if nest and not contents else folder
        yield source, path


def transfer_edits(name: str, args: list[str], cwd: str) -> list[str]:
    paths = []
    for source, dest in transfer(name, args, cwd):
        if name in MOVES:
            paths.append(source)
        paths.append(dest)
    return paths or operands(args)


def landed(segment: str, cwd: str):
    pending = []
    for stage in pipes(without_redirects(segment)):
        name, args = command(stage)
        flat = name in ("cp", "install") and not any(RECURSIVE_COPY.match(a) for a in args)
        for source, dest in transfer(name, args, cwd):
            yield dest
            if not flat and os.path.isdir(source):
                pending.append((source, dest))
    while pending:
        source, dest = pending.pop()
        with os.scandir(source) as entries:
            for entry in entries:
                path = resolve(entry.name, dest)
                if entry.is_dir(follow_symlinks=False):
                    pending.append((entry.path, path))
                yield path


def seeding(targets: set[str], configs: Configs):
    seeded = set()
    for path in sorted(targets):
        cfg = configs.of(path)
        if enabled(cfg, "seed_tests") and (first := seed.check(path, cfg, seeded)).action != "pass":
            yield first


def check_segment(segment: str, cwd: str):
    if enabled(for_path(cwd or "."), "git_help") and any(git_help(stage) for stage in pipes(segment)):
        yield Decision("deny", "agent-guard: git --help opens a browser on Windows; use `git <command> -h` instead.")
    if any(git_config_write(stage) for stage in pipes(segment)):
        yield Decision("force_ask", "agent-guard: git config can make git run commands; manual review required.")
    yield from wide_globs(segment, cwd)
    targets, configs = write_set(segment, cwd), Configs()
    for decision in touched(segment, cwd, targets, configs):
        yield decision
        if decision.action == "deny":
            return
    try:
        paths = list(islice(landed(segment, cwd), COPY_LIMIT + 1))
    except OSError:
        yield Decision("force_ask", "agent-guard: could not inspect all copy or move targets. Review them manually.")
        return
    if len(paths) > COPY_LIMIT:
        yield Decision("force_ask", f"agent-guard: copy or move exceeds {COPY_LIMIT} paths. Review the destination manually.")
    extra = set(paths) - targets
    yield from touched("", cwd, extra, configs)
    yield from seeding(targets | extra, configs)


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


def segments(command_line: str, cwd: str):
    for segment in split_outside(SEGMENTS, expanded(command_line or "")):
        yield segment, cwd
        name, args = command(without_redirects(segment))
        dirs = [a for a in operands(args) if a.lower() != "/d"]
        if name in CHDIR and dirs:
            cwd = resolve(dirs[-1], cwd)
