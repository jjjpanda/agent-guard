import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import drafts
from .core import db
from .core.allow import guard_command
from .core.config import draft, repo_key, resolve
from .gate.files import toplevel
from .review import named

PARTS = ("title", "reproduce", "impact")
WRITE = """You are {name}. Write one problem to {file}, as JSON:
  {{"title": "what is wrong, and where", "reproduce": "the steps, and what happens", "impact": "what it costs the people and agents who work here"}}
Then run:
  `{command}`"""


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="guard.py feedback", description="save problems that slow down work, such as flaky tests", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, run in (("add", add), ("list", show_all), ("show", show), ("close", close)):
        sub = commands.add_parser(command, allow_abbrev=False)
        sub.set_defaults(run=run)
        sub.add_argument("--repo", default=".", help="repo path (default: cwd)")
        if command == "add":
            sub.add_argument("file", nargs="?", help="JSON file with title, reproduce and impact")
            sub.add_argument("--as", dest="name", type=named, required=True, help="your app, or the name you were given")
        elif command != "list":
            sub.add_argument("number", type=int)
    return parser.parse_args(argv)


def loaded(root: Path, path: str) -> list[str]:
    found = json.loads(drafts.contents(path))
    if not isinstance(found, dict) or not all(isinstance(found.get(part), str) and found[part].strip() for part in PARTS):
        raise ValueError(f"{path} needs {', '.join(PARTS)}, each with some text")
    drafts.check(root, path, {f"In {part}:": found[part] for part in PARTS}, strict=True)
    return [found[part].strip() for part in PARTS]


def add(root: Path, args: argparse.Namespace) -> None:
    if not args.file:
        file = f'"{draft(args.name, "json").as_posix()}"'
        repo = f'"{root.as_posix()}"'
        print(WRITE.format(name=args.name, file=file, command=guard_command("feedback", "add", file, "--as", args.name, "--repo", repo)))
        return
    number = db.rows("INSERT INTO feedback (repo, author, title, reproduce, impact) VALUES (?, ?, ?, ?, ?) RETURNING id",
                     repo_key(root), args.name, *loaded(root, args.file))[0]["id"]
    drafts.drop(args.file)
    print(f"Feedback {number} is saved. Tell the user in one line, and go on with your work.")


def show_all(root: Path, args: argparse.Namespace) -> None:
    found = db.rows("SELECT * FROM feedback WHERE repo = ? AND state = 'open' ORDER BY id", repo_key(root))
    print("\n".join(f"{row['id']}  {row['title']}" for row in found) or "no open feedback for this repo")


def one(root: Path, number: int) -> dict:
    found = db.rows("SELECT * FROM feedback WHERE id = ? AND repo = ?", number, repo_key(root))
    if not found:
        raise ValueError(f"there is no feedback {number} for this repo")
    return found[0]


def show(root: Path, args: argparse.Namespace) -> None:
    row = one(root, args.number)
    print(f"Feedback {row['id']}, {row['state']}: {row['title']}\nFrom {row['author']}, {row['created_at']} UTC\n\n"
          f"To reproduce:\n{row['reproduce']}\n\nImpact:\n{row['impact']}")


def close(root: Path, args: argparse.Namespace) -> None:
    db.rows("UPDATE feedback SET state = 'closed' WHERE id = ?", one(root, args.number)["id"])
    print(f"Feedback {args.number} is closed.")


def main(argv: list[str]) -> int:
    args = parse(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        root = toplevel(resolve(args.repo, ""))
        if root is None:
            raise ValueError(f"{args.repo} is not inside a git repo. Run this again with --repo <the repo it is about>")
        args.run(root, args)
    except drafts.Missed as missed:
        print(f"agent-guard: {missed}\n  `{drafts.again('feedback', argv, args.name)}`", file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError, ValueError) as error:
        print(f"agent-guard: {error}", file=sys.stderr)
        return 1
    return 0
