import getpass
import re
import subprocess
from pathlib import Path

from .config import enabled
from .state import load, session_file, update


def git_email(cwd) -> str:
    try:
        out = subprocess.run(["git", "config", "user.email"], cwd=cwd or None, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip()


def identity(cwd, session_id: str = "") -> dict[str, str]:
    if not session_id:
        return {"home": str(Path.home()), "user": getpass.getuser(), "email": git_email(cwd)}
    cache = session_file(session_id, "identity")
    emails = load(cache, {})
    key = str(cwd or "")
    if key not in emails:
        email = emails[key] = git_email(cwd)
        update(cache, {}, lambda cached: {**cached, key: email})
    return {"home": str(Path.home()), "user": getpass.getuser(), "email": emails[key]}


def patterns(cfg: dict, ident: dict[str, str]) -> list[re.Pattern]:
    found = []
    tail = Path(ident.get("home", "")).parts[1:]
    if tail and enabled(cfg, "leak_home"):
        joined = r"[\\/]+".join(map(re.escape, tail))
        found.append(re.compile(rf"{joined}(?![A-Za-z0-9_])", re.I))
    if len(ident.get("user", "")) >= 3 and enabled(cfg, "leak_user"):
        found.append(re.compile(rf"(?<![A-Za-z0-9_]){re.escape(ident['user'])}(?![A-Za-z0-9_])", re.I))
    if ident.get("email") and enabled(cfg, "leak_email"):
        found.append(re.compile(re.escape(ident["email"]), re.I))
    extra = list(cfg["leak_patterns"])
    root, extra_file = cfg.get("root"), cfg["leak_patterns_file"]
    if extra_file:
        path = Path(extra_file)
        path = path if path.is_absolute() or not root else Path(root) / path
        if path.is_file():
            extra += [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return found + [re.compile(p) for p in extra]


def scan(text: str, regexes) -> list[str]:
    return sorted({m.group() for r in regexes for m in r.finditer(text)})
