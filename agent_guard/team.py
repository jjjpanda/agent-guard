import argparse
import json
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from . import drafts, review
from .core import db, mail, notes
from .core.allow import guard_command
from .core.config import GUARD_ROOT, draft, load, main_checkout, repo_key, resolve, same, trusted_repo
from .core.db import IN_GOAL
from .gate.files import git, toplevel
from .gate.tools import bounded, test_env
from .review import APPS, NAME

POLL = 3
WAIT = 1500
LONGEST = 3600
USER = "user"
WAKES = {"claude": 1500, "opencode": 1500, "antigravity": 1500}
SETUP_LIMIT = 900
GH_LIMIT = 10
HUMAN = '.[] | select(.user.type == "User" and (.state != "APPROVED" or .body != "")) | .submitted_at // .created_at // empty'
TASK = ("SELECT t.*, g.title AS goal, g.done_when AS goal_done, g.repo AS goal_repo, coalesce(t.task_repo, g.repo) AS repo, "
        "g.head, g.state AS goal_state "
        "FROM tasks t JOIN goals g ON g.id = t.goal_id ")
WORKED = ("EXISTS (SELECT 1 FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE "
          "(g.repo = r.repo OR EXISTS (SELECT 1 FROM tasks gt WHERE gt.goal_id = g.id AND gt.task_repo = r.repo)) "
          "AND (g.head = r.author OR r.branch = 'goal-' || g.id) AND instr(t.past || ' ' || ifnull(t.worker, ''), {me}))")
LATEST = ("NOT EXISTS (SELECT 1 FROM reviews n WHERE n.repo = {0}.repo AND n.remote = {0}.remote "
          "AND n.branch = {0}.branch AND n.id > {0}.id)")
NAME_AGE = "-2 hours"
OLD = (f"DELETE FROM agents WHERE name <> ? AND last_seen < datetime('now', '{NAME_AGE}') "
       "AND NOT EXISTS (SELECT 1 FROM goals WHERE head = agents.name AND state <> 'done') "
       "AND NOT EXISTS (SELECT 1 FROM tasks WHERE worker = agents.name AND state = 'claimed') "
       "AND NOT EXISTS (SELECT 1 FROM reviews WHERE agents.name IN (author, reviewer) AND result IS NULL "
       f"AND {db.NEWEST} AND {LATEST.format('reviews')})")
QUIET = "CAST(strftime('%s', 'now') - strftime('%s', max({})) AS INTEGER)"

PASS_ON = """You are {name}. Task {id} of goal {goal_id}: {title}

Do this task yourself by running the folder command below.
Only as a last resort, with the user's approval, start a fresh helper,
a new agent with a shell that sees none of this chat, and tell it only this:
  Run `{folder}` and do what it says.
If you do it yourself, then run `{leave}` and stop, and ask the user for a new chat. Don't take another task.

When the helper ends, check that the task is handed in or handed back: `{status}`
Run `{leave}` and stop if you have worked directly on a task, or under 50% context is left; only subagent-only workers keep going.
Only then take the next task: `{take}`"""

WORK = """You are {name}. Task {id} of goal {goal_id}: {title}

Folder: {folder}
Branch: task-{id}

Done when:
{done_when}

The goal: {goal}
{goal_done}
{note}
1. Work only in that folder. Use full paths or `git -C "{folder}"`, since a `cd` may not last.{again}
2. Commit there. You may undo your own work there freely. Files that Git ignores are deleted with the folder,
   so copy any result you need out of it, and say where in the next step.
3. Write what you did, and how you checked it, to {file}, in short, plain lines. Then run:
   `{done}`

Stuck? Do the parts you can, and ask the user if they are there. Save why in that file, and run:
   `{stuck}`
Only if nothing more can be done, or the task is too big, write why or how to split it, and run:
   `{back}`"""

MERGE = """To merge a task that is done, and drop its folder:
{merges}
  {merged}
To send it back, write why to {file}, and run:
  {free}"""


def command(root, *args) -> str:
    return guard_command("team", *args, "--repo", f'"{Path(root).as_posix()}"')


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


def drop(root, folder: Path, seen_from) -> list[str]:
    try:
        present = folder.exists()
        if present:
            run_git(root, "worktree", "remove", folder)
        if has_branch(root, folder.name):
            if not present:
                run_git(root, "worktree", "prune")
            run_git(seen_from, "branch", "-d", folder.name)
    except ValueError as error:
        return [f"Kept {folder.as_posix() if folder.exists() else 'branch ' + folder.name}: {error}"]
    return []


def seen(name: str, repo: str) -> None:
    db.rows("INSERT INTO agents (name, app, repo) VALUES (?, ?, ?) ON CONFLICT (name) DO UPDATE "
            "SET repo = excluded.repo, last_seen = CURRENT_TIMESTAMP", name, name.split("-")[0], repo)


def sign_in(name: str, repo: str) -> str:
    if name == USER:
        return name
    db.rows(OLD, name)
    if name not in APPS:
        seen(name, repo)
        return name
    while True:
        new = f"{name}-{secrets.token_hex(2)}"
        if db.rows("INSERT OR IGNORE INTO agents (name, app, repo) VALUES (?, ?, ?) RETURNING name", new, name, repo):
            print(f"You are {new}. Use that name after --as from now on.\n", flush=True)
            return new


def one_task(number: int) -> dict:
    found = db.rows(TASK + "WHERE t.id = ?", number)
    if not found:
        raise ValueError(f"there is no task {number}")
    return found[0]


def one_goal(number: int, repo: str, head: str = "") -> dict:
    found = db.rows(f"SELECT g.* FROM goals g WHERE g.id = ? AND {IN_GOAL}", number, repo, repo)
    if not found:
        raise ValueError(f"there is no goal {number} in {repo}")
    if head not in ("", USER, found[0]["head"]):
        raise ValueError(f"{found[0]['head']} is the head of goal {number}, not {head}")
    return found[0]


def goal_repos(goal: int, extra=()) -> list[str]:
    found = db.rows("SELECT repo FROM goals WHERE id = ? UNION SELECT task_repo FROM tasks WHERE goal_id = ? AND task_repo IS NOT NULL", goal, goal)
    return list(dict.fromkeys([*(row["repo"] for row in found), *extra]))


def nearby(repo: str, goals: list[dict]) -> tuple[list[str], str]:
    repos = list(dict.fromkeys([repo, *(target for found in goals for target in goal_repos(found["id"]))]))
    return repos, "(" + " OR ".join(["under(?, repo)"] * len(repos)) + ")"


def check_repo(raw: str, root: Path) -> str:
    target = toplevel(resolve(raw, str(root)))
    if target is None:
        raise ValueError(f"{raw} is not inside a git repo")
    if same(repo_key(target), GUARD_ROOT):
        raise ValueError(f"{raw} is the folder of the running guard; use a separate clone")
    if not (git(target, "rev-parse", "--verify", "-q", "HEAD") or "").strip():
        raise ValueError(f"{raw} has no commit yet")
    return repo_key(target)


def my_task(number: int, me: str) -> dict:
    task = one_task(number)
    if task["state"] != "claimed" or task["worker"] != me:
        raise ValueError(f"task {number} isn't yours any more. It is {task['state']}"
                         + (f", with {task['worker']}." if task["worker"] else ".") + " Run `team take` for the next one")
    return task


def head_task(number: int, repo: str, me: str, *states: str) -> dict:
    task = one_task(number)
    one_goal(task["goal_id"], repo, me)
    if task["state"] not in states:
        raise ValueError(f"task {number} is {task['state']}. This needs a task that is {' or '.join(states)}")
    return task


def change(task: dict, **fields) -> None:
    sets = ", ".join(f"{key} = ?" for key in fields)
    if not db.rows(f"UPDATE tasks SET {sets}, changed_at = CURRENT_TIMESTAMP WHERE id = ? AND state = ? AND worker IS ? RETURNING id",
                   *fields.values(), task["id"], task["state"], task["worker"]):
        raise ValueError(f"task {task['id']} just changed. Look at `team status`, and try again")


def reopen(task: dict, note: str | None = None) -> None:
    change(task, state="open", worker=None, past=f"{task['past']} {task['worker'] or ''}".strip(), note=note or task["note"])


def active(repo: str, head: str = "", watch: bool = False) -> bool:
    return bool(db.rows(f"SELECT 1 FROM goals g WHERE {db.in_goal(watch)} AND g.state = 'active' AND ? IN ('', g.head)", repo, repo, head))


def worked(repo: str, me: str, watch: bool = False) -> bool:
    return bool(db.rows(f"SELECT 1 FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE {db.in_goal(watch)} "
                        "AND instr(t.past || ' ' || ifnull(t.worker, ''), ?)", repo, repo, me))


def holding(me: str) -> dict | None:
    return next(iter(db.rows(TASK + "WHERE t.state = 'claimed' AND t.worker = ?", me)), None)


def claim(repo: str, me: str, number: int | None = None, watch: bool = False) -> dict | None:
    try:
        db.rows("UPDATE tasks SET state = 'claimed', worker = ?, changed_at = CURRENT_TIMESTAMP, last_seen = CURRENT_TIMESTAMP "
                "WHERE id = (SELECT t.id FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE t.state = 'open' AND g.state = 'active' "
                f"AND {db.at('coalesce(t.task_repo, g.repo)', watch)} AND ifnull(?, t.id) = t.id ORDER BY t.id LIMIT 1) RETURNING id",
                me, repo, number)
    except sqlite3.IntegrityError:
        pass
    return holding(me)


def claim_review(repo: str, me: str, watch: bool = False) -> int | None:
    begun = db.rows(f"SELECT id FROM reviews WHERE {db.at('repo', watch)} AND reviewer = ? AND result IS NULL AND {db.NEWEST} "
                    f"AND {LATEST.format('reviews')} ORDER BY id", repo, me)
    if begun:
        return begun[0]["id"]
    found = db.rows(f"SELECT id FROM reviews AS r WHERE {db.at('r.repo', watch)} AND r.reviewer IS NULL AND r.author <> ? "
                    f"AND NOT {WORKED.format(me='?')} AND {LATEST.format('r')} ORDER BY id", repo, me, me)
    return next((row["id"] for row in found if db.take_review(row["id"], me)), None)


def add_tasks(goal: int, items: list[tuple[str, str, str | None]], replacing: dict | None = None) -> list[int]:
    new_repos = list(dict.fromkeys(target for _, _, target in items if target))
    known, repos = goal_repos(goal), goal_repos(goal, new_repos)
    created = []
    try:
        for target in new_repos:
            folder = place(target, "goal", goal)
            if target not in known:
                if has_branch(target, folder.name):
                    raise ValueError(f"{target} already has a branch {folder.name} from other work. Ask the user to rename or delete it")
                created.append((target, folder))
            make(target, folder, run_git(target, "rev-parse", "HEAD"))
        start = max(used(target, "task") for target in repos)
        with db.opened() as con:
            if replacing and not con.execute(
                "UPDATE tasks SET state = 'split', changed_at = CURRENT_TIMESTAMP WHERE id = ? AND state = ? AND worker IS ? RETURNING id",
                (replacing["id"], replacing["state"], replacing["worker"]),
            ).fetchone():
                raise ValueError(f"task {replacing['id']} just changed. Look at `team status`, and try again")
            return [con.execute("INSERT INTO tasks (id, goal_id, title, done_when, task_repo) "
                                "VALUES (max(?, (SELECT ifnull(max(id), 0) FROM tasks)) + 1, ?, ?, ?, ?) RETURNING id",
                                (start, goal, title, done_when, target)).fetchone()[0]
                    for title, done_when, target in items]
    except (sqlite3.Error, ValueError, OSError):
        for target, folder in created:
            drop(target, folder, target)
        raise


def used(root, kind: str) -> int:
    names = (git(root, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{kind}-*") or "").split()
    return max((int(m[1]) for name in names if (m := re.fullmatch(rf"{kind}-(\d{{1,9}})", name))), default=0)


def valid_item(item) -> bool:
    if not isinstance(item, dict):
        return False
    if not all(isinstance(item.get(key), str) and item[key].strip() for key in ("title", "done_when")):
        return False
    repo = item.get("repo")
    return repo is None or (isinstance(repo, str) and bool(repo.strip()))


def task_list(root: Path, path: str, goal_repo: str, default_repo: str) -> list[tuple[str, str, str | None]]:
    found = json.loads(drafts.contents(path))
    if not isinstance(found, list) or not found or not all(valid_item(item) for item in found):
        raise ValueError(f'{path} must hold a JSON list such as [{{"title": "...", "done_when": "..."}}]')
    items = []
    for item in found:
        target = check_repo(item["repo"].strip(), root) if item.get("repo") else default_repo
        items.append((item["title"].strip(), item["done_when"].strip(), None if target == goal_repo else target))
    drafts.check(root, path, {f"Task {k} in the list:": f"{title}\n\n{done_when}" for k, (title, done_when, _) in enumerate(items, 1)})
    return items


def head_tasks(repo: str, me: str, *states: str) -> list[dict]:
    return [task for task in db.rows(TASK + f"WHERE {IN_GOAL} AND g.head = ? AND g.state = 'active' ORDER BY t.id", repo, repo, me)
            if task["state"] in states]


def tell_head(repo: str, me: str) -> None:
    if me == USER:
        return
    for task in head_tasks(repo, me, "done", "back"):
        print(f"Waiting for you: task {task['id']} was handed {'in' if task['state'] == 'done' else 'back'}.")
    print(f"Next, look at everything: `{command(repo, 'status', '--as', me)}`")


def next_wait(app: str) -> str:
    if app in WAKES:
        return "Run this in the background. You are told when it ends:"
    return f"Run this next, and give it {WAIT} seconds or more to end:"


def wait_command(repo: str, me: str, verb: str) -> str:
    app = me.split("-")[0]
    seconds = WAKES.get(app, WAIT)
    return f"{next_wait(app)}\n  `{command(repo, verb, '--as', me, '--wait', seconds)}`"


def pause(end: float, me: str, repo: str) -> None:
    time.sleep(max(0, min(POLL, end - time.monotonic())))
    seen(me, repo)


def idle(me: str) -> int:
    return db.rows("UPDATE agents SET idle_since = ifnull(idle_since, CURRENT_TIMESTAMP) WHERE name = ? "
                   f"RETURNING {QUIET.format('idle_since, idle_since')} AS seconds", me)[0]["seconds"]


def not_idle(me: str) -> None:
    db.rows("UPDATE agents SET idle_since = NULL WHERE name = ?", me)


def stop_or_wait(root: Path, me: str, live, ended: bool, limit: int, late: bool) -> None:
    if ended or late:
        leave(root, argparse.Namespace(name=me))
    if ended:
        print("The goal has ended. Stop here, and tell the user.")
    elif late:
        print(f"You had nothing to do for {ago(limit)}, so your time is up. Stop here, and tell the user.\n"
              f"If they want you to keep waiting, run: `{command(root, 'take', '--as', me)}`")
    else:
        print("Nothing to take yet." if live else "No goal is active here yet.")
        print(wait_command(root, me, "take"))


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


def hand_over(task: dict, me: str, take_repo: Path | str | None = None) -> None:
    print(PASS_ON.format(**task | {"name": me, "folder": command(task["repo"], "folder", task["id"], "--as", me),
                                  "status": command(task["repo"], "status", "--as", me),
                                  "leave": command(take_repo or task["repo"], "leave", "--as", me),
                                  "take": command(take_repo or task["repo"], "take", "--as", me)}))


def folder(root: Path, args: argparse.Namespace) -> None:
    me = args.name
    task = my_task(args.task, me)
    root, number = Path(task["repo"]), task["id"]
    folder, file = place(root, "task", number), quoted(draft(me))
    forms = {key: command(root, verb, number, file, "--as", me)
             for key, verb in (("done", "done"), ("stuck", "note"), ("back", "back"))}
    try:
        new = make(root, folder, f"goal-{task['goal_id']}")
    except (ValueError, OSError) as error:
        raise ValueError(f"{error}\nTask {number} is still yours. Run this again or ask the user:\n"
                         f"  `{command(root, 'folder', number, '--as', me)}`\n"
                         f"To hand it back, write why in {file} and run:\n  `{forms['back']}`") from error
    again = (f" It holds earlier work. If you haven't yet, first run `git -C \"{folder.as_posix()}\" merge --no-edit goal-{task['goal_id']}`."
             if task["past"] else "")
    print(WORK.format(**task | forms | {"name": me, "folder": folder.as_posix(), "file": file, "again": again,
                                        "note": f"\nNote from before:\n{task['note']}\n" if task["note"] else ""}), flush=True)
    set_up(folder, root, new)


def low_context(me: str) -> int | None:
    found = db.rows("SELECT app, caller FROM agents WHERE name = ? AND caller IS NOT NULL", me)
    if not found:
        return None
    left = notes.left(found[0]["app"], found[0]["caller"])
    return left if left is not None and left < 50 else None


def give_review(root: Path, me: str, number: int, watch: bool) -> None:
    not_idle(me)
    review.pass_on(Path(db.review(number)["repo"]) if watch else root, me, number)
    print("\nStop after this review if you have worked directly on a task, or under 50% context is left.")
    print(f"Before stopping, run `{command(root, 'leave', '--as', me)}`.")
    print(f"Only subagent-only workers take the next task: `{command(root, 'take', '--as', me)}`")


def next_work(root: Path, repo: str, me: str, want: int | None, watch: bool) -> bool:
    if task := holding(me):
        if want not in (None, task["id"]):
            print(f"You already hold task {task['id']}. Finish it, or hand it back, before you take another.\n")
        not_idle(me)
        hand_over(task, me, root if watch else None)
        return True
    if (left := low_context(me)) is not None:
        leave(root, argparse.Namespace(name=me))
        print(f"Only {left}% of your context is left. Stop here, and ask the user for a new chat.")
        return True
    if task := claim(repo, me, want, watch=watch):
        not_idle(me)
        hand_over(task, me, root if watch else None)
        return True
    if want:
        task = one_task(want)
        raise ValueError(f"task {want} can't be taken. It is {task['state']}, and its goal is {task['goal_state']}, in {task['repo']}")
    if number := claim_review(repo, me, watch=watch):
        give_review(root, me, number, watch)
        return True
    return False


def take(root: Path, args: argparse.Namespace) -> None:
    me, repo, wait = args.name, repo_key(root), 0 if args.new else args.wait
    watch = toplevel(root) is None
    limit = load(root)["worker_idle_limit"]
    stop, began = time.monotonic() + limit - idle(me), active(repo, watch=watch) or worked(repo, me, watch=watch)
    end = min(stop, time.monotonic() + wait)
    while True:
        if next_work(root, repo, me, args.task, watch):
            return
        live = active(repo, watch=watch)
        if letter := mail.for_name(me):
            print(letter)
            break
        if (began and not live) or time.monotonic() >= end:
            break
        began = live
        pause(end, me, repo)
    stop_or_wait(root, me, live, bool(began and not live), limit, time.monotonic() >= stop)


def done(root: Path, args: argparse.Namespace) -> None:
    task = my_task(args.task, args.name)
    folder = place(task["repo"], "task", task["id"])
    branch = run_git(folder, "branch", "--show-current") if folder.is_dir() else ""
    if branch != folder.name:
        raise ValueError(f"{folder.as_posix()} must have branch {folder.name} checked out, with your work on it")
    if unsaved := run_git(folder, "status", "--porcelain"):
        raise ValueError(f"{folder.as_posix()} has unsaved work. Commit it or undo it, then run this again:\n{unsaved}")
    change(task, state="done", result=drafts.text(root, args.file))
    drafts.drop(args.file)
    print(f"Task {task['id']} is handed in. Stop here.")


def note(root: Path, args: argparse.Namespace) -> None:
    change(my_task(args.task, args.name), note=drafts.text(root, args.file))
    drafts.drop(args.file)
    print(f"Saved. Task {args.task} is still yours. Do the parts you can. If nothing is left to do, write why in {quoted(draft(args.name))} and run:\n"
          f"  `{command(root, 'back', args.task, quoted(draft(args.name)), '--as', args.name)}`")


def back(root: Path, args: argparse.Namespace) -> None:
    change(my_task(args.task, args.name), state="back", note=drafts.text(root, args.file))
    drafts.drop(args.file)
    print(f"Task {args.task} is handed back. Stop here.")


def goal(root: Path, args: argparse.Namespace) -> None:
    repo, me = repo_key(root), args.name
    if same(repo, GUARD_ROOT):
        raise ValueError("this folder is the guard that is running now, so agents can't edit it. Work in a separate clone")
    if not args.file:
        file = quoted(draft(me))
        print(f"Write the goal to {file}, in short, plain lines: its title on the first line, and what done means below.\nThen run:\n"
              f"  `{command(root, 'goal', file, '--as', me)}`")
        return
    title, _, done_when = drafts.text(root, args.file).partition("\n")
    if not done_when.strip():
        raise ValueError(f"{args.file} needs the goal on its first line, and what done means below it")
    commit = (git(root, "rev-parse", "--verify", "-q", "HEAD") or "").strip()
    if not commit:
        raise ValueError(f"{root} has no commit yet")
    number = db.rows("INSERT INTO goals (id, title, done_when, repo, head) VALUES (max(?, (SELECT ifnull(max(id), 0) FROM goals)) + 1, "
                     "?, ?, ?, ?) RETURNING id", used(root, "goal"), title.strip(), done_when.strip(), repo, me)[0]["id"]
    folder = place(repo, "goal", number)
    try:
        make(repo, folder, commit)
    except (ValueError, OSError):
        db.rows("DELETE FROM goals WHERE id = ?", number)
        raise
    drafts.drop(args.file)
    file = quoted(draft(me, "json"))
    print(f"Goal {number} is saved. You are its head.\nFolder: {folder.as_posix()}\nBranch: goal-{number}, from {commit[:7]}")
    if git(root, "status", "--porcelain"):
        print(f"Unsaved changes in {root.as_posix()} are not in it.")
    print(f"Next, write its tasks to {file}, in short, plain lines, as a JSON list:\n"
          '  [{"title": "...", "done_when": "..."}]\nFor work in another repo, add "repo": "<path>" to that task.\nThen run:\n'
          f"  `{command(repo, 'tasks', number, file, '--as', me)}`")


def tasks(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    found = one_goal(args.goal, repo, args.name)
    if found["state"] == "done":
        raise ValueError(f"goal {args.goal} is done")
    items = task_list(root, args.file, found["repo"], found["repo"])
    added = add_tasks(args.goal, items)
    drafts.drop(args.file)
    takes = "\n".join(f"  `{command(target, 'take', '--as', '<app>')}`" for target in dict.fromkeys(item[2] or found["repo"] for item in items))
    print(f"Added task {', '.join(map(str, added))}. Agents in any app can take them:\n{takes}")
    print("Wait for existing workers. Only as a last resort, with the user's approval, start a sub-agent.")
    if args.name != USER:
        print(f"You can take one too. To wait for results instead:\n{wait_command(repo, args.name, 'status')}")


def split(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    task = head_task(args.task, repo, args.name, "back")
    items = task_list(root, args.file, task["goal_repo"], task["repo"])
    added = add_tasks(task["goal_id"], items, replacing=task)
    drafts.drop(args.file)
    print(f"Task {args.task} became task {', '.join(map(str, added))}. "
          f"Its own work, if any, stays on branch task-{args.task}.")
    tell_head(repo, args.name)


def merged(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    task = head_task(args.task, repo, args.name, "done", "merged")
    task_repo = task["repo"]
    folder, branch = place(task_repo, "goal", task["goal_id"]), f"task-{args.task}"
    if task["state"] == "done":
        if git(task_repo, "merge-base", "--is-ancestor", f"refs/heads/{branch}", f"refs/heads/{folder.name}") is None:
            raise ValueError(f"{branch} is not merged into {folder.name}. First run `git -C \"{folder.as_posix()}\" merge --no-edit {branch}`")
        change(task, state="merged")
    print("\n".join([f"Task {args.task} is merged.", *drop(task_repo, place(task_repo, "task", args.task), folder)]))
    tell_head(repo, args.name)


def free(root: Path, args: argparse.Namespace) -> None:
    reopen(head_task(args.task, repo_key(root), args.name, "claimed", "done", "back"), drafts.text(root, args.file) if args.file else None)
    if args.file:
        drafts.drop(args.file)
    print(f"Task {args.task} is open again. The next worker gets its folder as it is.")
    tell_head(repo_key(root), args.name)


def leave(root: Path, args: argparse.Namespace) -> None:
    with db.opened() as con:
        tasks = con.execute("UPDATE tasks SET state = 'open', past = trim(past || ' ' || worker), worker = NULL, "
                            "changed_at = CURRENT_TIMESTAMP WHERE state = 'claimed' AND worker = ? RETURNING id", (args.name,)).fetchall()
        con.execute("UPDATE reviews SET reviewer = NULL, changed_at = CURRENT_TIMESTAMP WHERE reviewer = ? AND result IS NULL", (args.name,))
        con.execute("DELETE FROM agents WHERE name = ?", (args.name,))
    for task in tasks:
        print(f"Task {task[0]} is open again. Its folder is kept.")
    print(f"{args.name} has left the worker queue.")


def clear(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    goals = db.rows(f"SELECT g.id FROM goals g WHERE {IN_GOAL} AND ? IN ('{USER}', g.head) AND g.state <> 'done'", repo, repo, args.name)
    if not goals and args.name != USER:
        raise ValueError(f"{args.name} is not the head of a goal here")
    if task := holding(args.agent):
        reopen(head_task(task["id"], task["repo"] if args.name == USER else repo, args.name, "claimed"))
        print(f"Task {task['id']} is open again.")
    repos, here = nearby(repo, goals)
    if not db.rows(f"DELETE FROM agents WHERE name = ? AND {here} RETURNING name", args.agent, *repos) and not task:
        raise ValueError(f"there is no agent {args.agent} in {repo}")
    print(f"{args.agent} is cleared.")
    tell_head(repo, args.name)


def stop(root: Path, args: argparse.Namespace) -> None:
    if one_goal(args.goal, repo_key(root), args.name)["state"] == "done":
        raise ValueError(f"goal {args.goal} is done")
    db.rows("UPDATE goals SET state = 'stopped' WHERE id = ?", args.goal)
    print(f"Goal {args.goal} is stopped. Nobody can take its tasks. Tasks already taken can still be handed in.\n"
          f"Only the user can start it again: `{command(repo_key(root), 'start', args.goal)}`")


def start(root: Path, args: argparse.Namespace) -> None:
    if one_goal(args.goal, repo_key(root))["state"] != "stopped":
        raise ValueError(f"goal {args.goal} is not stopped")
    db.rows("UPDATE goals SET state = 'active' WHERE id = ?", args.goal)
    print(f"Goal {args.goal} is active again.")


def handoff(root: Path, args: argparse.Namespace) -> None:
    one_goal(args.goal, repo_key(root), args.name)
    db.save_handoff(args.goal, args.name, drafts.text(root, args.file))
    drafts.drop(args.file)
    print(f"Goal {args.goal}: Needs lead. Handoff saved. Ask the user: `{command(repo_key(root), 'head', args.goal, '<agent>')}`")


def head(root: Path, args: argparse.Namespace) -> None:
    one_goal(args.goal, repo_key(root))
    db.rows("UPDATE goals SET head = ? WHERE id = ?", args.agent, args.goal)
    print(f"{args.agent} is now the head of goal {args.goal}. Tell it to run:\n  `{command(repo_key(root), 'status', '--as', args.agent)}`")


def kept_elsewhere(repo: str, name: str) -> bool:
    refs = (git(repo, "for-each-ref", "--contains", f"refs/heads/{name}", "--format=%(refname)", "refs/heads", "refs/remotes") or "").split()
    return any(ref != f"refs/heads/{name}" and not re.fullmatch(r"refs/heads/task-\d+", ref) for ref in refs)


def finish(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    one_goal(args.goal, repo, args.name)
    found = db.rows("SELECT t.id, t.state, coalesce(t.task_repo, g.repo) AS repo FROM tasks t JOIN goals g ON g.id = t.goal_id "
                    "WHERE t.goal_id = ? ORDER BY t.id", args.goal)
    if busy := [f"task {task['id']} is {task['state']}" for task in found if task["state"] in ("claimed", "done")]:
        raise ValueError(f"goal {args.goal} still has work: {', '.join(busy)}. Merge it, or open the task again with `team free`")
    db.rows("UPDATE goals SET state = 'done' WHERE id = ?", args.goal)
    print(f"Goal {args.goal} is done.")
    for task in found:
        if task["state"] in ("open", "back"):
            print(f"Task {task['id']} was never finished.")
        goal_folder = place(task["repo"], "goal", args.goal)
        seen_from = goal_folder if goal_folder.is_dir() else task["repo"]
        for line in drop(task["repo"], place(task["repo"], "task", task["id"]), seen_from):
            print(line)
    kept = False
    for target in goal_repos(args.goal):
        folder = place(target, "goal", args.goal)
        if has_branch(target, folder.name) and not kept_elsewhere(target, folder.name):
            kept = True
            where = f", in {folder.as_posix()}" if folder.exists() else ""
            print(f"Its work is on branch {folder.name}{where}. Open a PR from there, then stop. Don't chain merge or `team finish`.")
        else:
            for line in drop(target, folder, target):
                print(line)
    if kept:
        print(f"After the user merges, drop the folder:\n  `{command(repo, 'finish', args.goal, '--as', args.name)}`")


def ago(seconds: int) -> str:
    return f"{seconds} s" if seconds < 120 else f"{seconds // 60} min" if seconds < 7200 else f"{seconds // 3600} h"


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


def route_feedback(goal: dict, target: str, number: int, newest: str) -> None:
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
        task = add_tasks(goal["id"], [item])[0]
    except (sqlite3.Error, ValueError, OSError):
        db.rows("DELETE FROM prs WHERE goal_id = ? AND repo = ?", *key)
        raise
    db.rows("UPDATE prs SET task_id = ? WHERE goal_id = ? AND repo = ?", task, *key)
    if goal["state"] == "done":
        db.rows("UPDATE tasks SET state = 'back', worker = ?, note = 'Never finished before the goal ended' "
                "WHERE goal_id = ? AND state = 'open' AND id <> ?", USER, goal["id"], task)
        db.rows("UPDATE goals SET state = 'active' WHERE id = ? AND state = 'done'", goal["id"])


def check_prs(repo: str) -> None:
    for goal in db.rows(f"SELECT g.* FROM goals g WHERE {IN_GOAL} AND g.state <> 'stopped' ORDER BY g.id", repo, repo):
        branch = f"goal-{goal['id']}"
        for target in goal_repos(goal["id"]):
            if not Path(target).is_dir() or not has_branch(target, branch):
                continue
            if not (git(target, "for-each-ref", f"refs/remotes/*/{branch}") or "").strip():
                continue
            if found := human_feedback(target, branch):
                try:
                    route_feedback(goal, target, *found)
                except (sqlite3.Error, ValueError, OSError) as error:
                    print(f"PR #{found[0]} has human feedback, but no task was made: {error}")


def show_prs(goal: dict) -> None:
    for pr in db.rows("SELECT p.*, t.state FROM prs p JOIN tasks t ON t.id = p.task_id WHERE p.goal_id = ? ORDER BY p.repo", goal["id"]):
        where = f" (in {pr['repo']})" if pr["repo"] != goal["repo"] else ""
        print(f"  PR #{pr['number']}{where}: human feedback up to {pr['seen']} went to task {pr['task_id']}, {pr['state']}")


def show_task(task: dict) -> None:
    who = f" by {task['worker']}" if task["worker"] else ""
    where = f" (in {task['repo']})" if task["repo"] != task["goal_repo"] else ""
    print(f"  Task {task['id']}, {task['state']}{who}{where}: {task['title']}")
    if task["state"] == "claimed":
        print(f"    Quiet for {ago(task['quiet'])}. Folder: {place(task['repo'], 'task', task['id']).as_posix()}")
    if task["state"] in ("open", "claimed", "back") and task["note"]:
        print(f"    Note: {task['note']}")
    if task["state"] == "done":
        print(f"    Result: {task['result']}")


def show(repo: str, me: str) -> None:
    goals = db.rows(f"SELECT g.* FROM goals g WHERE {IN_GOAL} AND g.state <> 'done' ORDER BY g.id", repo, repo)
    for found in goals:
        folder = place(found["repo"], "goal", found["id"])
        lead = f"head {found['head']}" if found["head"] else "Needs lead"
        print(f"Goal {found['id']}, {found['state']}, {lead}: {found['title']}\n  Folder: {folder.as_posix()}")
        if found["handoff"]:
            print(f"  Handoff: {found['handoff']}")
        show_prs(found)
        times = "ifnull(t.last_seen, t.changed_at), t.changed_at, ifnull((SELECT last_seen FROM agents WHERE name = t.worker), t.changed_at)"
        for task in db.rows(TASK.replace("SELECT t.*", f"SELECT t.*, {QUIET.format(times)} AS quiet") + "WHERE g.id = ? ORDER BY t.id", found["id"]):
            show_task(task)
        if found["head"] == me:
            merges = "\n".join(f'  git -C "{place(target, "goal", found["id"]).as_posix()}" merge --no-edit task-<number>'
                               for target in goal_repos(found["id"]))
            print(MERGE.format(merges=merges, merged=command(repo, "merged", "<number>", "--as", me),
                               free=command(repo, "free", "<number>", quoted(draft(me)), "--as", me), file=quoted(draft(me))))
    if not goals:
        print("No goal is open here.")
    repos, here = nearby(repo, goals)
    held = "(SELECT id FROM tasks WHERE state = 'claimed' AND worker = agents.name)"
    for agent in db.rows(f"SELECT name, {held} AS task, {QUIET.format('last_seen, last_seen')} AS quiet FROM agents WHERE {here} "
                         f"AND (last_seen > datetime('now', '{NAME_AGE}') OR {held}) ORDER BY name", *repos):
        print(f"{agent['name']}: {'working on task ' + str(agent['task']) if agent['task'] else 'ready'}, last command {ago(agent['quiet'])} ago")


def news(repo: str, me: str) -> dict:
    return {task["id"]: (task["state"] == "back", task["note"]) for task in
            db.rows(TASK + f"WHERE {IN_GOAL} AND g.head = ? AND g.state = 'active'", repo, repo, me)}


def told(before: dict, now: dict) -> bool:
    return any((is_back, text) != before.get(number, (False, None)) and (is_back or text) for number, (is_back, text) in now.items())


def status(root: Path, args: argparse.Namespace) -> None:
    me, repo = args.name, repo_key(root)
    check_prs(repo)
    end, before = time.monotonic() + args.wait, news(repo, me)
    if letter := mail.for_name(me):
        print(letter)
    else:
        while time.monotonic() < end and head_tasks(repo, me, "open", "claimed") and not told(before, news(repo, me)):
            if head_tasks(repo, me, "done"):
                break
            if letter := mail.for_name(me):
                print(letter)
                break
            pause(end, me, repo)
    show(repo, me)
    if head_tasks(repo, me, "open", "claimed"):
        print(f"\nTo wait for news: {wait_command(repo, me, 'status')}")
    elif active(repo, me) and not head_tasks(repo, me, "done", "back"):
        print(f"\nNo task is left. Add more, or if the goal is met, end it:\n  `{command(repo, 'finish', '<goal>', '--as', me)}`"
              "\nIf you open a PR, stop there. Don't chain merge or `team finish`.")


def agent_name(name: str) -> str:
    if name not in APPS and not NAME.fullmatch(name):
        raise argparse.ArgumentTypeError(f"use your app ({', '.join(APPS)}), or the name you were given")
    return name


def agent_or_user(name: str) -> str:
    return name if name == USER else agent_name(name)


def full_name(name: str) -> str:
    if not NAME.fullmatch(name):
        raise argparse.ArgumentTypeError("use a full name, such as codex-7f3a. `team status` lists them")
    return name


def seconds(text: str) -> int:
    return max(0, min(LONGEST, int(text)))


COMMANDS = {
    "status": (status, "wait"), "goal": (goal, "file?"), "tasks": (tasks, "goal", "file"), "split": (split, "task", "file"),
    "merged": (merged, "task"), "free": (free, "task", "file?"), "clear": (clear, "agent"), "stop": (stop, "goal"),
    "finish": (finish, "goal"), "take": (take, "task?", "wait"), "folder": (folder, "task"),
    "done": (done, "task", "file"), "note": (note, "task", "file"), "back": (back, "task", "file"),
    "start": (start, "goal"), "head": (head, "goal", "agent"), "handoff": (handoff, "goal", "file"), "leave": (leave,),
}
AS_USER = {"clear", "free", "stop", "finish", "tasks"}
TYPES = {"goal": int, "task": int, "agent": full_name, "file": str}


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="guard.py team", description="share a goal between agents in any app", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (run, *inputs) in COMMANDS.items():
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.set_defaults(run=run)
        sub.add_argument("--repo", default=".", help="repo path (default: cwd)")
        sub.add_argument("--as", dest="name", type=agent_or_user if name in AS_USER else agent_name, required=name not in ("start", "head"),
                         help="your app, or the name you were given")
        for key in inputs:
            if key == "wait":
                sub.add_argument("--wait", type=seconds, default=0, metavar="SECONDS")
            else:
                sub.add_argument(key.rstrip("?"), type=TYPES[key.rstrip("?")], nargs="?" if key.endswith("?") else None)
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        path = Path(resolve(args.repo, ""))
        root = toplevel(path)
        if root is None:
            if args.command not in ("take", "leave") or not path.is_dir():
                raise ValueError(f"{args.repo} is not {'a folder or ' if args.command == 'take' else ''}inside a git repo")
            root = path
        args.new = args.name in APPS
        args.name = sign_in(args.name, repo_key(root)) if args.name else ""
        args.run(root, args)
    except drafts.Missed as missed:
        print(f"agent-guard: {missed}\n  `{drafts.again('team', argv, args.name)}`", file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError, ValueError) as error:
        print(f"agent-guard: {error}", file=sys.stderr)
        return 1
    return 0
