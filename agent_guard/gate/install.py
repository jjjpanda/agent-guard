import stat
import sys
from pathlib import Path

from ..core.config import GUARD_ROOT
from .files import git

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


def nested(root: Path) -> list[Path]:
    return [d for d in sorted(root.iterdir()) if d.is_dir() and (d / ".git").exists()]


def install(root: Path) -> int:
    failed = max([install_repo(repo) for repo in [root, *nested(root)]])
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
    for name, flag in HOOKS.items():
        hook, local = hooks / name, hooks / f"{name}.local"
        if hook.is_file() and MARK not in hook.read_text(encoding="utf-8", errors="replace"):
            hook.replace(local)
            print(f"agent-guard: kept existing {name} as {local.name}; it runs first")
        hook.write_text(body(name, flag), encoding="utf-8", newline="\n")
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"agent-guard: installed {hook}")
    return 0
