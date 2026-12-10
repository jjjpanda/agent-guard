import fnmatch
import getpass
import os
import re
import tomllib
from pathlib import Path

GUARD_ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(".agents") / "guard.toml"
STRATA = GUARD_ROOT / "strata" / ".venv" / ("Scripts/strata.exe" if os.name == "nt" else "bin/strata")
PREFS = GUARD_ROOT / "prose.json"
ENTRY = (GUARD_ROOT / "guard.py").as_posix()
HOME_VAR = re.compile(r"^(?:\$HOME|\$\{HOME\}|%USERPROFILE%|\$env:(?:USERPROFILE|HOME))(?=[\\/]|$)", re.I)
DRIVE = re.compile(r"^/([A-Za-z])(?=/|$)")
GLOB = re.compile(r"[*?\[]")
DEFAULTS = {
    "disable": [],
    "protected": [],
    "firewall": [],
    "ask": [],
    "allow": [],
    "deny": [],
    "allow_tools": [],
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
    "syntax": {
        "plain": "yes", "chain": "ask", "pipe": "yes", "group": "ask", "quote": "yes", "nullout": "yes",
        "fileout": "ask", "envpre": "ask", "argvar": "ask", "cmdvar": "ask", "subst": "ask", "heredoc": "ask",
        "func": "ask", "wrap": "ask", "sudo": "ask", "bg": "ask", "comment": "ask", "malformed": "ask",
        "unlisted": "yes", "runner": "ask", "gate": "yes", "install": "ask", "strata": "yes",
    },
}
GLOBAL_ONLY = ("allow", "allow_tools")
TIGHTENING = ("protected", "firewall", "ask", "deny")
SYNTAX_RANK = {"yes": 0, "ask": 1, "no": 2}
OUTSIDE = "outside:"
PLACEMENT = "agent-guard: {path} is outside the folders .agents/guard.toml allows for this file type (placement)."


def user() -> str:
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return str(os.getuid())


def state_dir() -> Path:
    base = os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP")
    return Path(os.path.realpath(Path(base) / "agent-guard" if base else Path("/tmp") / f"agent-guard-{user()}"))


def draft() -> Path:
    return state_dir() / "draft.md"


def resolve(path: str, cwd: str) -> str:
    path = os.path.expanduser(HOME_VAR.sub("~", path.strip().strip("\"'")))
    if os.name == "nt":
        path = DRIVE.sub(r"\1:", path)
    return os.path.realpath(os.path.join(cwd or os.getcwd(), path))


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


def merge(cfg: dict, data: dict, base: Path, trusted: bool) -> None:
    off = {*data.get("disable", cfg["disable"])}
    for key in TIGHTENING:
        data[key] = cfg[key] + ([] if {key, "all"} & off else [(base, pattern) for pattern in data.get(key, [])])
    for key in GLOBAL_ONLY:
        if trusted:
            data[key] = cfg[key] + ([] if {key, "all"} & off else [(base, pattern) for pattern in data.get(key, [])])
        else:
            data[key] = cfg[key]
    locked = [] if trusted or not enabled(cfg, "syntax") else ["syntax"]
    data["inherited"] = [key for key in TIGHTENING if cfg[key]] + locked


def merge_syntax(current: dict, incoming: dict, trusted: bool) -> dict:
    out = dict(current)
    for key, raw in incoming.items():
        val = raw if raw in SYNTAX_RANK else "ask"
        if trusted or SYNTAX_RANK[val] >= SYNTAX_RANK[out.get(key, "ask")]:
            out[key] = val
    return out


def bases(root: Path | None) -> list[Path]:
    home, chain = Path.home(), []
    for folder in (root, *root.parents) if root else ():
        if folder == home:
            break
        chain.append(folder)
    return [home, *reversed(chain)]


def load(root: Path | None) -> dict:
    cfg = dict(DEFAULTS, root=root, repo_exec=False)
    for base in bases(root):
        if not (base / CONFIG).is_file():
            continue
        trusted = same(base, Path.home())
        data = tomllib.loads((base / CONFIG).read_text(encoding="utf-8"))
        merge(cfg, data, base, trusted)
        if not trusted:
            data.pop("prose_command", None)
            data.pop("prose_strikes", None)
            data.pop("repo_exec", None)
            if data.get("test_command") or data.get("plugins"):
                data["repo_exec"] = True
        if data.get("placement"):
            data["placement"] = {ext.lower(): [(base, p) for p in pats] for ext, pats in data["placement"].items()}
        if "plugins" in data:
            data["plugins"] = [local_plugin(base, p) if p.endswith(".py") else p for p in data["plugins"]]
        if "syntax" in data:
            data["syntax"] = merge_syntax(cfg["syntax"], data["syntax"], trusted)
        if data.get("leak_patterns_file"):
            data["leak_patterns_file"] = str(base / data["leak_patterns_file"])
        cfg.update(data)
    return cfg


def for_path(path: str) -> dict:
    return load(repo_root(path))


def misplaced(path: str, cfg: dict) -> bool:
    allowed = cfg["placement"].get(os.path.splitext(path)[1].lower())
    return bool(allowed) and enabled(cfg, "placement") and not os.path.exists(path) and not matches(path, allowed)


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
