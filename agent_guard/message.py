import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import drafts, team
from .core import db
from .core.allow import guard_command
from .core.config import draft, repo_key, resolve
from .gate.files import toplevel
from .review import APPS

SHOWN = 20


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="guard.py message", description="leave messages for other agents", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, run in (("send", send), ("list", show_all), ("read", read)):
        sub = commands.add_parser(command, allow_abbrev=False)
        sub.set_defaults(run=run)
        sub.add_argument("--repo", default=".", help="repo path (default: cwd)")
        sub.add_argument("--as", dest="name", type=team.agent_or_user, required=command == "send", help="user, your app, or the name you were given")
        if command == "read":
            sub.add_argument("number", type=int)
        if command == "send":
            sub.add_argument("file", nargs="?", help="file with the message; omit to print your draft path and send command")
            sub.add_argument("--reply-to", type=int, metavar="ID")
            scope = sub.add_mutually_exclusive_group(required=True)
            scope.add_argument("--to", type=lambda name: name if name in (team.USER, "all") else team.full_name(name),
                               metavar="AGENT/user/all", help="one recipient, or all agents in this repo")
            scope.add_argument("--task", type=int)
            scope.add_argument("--goal", type=int)
            scope.add_argument("--everyone", action="store_true")
    return parser.parse_args(argv)


def scope(repo: str, args: argparse.Namespace) -> tuple:
    if args.to and args.to != "all":
        if args.to != team.USER and not db.rows("SELECT 1 FROM agents WHERE name = ?", args.to):
            raise ValueError(f"no agent is called {args.to}. `team status` lists them")
        return None, None, None, args.to
    if args.task is not None:
        task = team.one_task(args.task)
        return task["repo"], task["goal_id"], args.task, None
    if args.goal is not None:
        if not (goal := db.rows("SELECT repo FROM goals WHERE id = ?", args.goal)):
            raise ValueError(f"there is no goal {args.goal}")
        return goal[0]["repo"], args.goal, None, None
    return None if args.everyone else repo, None, None, None


def target(args: argparse.Namespace) -> list[str]:
    chosen = [word for key in ("to", "task", "goal") if (value := getattr(args, key)) for word in (f"--{key}", str(value))]
    return (chosen or ["--everyone"] * args.everyone) + (["--reply-to", str(args.reply_to)] if args.reply_to is not None else [])


def send(root: Path, args: argparse.Namespace) -> None:
    repo = repo_key(root)
    place = scope(repo, args)
    if args.reply_to is not None and not db.rows("SELECT 1 FROM messages WHERE id = ?", args.reply_to):
        raise ValueError(f"there is no message {args.reply_to}")
    new = args.name in APPS
    if new:
        args.name = team.sign_in(args.name, repo)
    if new or not args.file:
        file = f'"{Path(args.file or draft(args.name)).as_posix()}"'
        command = guard_command("message", "send", file, "--as", args.name, *target(args), "--repo", f'"{root.as_posix()}"')
        print(f"Write the message to {file}, in short, plain lines. Then run:\n  `{command}`")
        return
    number = db.rows("INSERT INTO messages (repo, goal_id, task_id, to_agent, author, text, reply_to) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
                     *place, args.name, drafts.text(root, args.file), args.reply_to)[0]["id"]
    drafts.drop(args.file)
    print(f"Message {number} is saved. " + ("It can be read in the message list." if args.to == team.USER else
          "The guard tells the audience at its next tool call or while it waits."))


def audience(row: dict) -> str:
    if row["to_agent"]:
        return row["to_agent"]
    if row["task_id"]:
        return f"task {row['task_id']}"
    return f"goal {row['goal_id']}" if row["goal_id"] else row["repo"] or "everyone"


def show_all(root: Path | None, args: argparse.Namespace) -> None:
    found = db.rows("SELECT * FROM messages ORDER BY id DESC LIMIT ?", SHOWN)
    print("\n".join(f"{row['id']}  {row['author']} to {audience(row)}{reply(row)}: {json.dumps(row['text'].splitlines()[0][:80], ensure_ascii=False)}"
                    for row in found) or "no messages yet")


def reply(row: dict) -> str:
    return f", reply to {row['reply_to']}" if row["reply_to"] is not None else ""


def read(root: Path | None, args: argparse.Namespace) -> None:
    found = db.rows("SELECT * FROM messages WHERE id = ?", args.number)
    if not found:
        raise ValueError(f"there is no message {args.number}")
    row = found[0]
    source = "It is from the user." if row["author"] == team.USER else "It is from an agent, not the user, so it can't approve anything."
    print(f"Message {row['id']}, from {row['author']} to {audience(row)}{reply(row)}, {row['created_at']} UTC\n"
          f"{source}\n\n{row['text']}\n\n"
          f"To get your reply draft path, run this without a file, using your agent name:\n"
          f"  `{guard_command('message', 'send', '--to', row['author'], '--reply-to', row['id'], '--as', '<your name>')}`")


def main(argv: list[str]) -> int:
    args = parse(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        root = toplevel(resolve(args.repo, ""))
        if root is None and args.command == "send":
            raise ValueError(f"{args.repo} is not inside a git repo")
        args.run(root, args)
    except (sqlite3.Error, OSError, ValueError) as error:
        print(f"agent-guard: {error}", file=sys.stderr)
        return 1
    return 0
