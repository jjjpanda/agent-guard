import os
import re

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
REDIRECT = re.compile(r"\"[^\"]*\"|'[^']*'|(?<![-=<])\d?>[>|]?(?!&)\s*(\"[^\"]+\"|'[^']+'|[^\s;|&<>()]+)")
NULL_TARGETS = {"/dev/null", "nul", "$null"}
MUTATORS = {"new-item", "copy-item", "move-item", "rename-item", "remove-item", "cp", "mv", "rm", "rmdir", "del", "erase",
            "copy", "move", "ren", "touch", "ni", "cpi", "mi", "rni", "ri"}
COPIERS = {"cp", "copy", "copy-item", "cpi"}
MOVERS = {"mv", "move", "move-item", "mi", "ren", "rename-item", "rni"}
CREATORS = {"new-item", "ni", "touch"}
RENAMERS = {"ren", "rename-item", "rni"}
NEW_ITEM_FLAGS = PATH_FLAGS | {"-name", "-itemtype", "-type", "-value"}
GIT_MUTATORS = {"mv", "rm", "checkout", "restore", "apply", "reset"}
CHDIR = {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}
TOKEN = re.compile(r'"([^"]+)"|\'([^\']+)\'|([^\s"\'<>|;&(),]+)')
SEGMENTS = re.compile(r";|&&|\|\||\n")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
LISTING = {"ls", "dir", "gci", "get-childitem", "test-path", "wc", "measure", "measure-object"}


def tokens(text: str) -> list[str]:
    return [next(g for g in groups if g) for groups in TOKEN.findall(text)]


def command(stage: str) -> tuple[str, list[str]]:
    words = tokens(stage)
    while words and ASSIGNMENT.match(words[0]):
        words.pop(0)
    if not words:
        return "", []
    return os.path.basename(words[0]).lower().removesuffix(".exe"), words[1:]


def operands(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def copy_paths(args: list[str]) -> tuple[list[str], str | None]:
    skip = VALUE_FLAGS | {"-destination"}
    files = [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1].lower() not in skip)]
    if (target := flag_value(args, {"-destination"})) is not None:
        return files, target
    return files[:-1], files[-1] if files else None


def write_targets(stage: str) -> list[str]:
    name, args = command(stage)
    if name in COPIERS:
        return [t for t in copy_paths(args)[1:] if t is not None]
    if name in WRITERS or name in MUTATORS or DOTNET_WRITER.search(stage):
        return args
    if name in IN_PLACE and any(IN_PLACE[name].match(a) for a in args):
        return args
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


def created(stage: str, cwd: str) -> list[str]:
    name, args = command(stage)
    files = operands(args)
    if name == "git" and args[:1] and args[0].lower() == "mv":
        name, args = "mv", args[1:]
        files = operands(args)
    if name in RENAMERS:
        return [os.path.join(os.path.dirname(resolve(files[0], cwd)), files[-1])] if len(files) > 1 else []
    if name in {"new-item", "ni"} and (leaf := flag_value(args, {"-name"})) is not None:
        folder = flag_value(args, PATH_FLAGS) or next(
            (a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1].lower() not in NEW_ITEM_FLAGS)), ".")
        return [resolve(os.path.join(folder, leaf), cwd)]
    if name in COPIERS or name in MOVERS:
        sources, target = copy_paths(args)
        return destination(sources, target, cwd) if sources and target is not None else []
    if name in IN_PLACE and any(IN_PLACE[name].match(a) for a in args):
        return [resolve(a, cwd) for a in files[-1:]]
    if name in WRITERS and name not in TEE:
        return [resolve(a, cwd) for a in path_argument(args)]
    if name in WRITERS or name in CREATORS or DOTNET_WRITER.search(stage):
        return [resolve(a, cwd) for a in files]
    return []


def flag_value(args: list[str], flags: set[str]) -> str | None:
    return next((value for flag, value in zip(args, args[1:]) if flag.lower() in flags), None)


def path_argument(args: list[str]) -> list[str]:
    for flag, value in zip(args, args[1:]):
        if flag.lower() in PATH_FLAGS:
            return [value]
    rest = []
    for i, arg in enumerate(args):
        if not arg.startswith("-") and (i == 0 or args[i - 1].lower() not in VALUE_FLAGS):
            rest.append(arg)
    return rest[:1]


def listing_only(segment: str) -> bool:
    return all(command(stage)[0] in LISTING for stage in segment.split("|"))


def is_code(path: str) -> bool:
    return scanners.scanner(path) is not None


def git_help(stage: str) -> bool:
    name, args = command(stage)
    return name == "git" and ("--help" in args or any(a == "help" for a in args[:1]))


def check_segment(segment: str, cwd: str):
    if enabled(for_path(cwd or "."), "git_help") and any(git_help(stage) for stage in segment.split("|")):
        yield Decision("deny", "agent-guard: git --help opens a browser on Windows; use `git <command> -h` instead.")
    targets = {resolve(t, cwd) for t in REDIRECT.findall(segment) if t and t.strip("\"'").lower() not in NULL_TARGETS}
    creates = set(targets)
    for stage in segment.split("|"):
        targets |= {resolve(t, cwd) for t in write_targets(stage)}
        creates |= set(created(stage, cwd))
    configs = {}
    for token in tokens(segment):
        path = resolve(token, cwd)
        if token.startswith("-") and path not in targets:
            continue
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if directory not in configs:
            configs[directory] = for_path(path)
        cfg = configs[directory]
        if enabled(cfg, "firewall") and matches(path, cfg["firewall"]):
            if listing_only(segment) and not targets:
                yield Decision("ask", f"agent-guard: shell listing of firewalled path {path}; confirm it only lists.")
            else:
                yield Decision("deny", f"agent-guard: {path} is firewalled by .agents/guard.toml.")
        elif path in targets and enabled(cfg, "firewall") and sealed_below(path, cfg["firewall"]):
            yield Decision("deny", f"agent-guard: {path} contains firewalled path(s); mutation blocked.")
        elif path in targets and enabled(cfg, "protected") and protected(path, cfg):
            yield Decision("force_ask", f"agent-guard: shell write to protected file {path}; manual review required.")
        elif path in targets and is_code(path) and enabled(cfg, "shell_write"):
            yield Decision("ask", f"agent-guard: shell write to {path} skips the comment and leak checks; use the edit tool.")


    seeded = set()
    for path in creates:
        directory = path if os.path.isdir(path) else os.path.dirname(path)
        if directory not in configs:
            configs[directory] = for_path(path)
        cfg = configs[directory]
        if misplaced(path, cfg):
            yield Decision("deny", PLACEMENT.format(path=path))
        elif (enabled(cfg, "seed_tests") and cfg["root"] not in seeded and not os.path.exists(path)
              and seed.TEST_FILE.search(path.replace("\\", "/"))):
            seeded.add(cfg["root"])
            if (costly := seed.check(path, cfg)).action != "allow":
                yield costly


def check(command_line: str, cwd: str):
    decisions = []
    for segment in SEGMENTS.split(command_line or ""):
        decisions += check_segment(segment, cwd)
        name, args = command(segment)
        dirs = [a for a in operands(args) if a.lower() != "/d"]
        if name in CHDIR and dirs:
            cwd = resolve(dirs[-1], cwd)
    return decisions
