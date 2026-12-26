import argparse
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from .core import db, push
from .core.allow import guard_command
from .core.config import repo_key, resolve
from .gate.files import EMPTY, GitError, git, starts, toplevel
from .review import named

GOAL = re.compile(r"goal-([1-9][0-9]*)")


def required(root: Path, *args: str) -> str:
    result = git(root, *args)
    if result is None:
        raise ValueError(f"git {' '.join(args[:2])} failed")
    return result.strip()


def remote_branch(root: Path, remote: str, branch: str) -> bool:
    result = git(root, "ls-remote", "--heads", remote, f"refs/heads/{branch}", timeout=5)
    if result is None:
        raise ValueError(f"could not read {remote}'s branches; try again")
    return bool(result.strip())


def base(root: Path, remote: str, commit: str) -> str:
    found = starts(root, remote, commit)
    if not found:
        raise ValueError("there are no new commits to squash")
    if len(found) > 1:
        found = required(root, "merge-base", "--independent", *found).split()
    if len(found) > 1:
        raise ValueError("this branch holds separate histories from the remote, so there is no one commit to squash onto")
    return "" if found[0] == EMPTY else found[0]


def squash(root: Path, remote: str, name: str) -> None:
    branch = required(root, "branch", "--show-current")
    goal = GOAL.fullmatch(branch)
    if not goal:
        raise ValueError("check out a goal-<number> branch first")
    if required(root, "status", "--porcelain"):
        raise ValueError("the folder is not clean; save your work first")
    if not push.known(root, remote):
        raise ValueError(f"no remote named {remote}")
    if remote_branch(root, remote, branch):
        raise ValueError(f"{remote} already has {branch}; add new commits on top")
    key = repo_key(root)
    found = db.rows(f"SELECT g.title FROM goals g WHERE g.id = ? AND {db.IN_GOAL}", int(goal[1]), key, key)
    if not found:
        raise ValueError(f"there is no goal {goal[1]} for this repo")
    busy = db.rows("SELECT t.id, t.state FROM tasks t JOIN goals g ON g.id = t.goal_id "
                   f"WHERE g.id = ? AND {db.IN_GOAL} AND t.state IN ('claimed', 'done')",
                   int(goal[1]), key, key)
    if busy:
        raise ValueError("finish and merge the goal's tasks first: " + ", ".join(f"{t['id']} ({t['state']})" for t in busy))
    required(root, "fetch", "--prune", remote)
    old = required(root, "rev-parse", "HEAD")
    tree = required(root, "rev-parse", "HEAD^{tree}")
    start = base(root, remote, old)
    try:
        if start:
            required(root, "reset", "--soft", start)
        else:
            required(root, "update-ref", "-d", f"refs/heads/{branch}", old)
        result = subprocess.run(["git", "-C", str(root), "commit", "--allow-empty", "-m", found[0]["title"]],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise ValueError(f"commit failed: {result.stderr.strip() or result.stdout.strip()}")
    except (OSError, ValueError):
        required(root, "reset", "--soft", old)
        raise
    new = required(root, "rev-parse", "HEAD")
    same = tree == required(root, "rev-parse", "HEAD^{tree}")
    with db.opened() as con:
        con.execute("DELETE FROM checks WHERE repo = ? AND remote = ? AND commit_sha = ?", (key, remote, new))
        if same:
            con.execute("UPDATE reviews SET commit_sha = ? WHERE repo = ? AND remote = ? AND commit_sha = ?",
                        (new, key, remote, old))
    command = guard_command("gate", "--push", remote, "--repo", f'"{root.as_posix()}"')
    print(f"Squashed {branch} to {new[:7]}. Checks must run again.\nRun `{command}`.")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="guard.py squash", allow_abbrev=False)
    parser.add_argument("remote")
    parser.add_argument("--as", dest="name", type=named, required=True)
    parser.add_argument("--repo", default=".")
    args = parser.parse_args(argv)
    try:
        root = toplevel(resolve(args.repo, ""))
        if root is None:
            raise ValueError(f"{args.repo} is not inside a git repo")
        squash(root, args.remote, args.name)
    except (sqlite3.Error, OSError, ValueError, GitError) as error:
        print(f"agent-guard: {error}", file=sys.stderr)
        return 1
    return 0
