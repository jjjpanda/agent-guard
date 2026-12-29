import argparse
import json
import secrets
import sqlite3
import sys
import time
from pathlib import Path

from . import drafts, review
from .core import db, mail, notes
from .core.allow import guard_command
from .core.config import GUARD_ROOT, draft, for_path, linked_roots, load, repo_key, resolve, same
from .core.db import IN_GOAL
from .gate import file_checks
from .gate.files import git, new_since, toplevel
from .review import APPS, NAME
from .team_prs import USER, check_prs, revive, show_prs
from .team_text import MERGE, NO_TASK, PASS_ON, STOP, WORK
from .worktrees import drop, has_branch, kept_elsewhere, make, place, quoted, run_git, set_up, used

POLL = 3
WAIT = 1500
LONGEST = 3600
WAKES = {"claude": 1500, "opencode": 1500, "antigravity": 1500}
REOPEN = {"claude": "claude --resume", "codex": "codex resume", "opencode": "opencode --session", "antigravity": "agy --conversation"}
TASK = ("SELECT t.*, g.title AS goal, g.done_when AS goal_done, g.repo AS goal_repo, coalesce(t.task_repo, g.repo) AS repo, "
        "g.head, g.state AS goal_state "
        "FROM tasks t JOIN goals g ON g.id = t.goal_id ")
WORKED = ("EXISTS (SELECT 1 FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE "
          f"{IN_GOAL.replace('?', 'r.repo')} "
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


def command(root, *args) -> str:
    return guard_command("team", *args, "--repo", f'"{Path(root).as_posix()}"')


def seen(name: str, repo: str) -> None:
    db.rows("INSERT INTO agents (name, app, repo, last_msg_id, team_seen) VALUES (?, ?, ?, (SELECT ifnull(max(id), 0) FROM messages), CURRENT_TIMESTAMP) "
            "ON CONFLICT (name) DO UPDATE SET repo = excluded.repo, team_seen = CURRENT_TIMESTAMP, last_seen = CURRENT_TIMESTAMP",
            name, name.split("-")[0], repo)


def sign_in(name: str, repo: str) -> str:
    if name == USER:
        return name
    db.rows(OLD, name)
    if name not in APPS:
        seen(name, repo)
        return name
    while True:
        new = f"{name}-{secrets.token_hex(2)}"
        if db.rows("INSERT OR IGNORE INTO agents (name, app, repo, last_msg_id, team_seen) VALUES (?, ?, ?, (SELECT ifnull(max(id), 0) FROM messages), CURRENT_TIMESTAMP) "
                   "RETURNING name", new, name, repo):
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
    return repos, "(" + " OR ".join(["watches(?, repo)"] * len(repos)) + ")"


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
                         + (f", with {task['worker']}." if task["worker"] else ".") + " Tell the user, and stop, unless they asked you to keep going")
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


def active(repo: str, head: str = "", watch: tuple[str, ...] = ()) -> bool:
    repo = db.scope(repo, watch)
    return bool(db.rows(f"SELECT 1 FROM goals g WHERE {db.in_goal(watch)} AND g.state = 'active' AND ? IN ('', g.head)", repo, repo, head))


def worked(repo: str, me: str, watch: tuple[str, ...] = ()) -> bool:
    repo = db.scope(repo, watch)
    return bool(db.rows(f"SELECT 1 FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE {db.in_goal(watch)} "
                        "AND instr(t.past || ' ' || ifnull(t.worker, ''), ?)", repo, repo, me))


def holding(me: str) -> dict | None:
    return next(iter(db.rows(TASK + "WHERE t.state = 'claimed' AND t.worker = ?", me)), None)


def claim(repo: str, me: str, number: int | None = None, watch: tuple[str, ...] = ()) -> dict | None:
    repo = db.scope(repo, watch)
    try:
        db.rows("UPDATE tasks SET state = 'claimed', worker = ?, changed_at = CURRENT_TIMESTAMP, last_seen = CURRENT_TIMESTAMP "
                "WHERE id = (SELECT t.id FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE t.state = 'open' AND g.state = 'active' "
                f"AND {db.at('coalesce(t.task_repo, g.repo)', watch)} AND ifnull(?, t.id) = t.id ORDER BY t.id LIMIT 1) RETURNING id",
                me, repo, number)
    except sqlite3.IntegrityError:
        pass
    return holding(me)


def held_review(repo: str, me: str, watch: tuple[str, ...] = ()) -> int | None:
    repo = db.scope(repo, watch)
    begun = db.rows(f"SELECT id FROM reviews WHERE {db.at('repo', watch)} AND reviewer = ? AND result IS NULL AND {db.NEWEST} "
                    f"AND {LATEST.format('reviews')} ORDER BY id", repo, me)
    return begun[0]["id"] if begun else None


def claim_review(repo: str, me: str, watch: tuple[str, ...] = ()) -> int | None:
    if begun := held_review(repo, me, watch):
        return begun
    repo = db.scope(repo, watch)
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


def hand_over(task: dict, me: str, take_repo: Path | str | None = None) -> None:
    print(PASS_ON.format(**task | {"name": me, "folder": command(task["repo"], "folder", task["id"], "--as", me),
                                  "status": command(task["repo"], "status", "--as", me),
                                  "after": stop_steps(take_repo or task["repo"], me)}))


def stop_steps(root: Path | str, me: str) -> str:
    return STOP.format(leave=command(root, "leave", "--as", me), take=f"`{command(root, 'take', '--as', me)}`")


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


def give_review(root: Path, me: str, number: int, watch: tuple[str, ...]) -> None:
    not_idle(me)
    row = db.review(number)
    repo = Path(row["repo"]) if watch else root
    folder = review.branch_folder(repo, row["branch"])
    if not for_path(str(folder or repo)).get("review_loop", True):
        review.pass_on(repo, me, number)
    elif folder:
        review.hand_over(folder, me, number)
    else:
        raise ValueError(f"you hold review {number}, but no folder has {row['branch']} checked out. "
                         f"Check it out in a folder of {repo.as_posix()}, then take again.")
    print(f"\nAfter this review:\n{stop_steps(root, me)}")


def next_work(root: Path, repo: str, me: str, want: int | None, watch: tuple[str, ...]) -> bool:
    if task := holding(me):
        if want not in (None, task["id"]):
            print(f"You already hold task {task['id']}. Finish it, or hand it back, before you take another.\n")
        not_idle(me)
        hand_over(task, me, root if watch else None)
        return True
    if (left := low_context(me)) is not None:
        if number := held_review(repo, me, watch):
            give_review(root, me, number, watch)
            return True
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
    watch = linked_roots(root) if toplevel(root) is None else ()
    limit = load(root)["worker_idle_limit"]
    stop, began = time.monotonic() + limit - idle(me), active(repo, watch=watch) or worked(repo, me, watch=watch)
    end = min(stop, time.monotonic() + wait)
    while True:
        if letter := mail.for_name(me):
            print(letter)
        if next_work(root, repo, me, args.task, watch):
            return
        live = active(repo, watch=watch)
        if letter or (began and not live) or time.monotonic() >= end:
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
    since = run_git(folder, "merge-base", f"goal-{task['goal_id']}", "HEAD")
    if errors := file_checks(folder, new_since(folder, [since]), load(folder), False, [since])[0]:
        raise ValueError("\n".join([*errors, f"Task {task['id']} is still yours. Fix these, commit, and run this again."]))
    change(task, state="done", result=drafts.text(root, args.file))
    drafts.drop(args.file)
    handed(root, task["id"], "in", args.name)


def handed(root: Path, number: int, way: str, me: str) -> None:
    print(f"Task {number} is handed {way}. A helper only reports back. Otherwise:")
    print(STOP.format(leave=command(root, "leave", "--as", me), take=f"your last `team take` command with `--as {me}`"))


def note(root: Path, args: argparse.Namespace) -> None:
    change(my_task(args.task, args.name), note=drafts.text(root, args.file))
    drafts.drop(args.file)
    print(f"Saved. Task {args.task} is still yours. Do the parts you can. If nothing is left to do, write why in {quoted(draft(args.name))} and run:\n"
          f"  `{command(root, 'back', args.task, quoted(draft(args.name)), '--as', args.name)}`")


def back(root: Path, args: argparse.Namespace) -> None:
    change(my_task(args.task, args.name), state="back", note=drafts.text(root, args.file))
    drafts.drop(args.file)
    handed(root, args.task, "back", args.name)


def goal(root: Path, args: argparse.Namespace) -> None:
    repo, me = repo_key(root), args.name
    if same(repo, GUARD_ROOT):
        raise ValueError("this folder is the guard that is running now, so agents can't edit it. Work in a separate clone")
    if not args.file:
        file = quoted(draft(me))
        print(f"Write the goal to {file}, in short, plain lines: its title on the first line, and what done means below.\nThen run:\n"
              f"  `{command(root, 'goal', file, '--as', me)}`")
        return
    title, _, done_when = drafts.text(root, args.file, strict=True).partition("\n")
    if not done_when.strip():
        raise ValueError(f"{args.file} needs the goal on its first line, and what done means below it")
    commit = (git(root, "rev-parse", "--verify", "-q", "HEAD") or "").strip()
    if not commit:
        raise ValueError(f"{root} has no commit yet")
    number = max(used(root, "goal"), db.rows("SELECT ifnull(max(id), 0) AS id FROM goals")[0]["id"]) + 1
    folder = place(repo, "goal", number)
    if not make(repo, folder, commit):
        raise ValueError(f"{folder.as_posix()} already exists. Run this again")
    try:
        db.rows("INSERT INTO goals (id, title, done_when, repo, head) VALUES (?, ?, ?, ?, ?)", number, title.strip(), done_when.strip(), repo, me)
    except sqlite3.Error as error:
        drop(repo, folder, root)
        if isinstance(error, sqlite3.IntegrityError):
            return goal(root, args)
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


def free_reviews(con: sqlite3.Connection, name: str, here: str = "1", repos: list[str] | tuple = ()) -> bool:
    found = con.execute("UPDATE reviews SET reviewer = NULL, changed_at = CURRENT_TIMESTAMP "
                        f"WHERE reviewer = ? AND result IS NULL AND {db.NEWEST} AND {here} RETURNING id", (name, *repos)).fetchall()
    for number, in found:
        con.execute("UPDATE rounds SET reviewer = ? WHERE review_id = ? AND reviewer IS NULL", (name, number))
        print(f"Review {number} is open again. Its saved rounds are kept.")
    return bool(found)


def leave(root: Path, args: argparse.Namespace) -> None:
    with db.opened() as con:
        tasks = con.execute("UPDATE tasks SET state = 'open', past = trim(past || ' ' || worker), worker = NULL, "
                            "changed_at = CURRENT_TIMESTAMP WHERE state = 'claimed' AND worker = ? RETURNING id", (args.name,)).fetchall()
        free_reviews(con, args.name)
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
    with db.opened() as con:
        gone = con.execute(f"DELETE FROM agents WHERE name = ? AND {here} RETURNING repo", (args.agent, *repos)).fetchall()
        reviews = free_reviews(con, args.agent, f"({here} OR watches(repo, ?))", [*repos, gone[0][0] if gone else ""])
    if not (gone or task or reviews):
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


def ask_review(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    found = one_goal(args.goal, repo, args.name)
    text = drafts.text(root, args.file, strict=True)
    branch = f"goal-{args.goal}"
    for target in goal_repos(args.goal):
        if has_branch(target, branch):
            make(target, place(target, "goal", args.goal), branch)
    db.rows("UPDATE goals SET needs_review = ? WHERE id = ?", text, args.goal)
    if found["state"] == "done":
        revive(args.goal)
    drafts.drop(args.file)
    folder = quoted(place(found["repo"], "goal", args.goal))
    ask = guard_command("review", "ask", "<remote>", "--brief", "<file>", "--as", args.name, "--repo", folder)
    print(f"Goal {args.goal} needs review.\nNext, ask for one: `{ask}`")


def finish(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    one_goal(args.goal, repo, args.name)
    found = db.rows("SELECT t.id, t.state, coalesce(t.task_repo, g.repo) AS repo FROM tasks t JOIN goals g ON g.id = t.goal_id "
                    "WHERE t.goal_id = ? ORDER BY t.id", args.goal)
    if busy := [f"task {task['id']} is {task['state']}" for task in found if task["state"] in ("claimed", "done")]:
        raise ValueError(f"goal {args.goal} still has work: {', '.join(busy)}. Merge it, or open the task again with `team free`")
    db.rows("UPDATE goals SET state = 'done', needs_review = NULL WHERE id = ?", args.goal)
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


def show_chat(name: str) -> None:
    found = db.rows("SELECT app, chat, folder FROM agents WHERE name = ? AND chat IS NOT NULL", name)
    if found and found[0]["app"] in REOPEN:
        agent = found[0]
        print(f"    Reopen {name} from {Path(agent['folder']).as_posix()}: `{REOPEN[agent['app']]} {agent['chat']}`")
    else:
        print(f"    Reopen {name}: no saved chat")


def show_task(task: dict) -> None:
    who = f" by {task['worker']}" if task["worker"] else ""
    where = f" (in {task['repo']})" if task["repo"] != task["goal_repo"] else ""
    print(f"  Task {task['id']}, {task['state']}{who}{where}: {task['title']}")
    if task["state"] == "claimed":
        print(f"    Quiet for {ago(task['quiet'])}. Folder: {place(task['repo'], 'task', task['id']).as_posix()}")
        show_chat(task["worker"])
    if task["state"] in ("open", "claimed", "back") and task["note"]:
        print(f"    Note: {task['note']}")
    if task["state"] == "done":
        print(f"    Result: {task['result']}")


def show_reviews(goal: dict) -> None:
    if goal["needs_review"]:
        print(f"  Needs review: {goal['needs_review']}")
    for target in goal_repos(goal["id"]):
        where = f" (in {target})" if target != goal["repo"] else ""
        found = db.rows("SELECT id, reviewer, result FROM reviews WHERE repo = ? AND branch = ? ORDER BY id", target, f"goal-{goal['id']}")
        if found:
            newest = found[-1]
            state = newest["result"] or (f"with {newest['reviewer']}" if newest["reviewer"] else "not taken yet")
            print(f"  Review {newest['id']}{where}: {state}")
            if newest["reviewer"] and not newest["result"]:
                show_chat(newest["reviewer"])
        for row in found:
            for saved in db.rounds(row["id"]):
                count = len(json.loads(saved["findings"] or "[]"))
                state = f"{count} problem{'s' if count > 1 else ''}" if count else "clean"
                print(f"    Review {row['id']}, round {saved['number']}: {state}")


def show(repo: str, me: str) -> None:
    goals = db.rows(f"SELECT g.* FROM goals g WHERE {IN_GOAL} AND g.state <> 'done' ORDER BY g.id", repo, repo)
    for found in goals:
        folder = place(found["repo"], "goal", found["id"])
        lead = f"head {found['head']}" if found["head"] else "Needs lead"
        print(f"Goal {found['id']}, {found['state']}, {lead}: {found['title']}\n  Folder: {folder.as_posix()}")
        if found["head"] not in ("", USER):
            show_chat(found["head"])
        if found["handoff"]:
            print(f"  Handoff: {found['handoff']}")
        show_prs(found)
        show_reviews(found)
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
                         f"AND (min(ifnull(team_seen, last_seen), last_seen) > datetime('now', '{NAME_AGE}') OR {held}) ORDER BY name", *repos):
        print(f"{agent['name']}: {'working on task ' + str(agent['task']) if agent['task'] else 'ready'}, last command {ago(agent['quiet'])} ago")


def news(repo: str, me: str) -> dict:
    return {task["id"]: (task["state"] == "back", task["note"]) for task in
            db.rows(TASK + f"WHERE {IN_GOAL} AND g.head = ? AND g.state = 'active'", repo, repo, me)}


def told(before: dict, now: dict) -> bool:
    return any((is_back, text) != before.get(number, (False, None)) and (is_back or text) for number, (is_back, text) in now.items())


def open_reviews(repo: str, me: str) -> set[int]:
    goals = db.rows(f"SELECT g.id FROM goals g WHERE {IN_GOAL} AND g.head = ? AND g.state = 'active'", repo, repo, me)
    where = f"repo = ? AND branch = ? AND result IS NULL AND {db.NEWEST} AND {LATEST.format('reviews')}"
    return {row["id"] for found in goals for target in goal_repos(found["id"])
            for row in db.rows(f"SELECT id FROM reviews WHERE {where}", target, f"goal-{found['id']}")}


def status(root: Path, args: argparse.Namespace) -> None:
    me, repo = args.name, repo_key(root)
    check_prs(repo, goal_repos, add_tasks)
    end, before, waiting = time.monotonic() + args.wait, news(repo, me), open_reviews(repo, me)
    if letter := mail.for_name(me):
        print(letter)
    else:
        while time.monotonic() < end and (head_tasks(repo, me, "open", "claimed") or waiting) and not told(before, news(repo, me)):
            if head_tasks(repo, me, "done") or not waiting <= open_reviews(repo, me):
                break
            if letter := mail.for_name(me):
                print(letter)
                break
            pause(end, me, repo)
    show(repo, me)
    if head_tasks(repo, me, "open", "claimed") or open_reviews(repo, me):
        print(f"\nTo wait for news: {wait_command(repo, me, 'status')}")
    elif active(repo, me) and not head_tasks(repo, me, "done", "back"):
        print(NO_TASK.format(finish=command(repo, "finish", "<goal>", "--as", me)))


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
    "finish": (finish, "goal"), "review": (ask_review, "goal", "file"), "take": (take, "task?", "wait"), "folder": (folder, "task"),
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
