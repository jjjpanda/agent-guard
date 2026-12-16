import fnmatch
import getpass
import os
import re
import tomllib
from contextlib import contextmanager
from pathlib import Path

GUARD_ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(".agents") / "guard.toml"
STRATA = GUARD_ROOT / "strata" / ".venv" / ("Scripts/strata.exe" if os.name == "nt" else "bin/strata")
PREFS = GUARD_ROOT / "prose.json"
ENTRY = (GUARD_ROOT / "guard.py").as_posix()
HOME_VAR = re.compile(r"^(?:\$HOME|\$\{HOME\}|%USERPROFILE%|\$env:(?:USERPROFILE|HOME))(?=[\\/]|$)", re.I)
DRIVE = re.compile(r"^/([A-Za-z])(?=/|$)")
GLOB = re.compile(r"[*?\[]")
FOLDER_LIMIT = 20000
MEMO = {"depth": 0, "roots": {}, "loaded": {}, "sealed": {}}
SKIPPED = {".git", "node_modules", "__pycache__", "venv", ".venv"}
DEFAULTS = {
    "disable": [],
    "protected": [],
    "firewall": [],
    "ask": [],
    "allow": [],
    "trusted_repos": [],
    "deny": [],
    "leak_patterns": [],
    "leak_patterns_file": "",
    "test_command": "",
    "test_timeout": 150,
    "seed_tests": 3,
    "stop_retries": 2,
    "prose_strikes": 2,
    "plugins": [],
    "placement": {},
    "max_file_lines": 800,
    "max_block_lines": 150,
    "max_complexity": 15,
    "max_nesting": 4,
    "prose_command": f'"{STRATA.as_posix()}" score - --ask --prefs "{PREFS.as_posix()}"',
    "prose_coref": True,
    "syntax": {
        "plain": "yes", "chain": "ask", "pipe": "yes", "group": "ask", "quote": "yes", "nullout": "yes",
        "fileout": "ask", "envpre": "ask", "argvar": "ask", "cmdvar": "ask", "subst": "ask", "heredoc": "ask",
        "func": "ask", "wrap": "ask", "sudo": "ask", "bg": "ask", "comment": "ask", "malformed": "ask",
        "unlisted": "yes", "runner": "ask", "gate": "yes", "install": "ask", "strata": "yes",
    },
}
LISTS = ("protected", "firewall", "ask", "deny", "allow")
LOCKED = ("protected", "firewall", "ask", "deny")
USER_ONLY_SYNTAX = ("runner", "gate", "strata")
TRUST_TO_DISABLE = ("leak", "leak_email", "leak_home", "leak_user", "commit", "stop", "tests", "seed_tests", "syntax")
SYNTAX_RANK = {"yes": 0, "ask": 1, "no": 2}
OUTSIDE = "outside:"
PLACEMENT = "{path}: outside the folders .agents/guard.toml allows for this file type (placement)"


def home() -> Path:
    return Path(os.path.realpath(Path.home()))


def user() -> str:
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return str(os.getuid()) if hasattr(os, "getuid") else "user"


def state_dir() -> Path:
    base = os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP")
    return Path(os.path.realpath(Path(base) / "agent-guard" if base else Path("/tmp") / f"agent-guard-{user()}"))


def draft() -> Path:
    return state_dir() / "draft.md"


def plain(path: str) -> str:
    path = os.path.expanduser(HOME_VAR.sub("~", path.strip().strip("\"'")))
    return DRIVE.sub(r"\1:", path) if os.name == "nt" else path


def resolve(path: str, cwd: str) -> str:
    return os.path.realpath(os.path.join(cwd or os.getcwd(), plain(path)))


def under(path, root) -> bool:
    key, base = os.path.normcase(os.path.normpath(path)), os.path.normcase(os.path.normpath(root))
    return key == base or key.startswith(base.rstrip(os.sep) + os.sep)


def same(a, b) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def repo_root(path: str) -> Path | None:
    start = Path(path)
    return next((d for d in (start, *start.parents) if (d / ".git").exists()), None)


def local_plugin(base: Path, name: str) -> str:
    path = os.path.normpath(base / name)
    return path if under(path, base) else OUTSIDE + name


def merge(cfg: dict, data: dict, base: Path) -> None:
    off = {*data.get("disable", cfg["disable"])}
    for key in LISTS:
        data[key] = cfg[key] + ([] if {key, "all"} & off else [(base, pattern) for pattern in data.get(key, [])])
    data["inherited"] = [key for key in LOCKED if cfg[key]]


def merge_syntax(current: dict, incoming: dict, tighten_only) -> dict:
    out = dict(current)
    for key, raw in incoming.items():
        val = raw if raw in SYNTAX_RANK else "ask"
        if key not in tighten_only or SYNTAX_RANK[val] >= SYNTAX_RANK[out.get(key, "ask")]:
            out[key] = val
    return out


def bases(root: Path | None) -> list[Path]:
    top, chain = home(), []
    for folder in (root, *root.parents) if root else ():
        if same(folder, top):
            break
        chain.append(folder)
    return [top, *reversed(chain)]


def trusted_repo(cfg: dict) -> bool:
    root, entries = cfg["root"], cfg["trusted_repos"]
    if root is None or not isinstance(entries, list):
        return False
    paths = (Path(os.path.expanduser(p)) for p in entries if isinstance(p, str) and "\0" not in p)
    return any(path.is_absolute() and same(path, root) for path in paths)


def locked_on(cfg: dict, root: Path | None) -> list[str]:
    if trusted_repo(dict(cfg, root=root)):
        return []
    return [key for key in TRUST_TO_DISABLE if not {key, "all"} & set(cfg["disable"])]


def restrict(cfg: dict, data: dict, locks: list[str], trusted: bool) -> None:
    data["inherited"] += locks
    data.pop("prose_command", None)
    data.pop("trusted_repos", None)
    if trusted:
        return
    for key in ("seed_tests", "stop_retries"):
        if key in data:
            data[key] = max(data[key], cfg[key]) if isinstance(data[key], int) else cfg[key]
    data["leak_patterns"] = cfg["leak_patterns"] + list(data.get("leak_patterns", []))
    if cfg["leak_patterns_file"]:
        data.pop("leak_patterns_file", None)


def tighten_only(own: bool, trusted: bool) -> tuple:
    return () if own else USER_ONLY_SYNTAX if trusted else tuple(DEFAULTS["syntax"])


def parsed(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"cannot read {path}: {error}") from error


@contextmanager
def remembered():
    MEMO["depth"] += 1
    try:
        yield
    finally:
        MEMO["depth"] -= 1
        if not MEMO["depth"]:
            for key in ("roots", "loaded", "sealed"):
                MEMO[key].clear()


def recall(kind: str, key, find):
    if not MEMO["depth"]:
        return find(key)
    if key not in MEMO[kind]:
        MEMO[kind][key] = find(key)
    return MEMO[kind][key]


def load(root: Path | None) -> dict:
    cfg, locks = dict(DEFAULTS), None
    for base in bases(root):
        if not (base / CONFIG).is_file():
            continue
        own = same(base, home())
        data = parsed(base / CONFIG)
        merge(cfg, data, base)
        trusted = own or trusted_repo(dict(cfg, root=root))
        if not own:
            locks = locked_on(cfg, root) if locks is None else locks
            restrict(cfg, data, locks, trusted)
        if data.get("placement"):
            data["placement"] = {ext.lower(): [(base, p) for p in pats] for ext, pats in data["placement"].items()}
        if "plugins" in data:
            data["plugins"] = [local_plugin(base, p) if p.endswith(".py") else p for p in data["plugins"]]
        if "syntax" in data:
            data["syntax"] = merge_syntax(cfg["syntax"], data["syntax"], tighten_only(own, trusted))
        if data.get("leak_patterns_file"):
            data["leak_patterns_file"] = str(base / data["leak_patterns_file"])
        cfg.update(data)
    cfg["root"] = root
    return cfg


def for_path(path: str) -> dict:
    return recall("loaded", recall("roots", path, repo_root), load)


def misplaced(path: str, cfg: dict) -> bool:
    allowed = cfg["placement"].get(os.path.splitext(path)[1].lower())
    return bool(allowed) and enabled(cfg, "placement") and not matches(path, allowed)


def enabled(cfg: dict, check: str) -> bool:
    return check in cfg.get("inherited", ()) or not {check, "all"} & set(cfg["disable"])


def relative(path: str, root: Path | None) -> str | None:
    if root is None or not under(path, root):
        return None
    try:
        return os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        return None


def sealed_below(path: str, patterns: list[tuple[Path, str]]) -> list[str]:
    found = (os.path.normpath(os.path.join(base, pattern.strip("/\\"))) for base, pattern in patterns)
    return [entry for entry in found if reaches(path, entry)]


def nested_repos(path: str) -> list[Path] | None:
    found = []
    for count, (folder, dirs, files) in enumerate(os.walk(path)):
        if count >= FOLDER_LIMIT:
            return None
        if folder != path and ".git" in dirs + files:
            found.append(Path(folder))
        dirs[:] = [d for d in dirs if d not in SKIPPED]
    return found


def sealed_under(path: str) -> list[str]:
    return recall("sealed", path, find_sealed)


def find_sealed(path: str) -> list[str]:
    repos = nested_repos(path)
    found = [] if repos is not None else [f"{path} (too many folders to check)"]
    for root in dict.fromkeys((repo_root(path), *(repos or []))):
        try:
            cfg = recall("loaded", root, load)
        except (OSError, ValueError):
            found.append(f"{root} (unreadable guard.toml)")
            continue
        found += sealed_below(path, cfg["firewall"]) if enabled(cfg, "firewall") else []
    return list(dict.fromkeys(found))


def reaches(path: str, entry: str) -> bool:
    glob = GLOB.search(entry)
    if glob is None:
        return under(entry, path)
    fixed = os.path.dirname(entry[:glob.start()])
    return under(fixed, path) or (os.path.isdir(path) and under(path, fixed))


def matches(path: str, patterns: list[tuple[Path, str]]) -> bool:
    fold = str.lower if os.name == "nt" else str
    for base, pattern in patterns:
        rel = relative(path, base)
        if rel is None:
            continue
        rel, pattern = fold(rel), fold(pattern.replace("\\", "/").strip("/"))
        if rel == pattern or rel.startswith(pattern + "/") or fnmatch.fnmatch(rel, pattern):
            return True
    return False
