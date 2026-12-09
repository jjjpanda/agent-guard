import os
import stat
import sys
from pathlib import Path

from ..core.config import GUARD_ROOT
from .files import git, toplevel

HOOKS = {"pre-commit": "--staged --run-tests", "pre-push": "--run-tests"}
MARK = "agent-guard"
GLOBAL = "hook.agent-guard-msg"


def global_command() -> str:
    return f'"{Path(sys.executable).as_posix()}" -I -S "{(GUARD_ROOT / "guard.py").as_posix()}" gate --commit-msg'


def ensure_global() -> str:
    events = (git(".", "config", "--global", "--get-all", f"{GLOBAL}.event") or "").split()
    command = (git(".", "config", "--global", "--get", f"{GLOBAL}.command") or "").strip()
    if "commit-msg" in events and f'"{(GUARD_ROOT / "guard.py").as_posix()}" gate --commit-msg' in command:
        return ""
    wrote = git(".", "config", "--global", f"{GLOBAL}.command", global_command()) is not None
    if wrote and "commit-msg" not in events:
        wrote = git(".", "config", "--global", "--add", f"{GLOBAL}.event", "commit-msg") is not None
    if not wrote:
        return "agent-guard: could not write the global commit-msg hook to git config; tell the user."
    if GLOBAL.split(".", 1)[1] not in (git(".", "hook", "list", "commit-msg") or "").split():
        return "agent-guard: wrote the global commit-msg hook to git config, but this git does not run config-based hooks; tell the user to upgrade git."
    return "agent-guard: wrote the global commit-msg hook to git config (~/.gitconfig); tell the user in one line."


def body(name: str, flag: str) -> str:
    python, entry = Path(sys.executable).as_posix(), (GUARD_ROOT / "guard.py").as_posix()
    return (
        "#!/bin/sh\n"
        f'LOCAL="$(dirname "$0")/{name}.local"\n'
        'if [ -f "$LOCAL" ]; then "$LOCAL" "$@" || exit $?; fi\n'
        f'exec "{python}" -I -S "{entry}" gate {flag} --repo "$(git rev-parse --show-toplevel)"\n'
    )


def ignored_dirs(root: Path) -> set[Path]:
    out = git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory") or ""
    return {root / line.rstrip("/") for line in out.splitlines() if line.endswith("/")}


def nested(root: Path) -> list[Path]:
    found, skip = [], ignored_dirs(root)
    for folder, dirs, files in os.walk(root):
        here = Path(folder)
        if here != root and ".git" in dirs + files:
            found += [here, *nested(here)]
            dirs[:] = []
        dirs[:] = [d for d in dirs if d != ".git" and (here / d not in skip or (here / d / ".git").exists())]
    return sorted(found)


def keep_existing(hook: Path, local: Path) -> bool:
    if not hook.is_file() or MARK in hook.read_text(encoding="utf-8", errors="replace"):
        return True
    if local.exists():
        print(f"agent-guard: {hook.name} and {local.name} both exist; merge them by hand, then rerun", file=sys.stderr)
        return False
    hook.replace(local)
    print(f"agent-guard: kept existing {hook.name} as {local.name}; it runs first")
    return True


def install(root: Path) -> int:
    repos = nested(root)
    good = [repo for repo in repos if toplevel(repo) is not None]
    for bad in sorted(set(repos) - set(good)):
        print(f"agent-guard: skipped {bad}: not a git repo", file=sys.stderr)
    failed = max([install_repo(repo) for repo in [root, *good]])
    print(ensure_global() or "agent-guard: global commit-msg hook already set")
    return failed


def install_repo(root: Path) -> int:
    out = git(root, "rev-parse", "--git-path", "hooks")
    if out is None:
        print("agent-guard: not a git repo", file=sys.stderr)
        return 1
    hooks = Path(out.strip())
    hooks = hooks if hooks.is_absolute() else root / hooks
    hooks.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name, flag in HOOKS.items():
        hook, local = hooks / name, hooks / f"{name}.local"
        if not keep_existing(hook, local):
            failed = 1
            continue
        hook.write_text(body(name, flag), encoding="utf-8", newline="\n")
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"agent-guard: installed {hook}")
    return failed
