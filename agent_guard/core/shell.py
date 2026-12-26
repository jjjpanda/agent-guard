import os
import re
import shlex
from itertools import islice

from .config import (
    GLOB,
    enabled,
    for_path,
    matches,
    repo_root,
    resolve,
    sealed_below,
    spellings,
)
from .event import Decision
from .rules import private, protected

MOVES = {"mv", "move", "move-item", "mi"}
TARGET_DIRECTORY = {"cp", "mv", "install", "ln"}
COPIES = {"cp", "copy", "copy-item", "cpi"}
TRANSFERS = MOVES | COPIES | {"install", "rsync", "ln"}
WRITERS = TRANSFERS | {"set-content", "add-content", "out-file", "tee-object", "tee", "sc", "ac", "new-item",
                       "rename-item", "remove-item", "rm", "rmdir", "del", "erase", "ren", "touch", "ni",
                       "rni", "ri", "truncate", "patch"}
COPY_LIMIT = 128
DOTNET_WRITER = re.compile(r"\b(?:writealltext|appendalltext|writealllines|appendalllines|writeallbytes)\b", re.I)
IN_PLACE = {"sed": re.compile(r"^(?:-[A-Za-z]*i|--in-place)"), "perl": re.compile(r"^-[A-Za-z]*i")}
FD_REDIRECT = r"[<>]&\s*(?:\d+|-)(?=[\s;|&<>()`]|$)"
FILE_REDIRECT = r"(?:<>|(?<!<)>[>|&]?)"
INPUT_REDIRECT = r"(?<![-<])<(?![<&(])\s*(?:\"[^\"]+\"|'[^']+'|[^\s;|&<>()]+)"
QUOTED = r"\"(?:\\.|[^\"\\])*\"|'[^']*'|\\[\"'\\]"
REDIRECT = re.compile(rf"{QUOTED}|(?:(?<!\S)\d+)?"
                      rf"(?:{FD_REDIRECT}|{FILE_REDIRECT}\s*(\"[^\"]+\"|'[^']+'|[^\s;|&<>()]+))", re.S)
ANY_REDIRECT = re.compile(rf"{QUOTED}|(?:(?<!\S)\d+)?"
                          rf"(?:{FD_REDIRECT}|{FILE_REDIRECT}\s*(?:\"[^\"]+\"|'[^']+'|[^\s;|&<>()]+)|{INPUT_REDIRECT})", re.S)
PS_ARROW = re.compile(r"(?<!\S)([\w.:\\/]*[-=])>(?![>&|])")
NULL_TARGETS = {"/dev/null", "nul", "$null"}
NO_ATTACHED = {"rm", "rmdir", "del", "erase", "copy", "copy-item", "cpi", "move", "move-item", "mi"}
PS_SWITCHES = {"-force", "-recurse", "-passthru", "-whatif", "-confirm"}
GIT_MUTATORS = {"mv", "rm", "checkout", "restore", "apply", "reset"}
GIT_VALUE_OPTS = {"-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--attr-source"}
PS_PATH_FLAGS = {"-path", "-filepath", "-literalpath", "-lp", "-pspath"}
PS_VALUE_FLAGS = {"-value", "-inputobject", "-encoding", "-width", "-stream", "-filter", "-include", "-exclude",
                  "-delimiter", "-separator", "-credential", "-itemtype", "-type", "-newname", "-name", "-variable"}
PS_CONTENT = {"set-content", "add-content", "out-file", "tee-object", "sc", "ac"}
PS_CREATORS = {"new-item", "ni"}
PS_RENAMERS = {"rename-item", "rni", "ren"}
PS_REMOVERS = {"remove-item", "ri"}
PS_WRITERS = PS_CREATORS | PS_RENAMERS | PS_CONTENT | PS_REMOVERS
CHDIR = {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}
TOKEN = re.compile(r'"([^"]+)"|\'([^\']+)\'|([^\s"\'<>|;&(),]+)')
SEGMENTS = re.compile(r";|&&|\|\||[\r\n]")
PIPE = re.compile(r"\|")
VARIABLE = re.compile(r"\$\{?([A-Za-z_]\w*)\}?")
ASSIGNED = re.compile(r"^\s*(?:export\s+|set\s+|\$)?([A-Za-z_]\w*)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s;|&]*)\s*$", re.I)
DECLARERS = {"export", "declare", "local", "readonly", "typeset"}
DQUOTE_BAD = set("$`\r\n")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC = re.compile(r"<<-?\s*[\\'\"]?[A-Za-z_]")
HEREDOC_BODY = re.compile(r"(?<!<)<<-?[ \t]*['\"\\]?([A-Za-z_][\w.-]*)['\"]?([^\n]*)\n(?:.*?\n)??[ \t]*\1[ \t]*\r?(?=\n|$)", re.DOTALL)
DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
REMOTE = re.compile(r"^(?!file:)[a-z][a-z0-9+.-]+://", re.I)
UPLOAD = re.compile(r"(?:-[A-Za-z]|[\w.-]+=)?@+(?=.)")


def operand_names(token: str) -> tuple[list[str], str]:
    if token.startswith("-") and (":" in token or "=" in token):
        flag, value = ps_split_flag(token)
        token = value if "@" not in flag else token
    if found := UPLOAD.match(token):
        names, tail = operand_names(token[found.end():])
        return [token, *names], tail
    if token.startswith("-") or not token or REMOTE.match(token):
        return [], ""
    drive = 2 if DRIVE_PATH.match(token) else 0
    head, _, tail = token[drive:].partition(":")
    if os.name == "nt" and tail.startswith("//"):
        tail = ""
    return list(dict.fromkeys([token, token[:drive] + head if head else token])), tail


def operand_paths(token: str, here: str) -> list[str]:
    names, tail = operand_names(token)
    root = repo_root(resolve(".", here))
    pairs = [(name, here) for name in (*names, tail) if name]
    pairs += [(tail, str(root))] if tail and root is not None else []
    return [path for name, base in pairs for path in spellings(name, base)]


def quote_end(command: str, start: int, split: bool = False) -> int | None:
    slashed = escaped(command, start) if split else command[start - 1 : start] == "\\"
    if slashed or command[max(start - 1, 0) : start + 1] == "$'":
        return None
    end = command.find(command[start], start + 1)
    while split and command[start] == '"' and end >= 0 and escaped(command, end):
        end = command.find('"', end + 1)
    if end < 0:
        return None
    inner = command[start + 1 : end]
    if command[start] == '"' and (any(ch in DQUOTE_BAD - set("\r\n" * split) for ch in inner)
                                or not split and inner.endswith("\\")):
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


def masked(command: str, split: bool = False) -> str | None:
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
            end = quote_end(command, i, split)
            if end is None:
                return None
            out.append(command[i] + "x" * (end - i - 1) + command[end])
            i = end + 1
        else:
            out.append(command[i])
            i += 1
    return "".join(out)


def wildcard(command: str) -> bool:
    return bool(GLOB.search(masked(command) or command))


def without_arrows(text: str) -> str:
    """Ready a PowerShell command: drop arrow marks, and keep a backslash from escaping a quote."""
    text = re.sub(r'(\\+)(?=")', r"\1\1", text)
    mask = masked(text) or ""
    arrows = {m.end() - 1 for m in PS_ARROW.finditer(mask)}
    return "".join(ch for i, ch in enumerate(text) if i not in arrows)


def split_outside(pattern: re.Pattern, text: str) -> list[str]:
    mask = masked(text, split=True)
    if mask is None:
        return pattern.split(text)
    cuts = [0] + [p for m in pattern.finditer(mask) for p in (m.start(), m.end())] + [len(text)]
    return [text[cuts[i]:cuts[i + 1]] for i in range(0, len(cuts), 2)]


def pipes(segment: str) -> list[str]:
    return split_outside(PIPE, segment)


def tokens(text: str) -> list[str]:
    return [next(g for g in groups if g) for groups in TOKEN.findall(text)]


def lex_words(text: str, marks: str = "()") -> list[str] | None:
    lex = shlex.shlex(text, posix=True, punctuation_chars=marks)
    lex.whitespace = "".join(ch for ch in lex.whitespace if ch not in marks)
    lex.whitespace_split, lex.commenters, lex.escape = True, "", "\\" if '\\"' in text or "\\'" in text else ""
    try:
        return list(lex)
    except ValueError:
        return None


def command(stage: str) -> tuple[str, list[str]]:
    return named(tokens(stage))


def named(words: list[str]) -> tuple[str, list[str]]:
    while words and ASSIGNMENT.match(words[0]):
        words.pop(0)
    if not words:
        return "", []
    return os.path.basename(words[0]).lower().removesuffix(".exe"), words[1:]


def operands(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def candidates(args: list[str], attached: bool = True) -> list[str]:
    found = []
    for arg in args:
        if not arg.startswith("-"):
            found.append(arg)
        elif "=" in arg:
            found.append(arg.split("=", 1)[1])
        elif attached and not arg.startswith("--") and arg.lower() not in PS_SWITCHES:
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


def git_opt(args: list[str], i: int, short: str, long: str) -> tuple[str | None, int]:
    arg = args[i]
    if arg in (short, long) and i + 1 < len(args):
        return args[i + 1], i + 2
    if short and arg.startswith(short) and len(arg) > len(short):
        return arg[len(short):], i + 1
    if long and arg.startswith(f"{long}="):
        return arg.split("=", 1)[1], i + 1
    return None, i


def git_invocation(args: list[str], cwd: str) -> tuple[str, list[str], str]:
    base, work_tree, i = cwd, "", 0
    while i < len(args) and args[i] != "--":
        val, nxt = git_opt(args, i, "-C", "")
        if val is not None:
            base, i = resolve(val, base), nxt
            continue
        val, nxt = git_opt(args, i, "", "--work-tree")
        if val is not None:
            work_tree, i = resolve(val, base), nxt
            continue
        if not args[i].startswith("-"):
            return args[i].lower(), args[i + 1:], work_tree or base
        i += 2 if args[i] in GIT_VALUE_OPTS and i + 1 < len(args) else 1
    sub = args[i + 1:] if i < len(args) else []
    return (sub[0].lower(), sub[1:], work_tree or base) if sub else ("", [], work_tree or base)


def ps_split_flag(arg: str) -> tuple[str, str]:
    for i, ch in enumerate(arg):
        if ch in ":=":
            return arg[:i].lower(), arg[i + 1:]
    return arg.lower(), ""


def ps_flag_values(args: list[str], flags: set[str]) -> list[str]:
    values, i = [], 0
    while i < len(args):
        flag, val = ps_split_flag(args[i])
        i += 1
        if flag not in flags:
            continue
        if val:
            values.extend(p for p in val.split(",") if p)
        elif i < len(args) and not args[i].startswith("-"):
            values.extend(p for p in args[i].split(",") if p)
            i += 1
    return values


def ps_positional(args: list[str], skip_flags: set[str] = PS_PATH_FLAGS | PS_VALUE_FLAGS) -> list[str]:
    pos, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("-"):
            has_val = (arg in skip_flags or arg.lower() in skip_flags) and i + 1 < len(args)
            i += 2 if has_val and not args[i + 1].startswith("-") else 1
        else:
            pos.append(arg)
            i += 1
    return pos


def new_item_targets(args: list[str], cwd: str) -> list[str]:
    paths = ps_flag_values(args, PS_PATH_FLAGS) + ps_positional(args)
    names = ps_flag_values(args, {"-name"})
    if names:
        return [resolve(os.path.join(folder, leaf), cwd) for folder in paths or ["."] for leaf in names]
    return paths


def rename_targets(args: list[str], cwd: str) -> list[str]:
    sources = ps_flag_values(args, PS_PATH_FLAGS)
    new_names = ps_flag_values(args, {"-newname"})
    pos = ps_positional(args)
    if not sources and pos:
        sources, pos = [pos[0]], pos[1:]
    if not new_names and pos:
        new_names = [pos[-1]]
    targets = []
    for s in sources:
        src = resolve(s, cwd)
        targets.append(src)
        for new_name in new_names:
            targets.append(resolve(os.path.join(os.path.dirname(src), new_name), cwd))
    return targets


def ps_writer_targets(name: str, args: list[str], cwd: str) -> list[str]:
    if name in PS_CREATORS:
        return new_item_targets(args, cwd)
    if name in PS_RENAMERS:
        return rename_targets(args, cwd)
    if name in PS_CONTENT:
        return ps_flag_values(args, PS_PATH_FLAGS) or ps_positional(args)[:1]
    if name in PS_REMOVERS:
        return ps_flag_values(args, PS_PATH_FLAGS) + ps_positional(args)
    return []


def git_write_targets(args: list[str], cwd: str) -> list[str]:
    sub, rest, base = git_invocation(args, cwd)
    if sub not in GIT_MUTATORS or "--check" in rest or (sub == "reset" and "--soft" in rest):
        return []
    return [resolve(t, base) for t in candidates(rest)] or [base]


def ps_or_writer_targets(name: str, args: list[str], stage: str, cwd: str) -> list[str]:
    if name in PS_WRITERS:
        return ps_writer_targets(name, args, cwd) + ps_positional(args)
    if DOTNET_WRITER.search(stage):
        return candidates(args)
    if name in WRITERS:
        return candidates(args, name not in NO_ATTACHED)
    return git_write_targets(args, cwd) if name == "git" else []


def copy_targets(name: str, args: list[str], cwd: str) -> list[str]:
    sources, dest, _ = destinations(name, args)
    only_read = {s for s in sources if len(sources) == 1 and s != dest and os.path.isfile(resolve(s, cwd))}
    return [a for a in candidates(args, name not in NO_ATTACHED) if a not in only_read]


def write_targets(stage: str, cwd: str) -> list[str]:
    name, args = command(stage)
    if name == "dd":
        return dd_targets(stage)
    if name in COPIES:
        return copy_targets(name, args, cwd)
    if name in IN_PLACE and any(IN_PLACE[name].match(a) for a in args):
        return in_place_files(name, named([w for w in lex_words(stage) or tokens(stage) if w])[1])
    return ps_or_writer_targets(name, args, stage, cwd)


def git_help(stage: str) -> bool:
    name, args = command(stage)
    if name != "git":
        return False
    sub, _, _ = git_invocation(args, "")
    return sub == "help" or "--help" in args


class Configs(dict):
    def of(self, path: str) -> dict:
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if directory not in self:
            self[directory] = for_path(path)
        return self[directory]


def without_heredocs(command: str) -> str:
    return HEREDOC_BODY.sub(r"\2", command)


def without_redirects(segment: str) -> str:
    return REDIRECT.sub(lambda m: m[0] if m[0][0] in "\"'\\" else " ", segment)


def strip_redirects(segment: str) -> str:
    return ANY_REDIRECT.sub(lambda m: m[0] if m[0][0] in "\"'\\" else " ", segment)


def write_set(segment: str, cwd: str) -> set[str]:
    targets = {resolve(t, cwd) for t in REDIRECT.findall(segment) if t and t.strip("\"'").lower() not in NULL_TARGETS}
    stages = pipes(without_redirects(segment))
    return targets | {resolve(t, cwd) for stage in stages for t in write_targets(stage, cwd)}


def written_path(path: str, cfg: dict) -> Decision | None:
    if enabled(cfg, "firewall") and sealed_below(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} contains firewalled path(s); mutation blocked.")
    if enabled(cfg, "protected") and protected(path, cfg):
        return Decision("force_ask", f"agent-guard: shell write to protected file {path}; manual review required.")
    return None


def check_path(path: str, targets: set[str], configs: Configs) -> Decision | None:
    cfg = configs.of(path)
    if enabled(cfg, "firewall") and matches(path, cfg["firewall"]):
        return Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")
    if path in targets and (decision := written_path(path, cfg)):
        return decision
    decision = private(path, cfg)
    return decision if decision.action != "pass" else None


def based_tokens(segment: str, cwd: str):
    for stage in pipes(segment):
        name, args = command(stage)
        if name != "git" or args[:1] != ["-C"]:
            yield from ((token, cwd) for token in tokens(stage))
            continue
        yield from ((token, cwd) for m in ANY_REDIRECT.finditer(stage) if m[0][0] not in "\"'\\" for token in tokens(m[0]))
        args, here = command(strip_redirects(stage))[1], cwd
        while args[:1] == ["-C"] and len(args) > 1:
            yield args[1], here
            args, here = args[2:], resolve(args[1], here)
        yield from ((token, here) for token in args)


def touched(segment: str, cwd: str, targets: set[str], configs: Configs):
    paths = [p for token, here in based_tokens(segment, cwd) for p in operand_paths(token, here)]
    for path in dict.fromkeys([*paths, *sorted(targets)]):
        if decision := check_path(path, targets, configs):
            yield decision


def destinations(name: str, args: list[str]) -> tuple[list[str], str, bool]:
    for i, arg in enumerate(args):
        if arg == "--":
            break
        if arg.lower() == "-destination" and i + 1 < len(args):
            return ps_positional(args[:i] + args[i + 2:], PS_VALUE_FLAGS), args[i + 1], False
        if name not in TARGET_DIRECTORY or arg.lower() in ("-path", "-literalpath"):
            continue
        if arg == "--target-directory" or re.fullmatch(r"-[a-zA-Z]*t", arg):
            if i + 1 < len(args):
                return operands(args[:i] + args[i + 2:]), args[i + 1], True
        elif match := re.fullmatch(r"(?:-[a-zA-Z]*?t|--target-directory=)(.+)", arg):
            return operands(args), match[1], True
    paths = ps_positional(args, PS_VALUE_FLAGS)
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


def landed(segment: str, cwd: str):
    pending = []
    for stage in pipes(without_redirects(segment)):
        for source, dest in transfer(*command(stage), cwd):
            yield dest
            if os.path.isdir(source):
                pending.append((source, dest))
    while pending:
        source, dest = pending.pop()
        with os.scandir(source) as entries:
            for entry in entries:
                path = resolve(entry.name, dest)
                if entry.is_dir(follow_symlinks=False):
                    pending.append((entry.path, path))
                yield path


def check_segment(segment: str, cwd: str):
    if enabled(for_path(cwd or "."), "git_help") and any(git_help(stage) for stage in pipes(segment)):
        yield Decision("deny", "agent-guard: git --help opens a browser on Windows; use `git <command> -h` instead.",
                       fix=True)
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
    yield from touched("", cwd, set(paths) - targets, configs)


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
