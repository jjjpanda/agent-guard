import argparse
import json
import re
import secrets
import sqlite3
import sys
from pathlib import Path

from . import drafts
from .core import db, push
from .core.allow import guard_command
from .core.config import draft, repo_key, resolve
from .gate.files import EMPTY, git, joined, starts, toplevel

APPS = ("claude", "antigravity", "codex", "opencode")
NAME = re.compile(rf"(?:{'|'.join(APPS)})-[0-9a-f]{{4}}")

ASKED = """You are {author}. Review {id} is saved.
{waiting}
Give the user this line to paste in a fresh chat, with that app's name after --as:
  Run `{take}` and do what it says.

Only as a last resort, with the user's approval, start a fresh helper with a shell and give it only that line.
Don't add your reasoning, so it can judge for itself.
When it is done, run `{show}`, tell the user the result, and push."""

WAITING = """
Waiting for work now, in another app: {names}. One of them may take this review by itself.
Give it a minute, and look with the `review show` line below. If nobody took it, go on.
"""
READY = ("SELECT name FROM agents WHERE under(?1, repo) AND app <> ?2 AND last_seen > datetime('now', '-30 seconds') "
         "AND NOT EXISTS (SELECT 1 FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE (t.state = 'claimed' AND t.worker = agents.name) "
         "OR ((g.repo = ?1 OR EXISTS (SELECT 1 FROM tasks gt WHERE gt.goal_id = g.id AND gt.task_repo = ?1)) "
        "AND (g.head = ?3 OR 'goal-' || g.id = ?4) AND instr(t.past || ' ' || ifnull(t.worker, ''), agents.name))) "
         "ORDER BY name")

PASS_ON = """You hold review {id}. Don't review it yourself: you may know too much from earlier work.
Give the user this line to paste in a new chat that sees none of this chat:
  Run `{take}` and do what it says.
Only as a last resort, with the user's approval, start a fresh helper with a shell and give it only that line.

When it is done, look at the result: `{show}`"""

TAKEN = """You are {name}. Review {id}: {commits} for {remote}/{branch}, in {folder}

Goal:
{brief}
{earlier}
1. Look at the size of the change: `git -C "{folder}" diff --stat {base_sha} {commit_sha}`
2. If it is only docs, or small and safe, answer `skip`. Agent rules, hooks and CI are never small.{second}
3. Otherwise run the review-full skill in that folder, on the scope `{base_sha}..{commit_sha}`. Nobody is there to answer questions.{tests}
   Write any findings to {file}, in short, plain lines.
4. Don't change the repo. Save your answer with one of these:
{answers}
If the review failed, save no answer, and say so to whoever started you."""

SECOND = " If it is risky, or too large for one look, answer `second`, and another reviewer looks too."
NO_TESTS = " This project has no tests. Report that only if this change is complex enough to need some."


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="guard.py review", description="ask for a review of the commits you want to push", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, run in (("ask", ask), ("take", take), ("answer", answer), ("show", show)):
        sub = commands.add_parser(command, allow_abbrev=False)
        sub.set_defaults(run=run)
        sub.add_argument("--repo", default=".", help="repo path (default: cwd)")
        if command == "ask":
            sub.add_argument("remote")
            sub.add_argument("--brief", required=True, help="file with the goal, and what done means")
        else:
            sub.add_argument("number", type=int)
        if command != "show":
            sub.add_argument("--as", dest="name", type=named, required=True, help="your app, or the name you were given")
        if command == "answer":
            sub.add_argument("result", choices=("pass", "skip", "findings", "second"))
            sub.add_argument("--findings", help="the JSON file from review-full")
    return parser.parse_args(argv)


def named(name: str) -> str:
    if name in APPS:
        return f"{name}-{secrets.token_hex(2)}"
    if not NAME.fullmatch(name):
        raise argparse.ArgumentTypeError(f"use your app ({', '.join(APPS)}), or the name you were given")
    return name


def command(root: Path, *args) -> str:
    return guard_command("review", *args, "--repo", f'"{root.as_posix()}"')


def findings(root: Path, path: str) -> str:
    found = json.loads(drafts.contents(path))
    if not isinstance(found, list) or not found or not all(isinstance(f, dict) and f.get("summary") for f in found):
        raise ValueError(f"{path} is not a list of findings from review-full")
    drafts.check(root, path, {f"Finding {k}:": f"{f['summary']}\n\n{f.get('evidence') or ''}" for k, f in enumerate(found, 1)})
    return json.dumps(found)


def loaded(root: Path, number: int) -> dict:
    row = db.review(number)
    if row is None:
        raise ValueError(f"there is no review {number}")
    if row["repo"] != repo_key(root):
        raise ValueError(f"review {number} is for {row['repo']}; name that folder with --repo")
    return row


def ask(root: Path, args: argparse.Namespace) -> None:
    branch, commit = (git(root, "branch", "--show-current") or "").strip(), (git(root, "rev-parse", "HEAD") or "").strip()
    if not branch or not commit:
        raise ValueError("check out the branch you want to push first")
    result, base = db.saved_check(repo_key(root), args.remote, commit)
    if result not in ("pass", "no_tests") or not push.on_remote(root, base, args.remote):
        raise ValueError(push.unchecked(root, args.remote, branch, commit))
    number = db.add_review(repo_key(root), args.remote, branch, base, commit, drafts.text(root, args.brief), args.name)
    drafts.drop(args.brief)
    waiting = db.rows(READY, repo_key(root), args.name.split("-")[0], args.name, branch)
    names = [row["name"] for row in waiting]
    print(ASKED.format(author=args.name, id=number, waiting=WAITING.format(names=", ".join(names)) if names else "", show=command(root, "show", number),
                       take=command(root, "take", number, "--as", args.name.split("-")[0])))


def take(root: Path, args: argparse.Namespace) -> None:
    row = loaded(root, args.number)
    held = row["reviewer"] == args.name and not row["result"]
    if not held and not db.take_review(args.number, args.name):
        raise ValueError(f"review {args.number} can't be taken. It is already taken, a newer one replaced it, "
                         "or you wrote or reviewed this commit")
    hand_over(root, args.name, args.number)


def pass_on(root: Path, name: str, number: int) -> None:
    print(PASS_ON.format(id=number, take=command(root, "take", number, "--as", name), show=command(root, "show", number)))


def hand_over(root: Path, name: str, number: int) -> None:
    row = loaded(root, number)
    before = db.answers(row, "findings")
    again = bool(db.answers(row, "second"))
    file = f'"{draft(name, "json").as_posix()}"'
    forms = [("pass",), ("findings", "--findings", file), ("skip",), *([] if again else [("second",)])]
    print(TAKEN.format(**row | {
        "base_sha": joined(root, starts(root, row["remote"], row["commit_sha"])) or row["base_sha"],
        "name": name, "file": file, "folder": root.as_posix(), "commits": push.counted(root, row["commit_sha"], row["remote"]),
        "earlier": "".join(f"\nAn earlier reviewer of these commits found:\n{push.listed(found)}\n" for found in before),
        "second": "" if again else SECOND,
        "tests": NO_TESTS if db.saved_check(row["repo"], row["remote"], row["commit_sha"])[0] == "no_tests" else "",
        "answers": "\n".join(f"   `{command(root, 'answer', number, '--as', name, *form)}`" for form in forms),
    }))
    if row["base_sha"] == EMPTY:
        print("The base is Git's empty tree, since the remote has nothing yet.")


def answer(root: Path, args: argparse.Namespace) -> None:
    app = loaded(root, args.number)["author"].split("-")[0]
    if (args.result == "findings") != bool(args.findings):
        raise ValueError("give --findings <file> with the answer `findings`, and only then")
    found = findings(root, args.findings) if args.findings else None
    try:
        saved, following = db.answer_review(args.number, args.name, args.result, found)
    except sqlite3.IntegrityError as error:
        raise ValueError("this commit already had a second reviewer; give a real answer") from error
    if not saved:
        raise ValueError(f"{args.name} can't answer review {args.number}. Only its reviewer can, once, with the name "
                         "`review take` printed, and only if no newer review replaced it")
    if found:
        drafts.drop(args.findings)
    print(f"Saved: review {args.number} is {args.result}.")
    if following:
        print(f"Review {following} is open for another reviewer. Tell whoever started you:\n"
              f"  Give the user this line to paste in a new chat: Run `"
              f"{command(root, 'take', following, '--as', app)}` and do what it says.\n"
              "Only as a last resort, with the user's approval, start another fresh helper.")


def show(root: Path, args: argparse.Namespace) -> None:
    row = loaded(root, args.number)
    state = row["result"] or ("not answered yet" if row["reviewer"] else "not taken yet")
    print(f"Review {row['id']}: {state}, round {row['round']}\nCommits: {row['base_sha'][:7]}..{row['commit_sha'][:7]} "
          f"for {row['remote']}/{row['branch']}\nAuthor: {row['author']}\nReviewer: {row['reviewer'] or 'nobody yet'}\n"
          f"Changed: {row['changed_at']} UTC\n\nGoal:\n{row['brief']}")
    if row["findings"]:
        print(f"\nFindings:\n{push.listed(row['findings'], True)}")


def main(argv: list[str]) -> int:
    args = parse(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        root = toplevel(resolve(args.repo, ""))
        if root is None:
            raise ValueError(f"{args.repo} is not inside a git repo")
        args.run(root, args)
    except drafts.Missed as missed:
        print(f"agent-guard: {missed}\n  `{drafts.again('review', argv, args.name)}`", file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError, ValueError) as error:
        print(f"agent-guard: {error}", file=sys.stderr)
        return 1
    return 0
