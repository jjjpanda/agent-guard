import re
import subprocess
from pathlib import Path

from .core.config import load, main_checkout, same, trusted_repo
from .gate.files import git
from .gate.tools import bounded, test_env

SETUP_LIMIT = 900


def quoted(path) -> str:
    return f'"{Path(path).as_posix()}"'


def run_git(root, *args) -> str:
    out = subprocess.run(["git", "-C", str(root), *map(str, args)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode:
        raise ValueError(f"git {' '.join(map(str, args[:2]))} failed: {(out.stderr or out.stdout).strip()}")
    return out.stdout.strip()


def place(root, kind: str, number: int) -> Path:
    return Path(root) / ".worktrees" / f"{kind}-{number}"


def has_branch(root, name: str) -> bool:
    return git(root, "rev-parse", "--verify", "-q", f"refs/heads/{name}") is not None


def ignore_folder(root) -> None:
    path = Path(root) / run_git(root, "rev-parse", "--git-path", "info/exclude")
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if "/.worktrees/" not in text.splitlines():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + ("\n" if text and not text.endswith("\n") else "") + "/.worktrees/\n", encoding="utf-8")


def make(root, folder: Path, start: str) -> bool:
    main = main_checkout(folder)
    if main and same(main, root):
        return False
    ignore_folder(root)
    run_git(root, "worktree", "prune")
    known = has_branch(root, folder.name)
    run_git(root, "worktree", "add", *([folder, folder.name] if known else ["--no-track", "-b", folder.name, folder, start]))
    return True


def remove(root, folder: Path) -> None:
    try:
        run_git(root, "worktree", "remove", folder)
    except ValueError:
        if not (folder / ".gitmodules").is_file():
            raise
        if (run_git(folder, "status", "--porcelain", "--ignore-submodules=none")
                or run_git(folder, "submodule", "--quiet", "foreach", "--recursive", "git rev-list --all --not --remotes")):
            raise ValueError("it has unsaved work, or a submodule has work that is not on its remote") from None
        run_git(root, "worktree", "remove", "--force", folder)


def drop(root, folder: Path, seen_from) -> list[str]:
    try:
        present = folder.exists()
        if present:
            remove(root, folder)
        if has_branch(root, folder.name):
            if not present:
                run_git(root, "worktree", "prune")
            run_git(seen_from, "branch", "-d", folder.name)
    except ValueError as error:
        return [f"Kept {folder.as_posix() if folder.exists() else 'branch ' + folder.name}: {error}"]
    return []


def used(root, kind: str) -> int:
    names = (git(root, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{kind}-*") or "").split()
    return max((int(m[1]) for name in names if (m := re.fullmatch(rf"{kind}-(\d{{1,9}})", name))), default=0)


def kept_elsewhere(repo: str, name: str) -> bool:
    refs = (git(repo, "for-each-ref", "--contains", f"refs/heads/{name}", "--format=%(refname)", "refs/heads", "refs/remotes") or "").split()
    return any(ref != f"refs/heads/{name}" and not re.fullmatch(r"refs/heads/task-\d+", ref) for ref in refs)


def set_up(folder: Path, root: Path, new: bool) -> None:
    if (root / ".env").exists() and not (folder / ".env").exists():
        print("\nThe main folder has a .env, and this one doesn't. It is never copied. If you need it, ask the user.")
    cfg = load(folder)
    if not new:
        print(f"\nIf the setup was cut short, run it there: `{cfg['setup_command']}`" if cfg["setup_command"] else "")
    elif not cfg["setup_command"]:
        print("\nFiles that Git doesn't save, such as installed packages, are missing here. Install what you need.")
    elif not trusted_repo(cfg):
        print(f"\nThis repo isn't trusted, so its setup was not run. Look at it, then run it yourself: `{cfg['setup_command']}`")
    else:
        print(f"\nSetting up the folder with `{cfg['setup_command']}`", flush=True)
        code = bounded(cfg["setup_command"], folder, SETUP_LIMIT, test_env(folder))
        print("Setup is done." if code == 0 else f"Setup {'ran too long' if code is None else f'failed with exit code {code}'}. "
              "The task is still yours. Fix it, or set up what you need by hand.")
