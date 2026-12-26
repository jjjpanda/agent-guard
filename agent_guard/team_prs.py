import sqlite3
import subprocess
from pathlib import Path

from .core import db
from .core.db import IN_GOAL
from .gate.files import git
from .worktrees import has_branch, make, place

USER = "user"
GH_LIMIT = 10
HUMAN = '.[] | select(.user.type == "User" and (.state != "APPROVED" or .body != "")) | .submitted_at // .created_at // empty'


def revive(goal: int, keep: int = 0) -> None:
    db.rows("UPDATE tasks SET state = 'back', worker = ?, note = 'Never finished before the goal ended' "
            "WHERE goal_id = ? AND state = 'open' AND id <> ?", USER, goal, keep)
    db.rows("UPDATE goals SET state = 'active' WHERE id = ? AND state = 'done'", goal)


def gh(repo: str, *args: str) -> list[str] | None:
    try:
        out = subprocess.run(["gh", *args], check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             cwd=repo, timeout=GH_LIMIT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if out.returncode else out.stdout.split()


def human_feedback(repo: str, branch: str) -> tuple[int, str] | None:
    numbers = gh(repo, "pr", "list", "--head", branch, "--state", "open", "--json", "number", "--jq", ".[].number")
    if not numbers:
        return None
    number, times = int(numbers[0]), []
    for path in (f"issues/{number}/comments", f"pulls/{number}/comments", f"pulls/{number}/reviews"):
        found = gh(repo, "api", f"repos/{{owner}}/{{repo}}/{path}", "--paginate", "--jq", HUMAN)
        if found is None:
            return None
        times += found
    return (number, max(times)) if times else None


def route_feedback(goal: dict, target: str, number: int, newest: str, add_tasks) -> None:
    key = (goal["id"], target)
    if db.rows("SELECT 1 FROM prs p JOIN tasks t ON t.id = p.task_id WHERE p.goal_id = ? AND p.repo = ? "
               "AND t.state IN ('open', 'claimed', 'done', 'back')", *key):
        return
    if not db.rows("INSERT INTO prs (goal_id, repo, number, seen) VALUES (?, ?, ?, ?) ON CONFLICT (goal_id, repo) DO UPDATE "
                   "SET number = excluded.number, seen = excluded.seen, task_id = NULL "
                   "WHERE number <> excluded.number OR seen < excluded.seen RETURNING number", *key, number, newest):
        return
    done_when = (f"Run the address-findings skill on PR #{number}. It needs HEAD at the PR's head, so if goal-{goal['id']} "
                 "has commits that the PR lacks, hand the task back. Commit the accepted fixes. Don't push.")
    item = (f"Address feedback on PR #{number}", done_when, None if target == goal["repo"] else target)
    try:
        make(target, place(target, "goal", goal["id"]), f"goal-{goal['id']}")
        task = add_tasks(goal["id"], [item])[0]
    except (sqlite3.Error, ValueError, OSError):
        db.rows("DELETE FROM prs WHERE goal_id = ? AND repo = ?", *key)
        raise
    db.rows("UPDATE prs SET task_id = ? WHERE goal_id = ? AND repo = ?", task, *key)
    db.rows("UPDATE goals SET needs_review = ? WHERE id = ?", f"New comment on PR #{number}, up to {newest}", goal["id"])
    if goal["state"] == "done":
        revive(goal["id"], task)


def check_prs(repo: str, goal_repos, add_tasks) -> None:
    for goal in db.rows(f"SELECT g.* FROM goals g WHERE {IN_GOAL} AND g.state <> 'stopped' ORDER BY g.id", repo, repo):
        branch = f"goal-{goal['id']}"
        for target in goal_repos(goal["id"]):
            if not Path(target).is_dir() or not has_branch(target, branch):
                continue
            if not (git(target, "for-each-ref", f"refs/remotes/*/{branch}") or "").strip():
                continue
            if found := human_feedback(target, branch):
                try:
                    route_feedback(goal, target, *found, add_tasks)
                except (sqlite3.Error, ValueError, OSError) as error:
                    print(f"PR #{found[0]} has human feedback, but no task was made: {error}")


def show_prs(goal: dict) -> None:
    for pr in db.rows("SELECT p.*, t.state FROM prs p JOIN tasks t ON t.id = p.task_id WHERE p.goal_id = ? ORDER BY p.repo", goal["id"]):
        where = f" (in {pr['repo']})" if pr["repo"] != goal["repo"] else ""
        print(f"  PR #{pr['number']}{where}: human feedback up to {pr['seen']} went to task {pr['task_id']}, {pr['state']}")
