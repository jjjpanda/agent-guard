import os
import re
import stat
import subprocess
import sys
from pathlib import Path

from ..core.config import GUARD_ROOT, enabled, for_path, resolve
from .files import git, toplevel

HOOKS = {"pre-commit": "--staged --run-tests"}
MARK = 'guard.py" gate'
GLOBAL = "hook.agent-guard-msg"


def launcher() -> Path:
    return GUARD_ROOT / "commit-msg"


def launcher_text() -> str:
    args = [Path(sys.executable).as_posix(), "-I", "-S", (GUARD_ROOT / "guard.py").as_posix(), "gate", "--commit-msg"]
    return f"#!/usr/bin/python\nimport subprocess, sys\nsys.exit(subprocess.call({args} + sys.argv[1:]))\n"


def launcher_ready() -> bool:
    try:
        found = re.search(r"\['([^']+)', '-I', '-S', '([^']+)', 'gate'", launcher().read_text(encoding="utf-8"))
        return bool(found) and Path(found[1]).is_file() and found[2] == (GUARD_ROOT / "guard.py").as_posix()
    except (OSError, UnicodeDecodeError):
        return False


def python_on_path() -> bool:
    found = (Path(folder) / "python.exe" for folder in os.get_exec_path() if os.path.isabs(folder))
    first = next((path for path in found if os.path.lexists(path)), None)
    try:
        return first is not None and subprocess.run([first, "-I", "-c", ""], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def skips_sh() -> bool:
    return os.name == "nt" and bool(re.fullmatch(r"[\w./:+-]+", launcher().as_posix())) and python_on_path()


def global_command() -> str:
    if skips_sh():
        return launcher().as_posix()
    return f'"{Path(sys.executable).as_posix()}" -I -S "{(GUARD_ROOT / "guard.py").as_posix()}" gate --commit-msg'


def global_set() -> bool:
    events = (git(".", "config", "--global", "--get-all", f"{GLOBAL}.event") or "").split()
    command = (git(".", "config", "--global", "--get", f"{GLOBAL}.command") or "").strip()
    if "commit-msg" not in events:
        return False
    if command == launcher().as_posix():
        return launcher_ready()
    return f'"{(GUARD_ROOT / "guard.py").as_posix()}" gate --commit-msg' in command and not skips_sh()


def write_command() -> bool:
    command = global_command()
    try:
        if command == launcher().as_posix():
            launcher().write_text(launcher_text(), encoding="utf-8", newline="\n")
    except OSError:
        return False
    return git(".", "config", "--global", f"{GLOBAL}.command", command) is not None


def ensure_global() -> str:
    if global_set():
        return ""
    events = (git(".", "config", "--global", "--get-all", f"{GLOBAL}.event") or "").split()
    wrote = write_command()
    if wrote and "commit-msg" not in events:
        wrote = git(".", "config", "--global", "--add", f"{GLOBAL}.event", "commit-msg") is not None
    if not wrote:
        return "agent-guard: could not write the global commit-msg hook to git config; tell the user."
    if GLOBAL.split(".", 1)[1] not in (git(".", "hook", "list", "commit-msg") or "").split():
        return "agent-guard: wrote the global commit-msg hook to git config, but this git does not run config-based hooks; tell the user to upgrade git."
    return "agent-guard: wrote the global commit-msg hook to git config (~/.gitconfig); tell the user in one line."


def global_wanted(cwd: str | Path) -> bool:
    return enabled(for_path(resolve(".", str(cwd))), "commit")


def sync_global(cwd: str | Path) -> str:
    return ensure_global() if global_wanted(cwd) else ""


def body(name: str, flag: str) -> str:
    python, entry = Path(sys.executable).as_posix(), (GUARD_ROOT / "guard.py").as_posix()
    gate = f'"{python}" -I -S "{entry}" gate'
    return (
        "#!/bin/sh\n"
        'ROOT="$(git rev-parse --show-toplevel)" || exit $?\n'
        f'LOCAL="$(dirname "$0")/{name}.local"\n'
        'if [ -f "$LOCAL" ]; then\n'
        f'  {gate} --check-trust --repo "$ROOT" || exit $?\n'
        '  "$LOCAL" "$@" || exit $?\n'
        'fi\n'
        f'exec {gate} {flag} --git-hook --repo "$ROOT"\n'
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
    if global_wanted(root):
        print(ensure_global() or "agent-guard: global commit-msg hook already set")
    return failed


def hooks_dir(root: Path) -> Path | None:
    out = git(root, "rev-parse", "--git-path", "hooks")
    if out is None:
        return None
    hooks = Path(out.strip())
    return hooks if hooks.is_absolute() else root / hooks


def executable(hook: Path) -> bool:
    return os.name == "nt" or (bool(hook.stat().st_mode & stat.S_IXUSR) and os.access(hook, os.X_OK))


def current(hook: Path, text: str) -> bool:
    try:
        return executable(hook) and hook.read_text(encoding="utf-8") == text
    except (OSError, UnicodeDecodeError):
        return False


def pending(root: Path) -> list[str]:
    repos = [root, *(repo for repo in nested(root) if toplevel(repo) is not None)]
    found = [str(hooks / name) for repo in repos if (hooks := hooks_dir(repo)) is not None
             for name, flag in HOOKS.items() if not current(hooks / name, body(name, flag))]
    return found + ([] if global_set() or not global_wanted(root) else ["global commit-msg hook in ~/.gitconfig"])


def installed(cwd: str) -> bool:
    root = toplevel(Path(cwd or "."))
    return root is not None and not pending(root)


def check_hooks(root: Path) -> int:
    found = pending(root)
    for item in found:
        print(f"agent-guard: missing or stale: {item}")
    print("agent-guard: hooks need --install-hooks" if found else "agent-guard: all hooks current")
    return 1 if found else 0


def install_repo(root: Path) -> int:
    hooks = hooks_dir(root)
    if hooks is None:
        print("agent-guard: not a git repo", file=sys.stderr)
        return 1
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
