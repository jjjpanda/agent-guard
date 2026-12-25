import re
from contextlib import suppress

from ..gate.files import git
from . import db
from .config import repo_key, repo_root, resolve, same, state_dir, user
from .event import Event
from .state import load, session_file, update

SHOWN = 5
FULL = 100
LEVELS = (50, 25, 10)
LEFT = "agent-guard: {left}% of your context is left. Plan the rest to fit, save what a new chat would need to know, and stop taking new team tasks."
GOALS = f"SELECT g.id || ' ' || g.title FROM goals g WHERE {db.IN_GOAL} AND g.state = 'active' ORDER BY g.id"
TASKS = ("SELECT t.id || ' ' || t.title FROM tasks t JOIN goals g ON g.id = t.goal_id "
         "WHERE coalesce(t.task_repo, g.repo) = ? AND t.state = 'open' AND g.state = 'active' ORDER BY t.id")
AGENTS = ("SELECT a.name || ifnull(' on task ' || t.id, '') FROM agents a LEFT JOIN tasks t ON t.worker = a.name AND t.state = 'claimed' "
          "WHERE a.repo = ? AND a.caller IS NOT ? AND max(a.last_seen, ifnull(t.last_seen, '')) > datetime('now', '-1 hour') ORDER BY a.name")


def branch(root) -> str:
    out = git(root, "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain=v2", "--branch", timeout=2) or ""
    name = re.search(r"^# branch\.head (.+)", out, re.M)
    return name[1] + (", with unsaved changes" if re.search(r"^[^#]", out, re.M) else "") if name else ""


def listed(sql: str, *values) -> str:
    found = [text for (text,) in db.run(sql, *values)]
    more = [f"{len(found) - SHOWN} more"] if len(found) > SHOWN else []
    return "; ".join(found[:SHOWN] + more)


def start(cwd: str, caller: str) -> str:
    if not cwd:
        return ""
    lines = {"Folder": cwd}
    if root := repo_root(resolve(cwd, "")):
        repo = repo_key(root)
        lines |= {"Repo": "" if same(repo, cwd) else repo, "Branch": branch(root), "Active goals": listed(GOALS, repo, repo),
                  "Open tasks": listed(TASKS, repo), "Other agents in the last hour": listed(AGENTS, repo, caller)}
    return "\n".join(["agent-guard: where you are:", *(f"- {name}: {text}" for name, text in lines.items() if text)])


def reached(told: int, left: int) -> int:
    return min([FULL if left > told + 10 else told, *(level for level in LEVELS if left <= level)])


def left(app: str, session_id: str) -> int | None:
    session = re.sub(r"[^\w-]", "", session_id)
    with suppress(OSError, ValueError):
        return int((state_dir().parent / f"agent-events-{user()}" / f"{app}.{session}.context").read_text(encoding="utf-8"))
    return None


def context(event: Event) -> list[str]:
    if event.agent_id:
        return []
    if (percent := left(event.app, event.session_id)) is None:
        return []
    with suppress(OSError, ValueError):
        told = session_file(event.caller, "context")
        if reached(old := load(told, FULL), percent) != old:
            old = update(told, FULL, lambda now: reached(now, percent))
            if reached(old, percent) not in (old, FULL):
                return [LEFT.format(left=percent)]
    return []
