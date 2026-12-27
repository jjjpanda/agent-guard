import fnmatch
import getpass
import os
import re
import threading
import tomllib
from contextlib import contextmanager, suppress
from pathlib import Path

GUARD_ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(".agents") / "guard.toml"
STRATA = GUARD_ROOT / "strata" / ".venv" / ("Scripts/strata.exe" if os.name == "nt" else "bin/strata")
PREFS = GUARD_ROOT / "prose.json"
ENTRY = (GUARD_ROOT / "guard.py").as_posix()
HOME_VAR = re.compile(r"^(?:\$HOME|\$\{HOME\}|%USERPROFILE%|\$env:(?:USERPROFILE|HOME))(?=[\\/]|$)", re.I)
TEMP_VAR = re.compile(r"^(?:\$(?:env:)?(TEMP|TMP|TMPDIR)|\$\{(TEMP|TMP|TMPDIR)\}|%(TEMP|TMP|TMPDIR)%)(?=[\\/]|$)", re.I)
DRIVE = re.compile(r"^/([A-Za-z])(?=/|$)")
GLOB = re.compile(r"[*?\[]")
DRAFT = re.compile(r"draft(-[\w-]+)?\.(md|json)")
MEMO = threading.local()
RISKY = [
    "rm *", "del *", "erase *", "rmdir *", "rd *", "Remove-Item *", "ri *", "unlink *", "shred *", "srm *",
    "truncate *", "dd *", "find * -delete *", "git reset * --hard *", "git clean *", "git restore *",
    "git checkout * -- *", "git checkout * . *", "git checkout * ./ *", "git checkout * -f* *", "git checkout * --force *",
    "git switch * -f* *", "git switch * --force *", "git switch * --discard-changes *",
    "git stash drop *", "git stash clear *", "git branch * -D *", "git branch * --delete *",
    "git branch * -f *", "git branch * --force *", "git branch * -M *", "git worktree remove *",
    "git push *", "git subtree push *", "gh pr create *", "gh pr merge *", "gh pr close *", "gh pr comment *", "gh pr edit *",
    "gh pr review *", "gh issue create *", "gh issue close *", "gh issue comment *", "gh issue edit *",
    "gh release create *", "gh release delete* *", "gh release edit *", "gh release upload *",
    "gh repo create *", "gh repo edit *", "gh repo delete *",
    "gh api * -X *", "gh api * -X?* *", "gh api * --method *", "gh api * --method=* *",
    "gh api * -f *", "gh api * -f?* *", "gh api * -F *", "gh api * -F?* *",
    "gh api * --field *", "gh api * --field=* *", "gh api * --raw-field *", "gh api * --raw-field=* *",
    "gh api * --input *", "gh api * --input=* *",
    "npm publish *", "yarn publish *", "pnpm publish *", "cargo publish *", "twine upload *", "uv publish *", "docker push *",
    "format * ?: *", "Format-Volume *", "Clear-Disk *", "mkfs* *", "wipefs *", "diskpart *",
    "shutdown *", "reg delete *", "terraform destroy *",
]
PRIVATE = [
    ".ssh", ".aws", ".gnupg", ".netrc", ".git-credentials", ".config/gh", "AppData/Roaming/GitHub CLI",
    ".codex/auth.json", ".claude/.credentials.json", ".gemini/oauth_creds.json", ".config/opencode/service.json",
    "**/.env", "**/.env.*",
]
PUBLIC_ENV = {".env.example", ".env.sample", ".env.template"}
DEFAULTS = {
    "disable": [],
    "protected": [],
    "firewall": [],
    "private": PRIVATE,
    "ask": RISKY,
    "allow": [],
    "trusted_repos": [],
    "repo_folders": [],
    "deny": [],
    "leak_patterns": [],
    "leak_patterns_file": "",
    "test_command": "",
    "test_timeout": 150,
    "setup_command": "",
    "worker_idle_limit": 5400,
    "review_loop": True,
    "plugins": [],
    "placement": {},
    "max_file_lines": 800,
    "max_block_lines": 150,
    "max_complexity": 15,
    "max_nesting": 4,
    "prose_command": f'"{STRATA.as_posix()}" score - --ask --prefs "{PREFS.as_posix()}"',
    "prose_coref": True,
    "prose_files": [],
    "risk_check": {},
    "syntax": {
        "plain": "yes", "chain": "yes", "pipe": "yes", "group": "pass", "quote": "yes", "nullout": "yes",
        "fileout": "pass", "envpre": "pass", "argvar": "pass", "cmdvar": "pass", "subst": "pass", "heredoc": "pass",
        "func": "pass", "wrap": "pass", "sudo": "ask", "bg": "pass", "comment": "pass", "malformed": "pass",
        "unlisted": "yes", "runner": "pass", "gate": "yes", "install": "ask", "strata": "yes",
    },
}
LISTS = ("protected", "firewall", "private", "ask", "deny", "allow")
LOCKED = ("protected", "firewall", "private", "ask", "deny")
USER_ONLY_SYNTAX = ("runner", "gate", "strata")
TRUST_TO_DISABLE = ("protected", "leak", "leak_email", "leak_home", "leak_user", "commit", "tests", "syntax")
SYNTAX_RANK = {"yes": 0, "pass": 1, "ask": 2, "no": 3}
OUTSIDE = "outside:"
PLACEMENT = "{path}: outside the folders .agents/guard.toml allows for this file type (placement)"


def home() -> Path:
    return Path(os.path.realpath(Path.home()))


def user() -> str:
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return str(os.getuid()) if hasattr(os, "getuid") else "user"


def host_temp(base: str) -> str:
    lower = base.replace("/", "\\").rstrip("\\").lower()
    marker = "\\appdata\\local\\packages\\"
    if marker in lower and lower.endswith("\\ac\\temp"):
        return base[:lower.index(marker)] + "\\AppData\\Local\\Temp"
    return base


def state_dir() -> Path:
    base = os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP")
    if base and os.name == "nt" and not os.environ.get("TMPDIR"):
        base = host_temp(base)
    return Path(os.path.realpath(Path(base) / "agent-guard" if base else Path("/tmp") / f"agent-guard-{user()}"))


def store_dir() -> Path:
    return home() / ".agents" / "state"


def notes_dir() -> Path:
    return store_dir() / "notes"


def draft(name: str = "", kind: str = "md") -> Path:
    return state_dir() / f"draft{'-' * bool(name)}{name}.{kind}"


def is_draft(path) -> bool:
    return same(os.path.dirname(path), state_dir()) and bool(DRAFT.fullmatch(os.path.basename(path)))


def plain(path: str) -> str:
    path = os.path.expanduser(HOME_VAR.sub("~", path.strip().strip("\"'")))
    path = TEMP_VAR.sub(lambda m: os.environ.get(next(g for g in m.groups() if g).upper(), m[0]), path)
    return DRIVE.sub(r"\1:", path) if os.name == "nt" else path


def resolve(path: str, cwd: str) -> str:
    return os.path.realpath(os.path.join(cwd or os.getcwd(), plain(path)))


def spellings(path: str, cwd: str) -> list[str]:
    name, real = os.path.abspath(os.path.join(cwd or os.getcwd(), plain(path))), resolve(path, cwd)
    return [real] if os.path.normcase(name) == os.path.normcase(real) else [real, name]


def under(path, root) -> bool:
    key, base = os.path.normcase(os.path.normpath(path)), os.path.normcase(os.path.normpath(root))
    return key == base or key.startswith(base.rstrip(os.sep) + os.sep)


def same(a, b) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def child_dirs(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            found = list(entries)
    except OSError:
        return []
    folders = []
    for entry in found:
        with suppress(OSError):
            if entry.is_dir():
                folders.append(Path(entry.path))
    return folders


def linked_roots(root: Path) -> tuple[str, ...]:
    roots, folders = {str(root)}, [root]
    for _ in range(2):
        folders = [child for folder in folders for child in child_dirs(folder)]
        for folder in folders:
            with suppress(OSError):
                real = os.path.realpath(folder)
                if os.path.normcase(real) != os.path.normcase(os.path.abspath(folder)):
                    roots.add(real)
    return tuple(sorted(roots))


def repo_root(path: str) -> Path | None:
    start = Path(path)
    return next((d for d in (start, *start.parents) if os.path.exists(d / ".git")), None)


def watches(path: str, folder: str) -> bool:
    return under(path, folder) or repo_root(folder) is None and any(under(path, root) for root in linked_roots(Path(folder)))


def local_plugin(base: Path, name: str) -> str:
    path = os.path.normpath(base / name)
    return path if under(path, base) else OUTSIDE + name


def anchor(key: str, base: Path, pattern: str, own: bool) -> Path | None:
    return None if own and key == "private" and pattern.replace("\\", "/").lstrip("/").startswith("**/") else base


def merge(cfg: dict, data: dict, base: Path, own: bool = False) -> None:
    off = {*data.get("disable", cfg["disable"])}
    for key in LISTS:
        added = [] if {key, "all"} & off else [(anchor(key, base, pattern, own), pattern) for pattern in data.get(key, [])]
        data[key] = cfg[key] + added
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


def main_checkout(root: Path) -> Path | None:
    try:
        pointer = (root / ".git").read_text(encoding="utf-8").removeprefix("gitdir:").strip()
        link = Path(os.path.realpath(root / pointer))
        back = (link / "gitdir").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    common = link.parent.parent
    linked = link.parent.name == "worktrees" and common.name == ".git" and same(link / back, root / ".git")
    return common.parent if linked else None


def task_folder(path: str) -> bool:
    root = repo_root(path) if os.path.isdir(path) else None
    main = main_checkout(root) if root and re.fullmatch(r"task-\d+", root.name) else None
    return main is not None and same(root, main / ".worktrees" / root.name)


def repo_key(root: Path) -> str:
    return Path(os.path.realpath(main_checkout(root) or root)).as_posix()


def trusted_repo(cfg: dict) -> bool:
    root, entries = cfg["root"], cfg["trusted_repos"]
    if root is None or not isinstance(entries, list):
        return False
    paths = [Path(os.path.expanduser(p)) for p in entries if isinstance(p, str) and "\0" not in p]
    roots = [r for r in (root, main_checkout(root)) if r]
    return any(path.is_absolute() and same(path, r) for path in paths for r in roots)


def locked_on(cfg: dict, root: Path | None) -> list[str]:
    if trusted_repo(dict(cfg, root=root)):
        return []
    return [key for key in TRUST_TO_DISABLE if not {key, "all"} & set(cfg["disable"])]


def restrict(cfg: dict, data: dict, locks: list[str], trusted: bool) -> None:
    data["inherited"] += locks
    data.pop("prose_command", None)
    data.pop("trusted_repos", None)
    data.pop("repo_folders", None)
    data.pop("risk_check", None)
    if data.get("review_loop") is not False:
        data.pop("review_loop", None)
    if trusted:
        return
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


def memo() -> dict:
    if not hasattr(MEMO, "data"):
        MEMO.data = {"depth": 0, "roots": {}, "loaded": {}, "args": {}, "paths": {}, "git": {}}
    return MEMO.data


@contextmanager
def remembered():
    data = memo()
    data["depth"] += 1
    try:
        yield
    finally:
        data["depth"] -= 1
        if not data["depth"]:
            for key in ("roots", "loaded", "args", "paths", "git"):
                data[key].clear()


def recall(kind: str, key, find):
    data = memo()
    if not data["depth"]:
        return find(key)
    if key not in data[kind]:
        data[kind][key] = find(key)
    return data[kind][key]


def builtin() -> dict:
    user_home = home()
    return DEFAULTS | {
        key: [(anchor(key, user_home, p, True), p) for p in DEFAULTS[key]]
        for key in LISTS
    }


def replaced(data: dict) -> dict:
    return {key: [] for key in LISTS if key in data or {key, "all"} & {*data.get("disable", ())}}


def anchor_paths(data: dict, base: Path) -> None:
    if data.get("placement"):
        data["placement"] = {ext.lower(): [(base, p) for p in pats] for ext, pats in data["placement"].items()}
    if "prose_files" in data:
        data["prose_files"] = [(base, p) for p in data["prose_files"]]
    if "plugins" in data:
        data["plugins"] = [local_plugin(base, p) if p.endswith(".py") else p for p in data["plugins"]]
    if data.get("leak_patterns_file"):
        data["leak_patterns_file"] = str(base / data["leak_patterns_file"])


def load(root: Path | None) -> dict:
    cfg, locks = builtin(), None
    for base in bases(root):
        if not (base / CONFIG).is_file():
            continue
        own = same(base, home())
        data = parsed(base / CONFIG)
        if own:
            cfg |= replaced(data)
        merge(cfg, data, base, own)
        trusted = own or trusted_repo(dict(cfg, root=root))
        if not own:
            locks = locked_on(cfg, root) if locks is None else locks
            restrict(cfg, data, locks, trusted)
        anchor_paths(data, base)
        if "syntax" in data:
            data["syntax"] = merge_syntax(cfg["syntax"], data["syntax"], tighten_only(own, trusted))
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


def reaches(path: str, entry: str) -> bool:
    glob = GLOB.search(entry)
    if glob is None:
        return under(entry, path)
    fixed = os.path.dirname(entry[:glob.start()])
    return under(fixed, path) or (os.path.isdir(path) and under(path, fixed))


def unanchored_match(path: str, pat: str) -> bool:
    leaf = pat.removeprefix("**/")
    if "/" in leaf:
        full = "/" + path.replace(os.sep, "/")
        return fnmatch.fnmatch(full, f"*/{leaf}") or fnmatch.fnmatch(full, f"*/{leaf}/*")
    return any(fnmatch.fnmatch(part, leaf) and not (leaf == ".env.*" and part in PUBLIC_ENV) for part in Path(path).parts)


def matches(path: str, patterns: list[tuple[Path | None, str]]) -> bool:
    fold = str.lower if os.name == "nt" else str
    for base, pattern in patterns:
        pat = fold(pattern.replace("\\", "/").strip("/"))
        if base is None:
            if unanchored_match(fold(path), pat):
                return True
            continue
        rel = relative(path, base)
        if rel is None:
            continue
        rel = fold(rel)
        if pat.startswith("**/"):
            if unanchored_match(rel, pat):
                return True
            continue
        if rel == pat or rel.startswith(pat + "/") or fnmatch.fnmatch(rel, pat):
            return True
    return False
