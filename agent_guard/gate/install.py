import stat
import sys
from pathlib import Path

from ..core.config import GUARD_ROOT
from .files import git

HOOKS = {"pre-commit": "--staged", "commit-msg": '--commit-msg "$1"', "pre-push": "--run-tests"}
MARK = "agent-guard"


def body(name: str, flag: str) -> str:
    python, entry = Path(sys.executable).as_posix(), (GUARD_ROOT / "guard.py").as_posix()
    return (
        "#!/bin/sh\n"
        f'LOCAL="$(dirname "$0")/{name}.local"\n'
        'if [ -f "$LOCAL" ]; then "$LOCAL" "$@" || exit $?; fi\n'
        f'exec "{python}" -I -S "{entry}" gate {flag} --repo "$(git rev-parse --show-toplevel)"\n'
    )


def install(root: Path) -> int:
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
