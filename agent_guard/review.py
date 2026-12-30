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
from .core.config import draft, for_path, repo_key, resolve
from .gate.files import EMPTY, git, joined, starts, toplevel

APPS = ("claude", "antigravity", "codex", "opencode")
NAME = re.compile(rf"(?:{'|'.join(APPS)})-[0-9a-f]{{4}}")
MAX_ROUNDS = 3

ASKED = """You are {author}. Review {id} is saved.
For the first review, prefer a reviewer from a different app.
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
NO_WAITING = """
No other app is waiting. Suggest that the user opens one. You may still use the same app.
"""
READY = ("SELECT name FROM agents WHERE app <> ?2 AND min(ifnull(team_seen, last_seen), last_seen) > datetime('now', '-30 seconds') AND watches(?1, repo) "
         "AND NOT EXISTS (SELECT 1 FROM tasks t JOIN goals g ON g.id = t.goal_id WHERE (t.state = 'claimed' AND t.worker = agents.name) "
         f"OR ({db.IN_GOAL.replace('?', '?1')} "
         "AND (g.head = ?3 OR 'goal-' || g.id = ?4) AND instr(t.past || ' ' || ifnull(t.worker, ''), agents.name))) "
         "ORDER BY name")

PASS_ON = """You hold review {id}. Don't review it yourself: you may know too much from earlier work.
Start a fresh helper, a new agent with a shell that sees none of this chat, and tell it only this:
  Run `{take}` and do what it says.
If you can't start one, give the user that line to paste in a new chat.

When it is done, look at the result: `{show}`"""

TAKEN = """You are {name}. Review {id}: {commits} for {remote}/{branch}, in {folder}

Goal:
{brief}
{earlier}
1. Look at the size of the change: `git -C "{folder}" diff --stat {base_sha} {commit_sha}`
2. If it is only docs, or small and safe, answer `skip`. Agent rules, hooks and CI are never small.
3. Otherwise run the review-full skill in that folder, on the scope `{base_sha}..{commit_sha}`. Report every problem at once, not only the first. Nobody is there to answer questions.{tests}
   Write any findings to {file}, in short, plain lines.
4. Don't change the repo. Save your answer with one of these:
{answers}
If you can't finish the review, save no answer. Run `{leave}`, so another worker can take it, and say so to whoever started you."""

LOOP_TAKEN = """You are {name}. Review {id}: {commits} for {remote}/{branch}, in {folder}

Goal:
{brief}
{earlier}
`review_loop` is on. That is the user's standing yes to start fresh helpers for this loop.

1. Look at the size of the change: `git -C "{folder}" diff --stat {base_sha} {commit_sha}`
2. If it is only docs, or small and safe, answer `skip`. Agent rules, hooks and CI are never small.
3. In `{folder}`, run the pr-review-loop skill as its caller, with:
   - scope `{base_sha}..HEAD`, on local branch `{branch}`
   - round cap {max_rounds}
   - this command after each review: `{round_clean}`
     Add `--findings <file>` when there are findings.
   Also tell each reviewer to report every problem at once.{tests}
4. Run the checks on the last commit: `{gate}`
5. Save your final answer. `pass` needs passing checks and a clean last round. For `findings`, first write what is still open to {file}, in short, plain lines.
{answers}
   If helpers rejected every finding left, have a new helper that took no part in the loop judge them. Give it the commit, the findings and the reasons.
   Only if it is sure of every rejection, write that round's findings to {file}, each with `"verdict": "rejected"` and a `reason`, and run `{judged}`. Otherwise answer `findings`, and the user decides.
6. Tell whoever started you the result, once, and what is still open. Then stop. The next steps are the lead's.
If you can't finish the review, save no answer. Run `{leave}`, so another worker can take it, and say so to whoever started you."""

NO_TESTS = " This project has no tests. Report that only if this change is complex enough to need some."


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="guard.py review", description="ask for a review of the commits you want to push", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for command, run in (("ask", ask), ("take", take), ("round", save_round), ("answer", answer), ("show", show)):
        sub = commands.add_parser(command, allow_abbrev=False)
        sub.set_defaults(run=run)
        sub.add_argument("--repo", default=".", help="repo path (default: cwd)")
        if command == "ask":
            sub.add_argument("remote")
            sub.add_argument("--brief", required=True, help="file with the goal, and what done means")
            sub.add_argument("--approved", action="store_true", help="the user approved another reviewer after open findings")
        else:
            sub.add_argument("number", type=int)
        if command != "show":
            sub.add_argument("--as", dest="name", type=named, required=True, help="your app, or the name you were given")
        if command == "round":
            sub.add_argument("--findings", help="the JSON file from review-full (omit when clean)")
        if command == "answer":
            sub.add_argument("result", choices=("pass", "skip", "findings"))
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
    drafts.check(root, path, {f"Finding {k}:": "\n\n".join(str(f[key]) for key in ("summary", "evidence", "reason") if f.get(key))
                              for k, f in enumerate(found, 1)})
    return json.dumps(found)


def loaded(root: Path, number: int) -> dict:
    row = db.review(number)
    if row is None:
        raise ValueError(f"there is no review {number}")
    if row["repo"] != repo_key(root):
        raise ValueError(f"review {number} is for {row['repo']}; name that folder with --repo")
    return row


def branch_folder(repo: Path, branch: str) -> Path | None:
    for block in (git(repo, "worktree", "list", "--porcelain") or "").split("\n\n"):
        lines = block.splitlines()
        if f"branch refs/heads/{branch}" in lines:
            return Path(lines[0].removeprefix("worktree "))
    return None


def reviewed_head(root: Path, row: dict) -> str:
    branch = row["branch"]
    commit = (git(root, "rev-parse", "HEAD") or "").strip()
    if commit and (git(root, "branch", "--show-current") or "").strip() == branch:
        return commit
    folder = branch_folder(root, branch)
    fix = f'Name its folder with `--repo "{folder.as_posix()}"`.' if folder else f"Check out {branch} in {root.as_posix()} first."
    raise ValueError(f"review {row['id']} is for {branch}, which is not checked out here. {fix}")


def check_reask(root: Path, args: argparse.Namespace, key: str, branch: str) -> None:
    if args.approved or not for_path(str(root)).get("review_loop", True):
        return
    last = db.last_branch_review(key, args.remote, branch)
    if last and last["result"] == "findings":
        approved = command(root, "ask", args.remote, "--as", args.name, "--brief", f'"{Path(args.brief).as_posix()}"', "--approved")
        raise ValueError(f"review {last['id']} ended with findings on {branch}. Ask the user before starting another reviewer. "
                         f"If the user approves, run `{approved}`.")


def ask(root: Path, args: argparse.Namespace) -> None:
    branch, commit = (git(root, "branch", "--show-current") or "").strip(), (git(root, "rev-parse", "HEAD") or "").strip()
    if not branch or not commit:
        raise ValueError("check out the branch you want to push first")
    key = repo_key(root)
    result, base = db.saved_check(key, args.remote, commit)
    if result not in ("pass", "no_tests") or not push.on_remote(root, base, args.remote):
        raise ValueError(push.unchecked(root, args.remote, branch, commit))
    goal = db.goal_of(branch, key)
    check_reask(root, args, key, branch)
    number = db.add_review(key, args.remote, branch, base, commit, drafts.text(root, args.brief, strict=True), args.name)
    if goal and goal["needs_review"]:
        db.clear_needs_review(goal["id"])
    drafts.drop(args.brief)
    waiting = db.rows(READY, repo_key(root), args.name.split("-")[0], args.name, branch)
    names = [row["name"] for row in waiting]
    notice = WAITING.format(names=", ".join(names)) if names else NO_WAITING
    print(ASKED.format(author=args.name, id=number, waiting=notice, show=command(root, "show", number),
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
    file = f'"{draft(name, "json").as_posix()}"'
    forms = [("pass",), ("findings", "--findings", file), ("skip",)]
    template = LOOP_TAKEN if for_path(str(root)).get("review_loop", True) else TAKEN
    saved = "".join(f"\n{described(one)}" for one in db.rounds(number))
    print(template.format(**row | {
        "base_sha": joined(root, starts(root, row["remote"], row["commit_sha"])) or row["base_sha"],
        "name": name, "file": file, "max_rounds": MAX_ROUNDS, "folder": root.as_posix(), "commits": push.counted(root, row["commit_sha"], row["remote"]),
        "earlier": "".join(f"\nAn earlier reviewer of these commits found:\n{push.listed(found)}\n" for found in before) + (
            f"\nRounds already saved for this review:{saved}\n" if saved else ""),
        "leave": guard_command("team", "leave", "--as", name, "--repo", f'"{root.as_posix()}"'),
        "tests": NO_TESTS if db.saved_check(row["repo"], row["remote"], row["commit_sha"])[0] == "no_tests" else "",
        "round_clean": command(root, "round", number, "--as", name),
        "gate": guard_command("gate", "--push", row["remote"], "--repo", f'"{root.as_posix()}"'),
        "judged": command(root, "answer", number, "--as", name, "pass", "--findings", file),
        "answers": "\n".join(f"   `{command(root, 'answer', number, '--as', name, *form)}`" for form in forms),
    }))
    if row["base_sha"] == EMPTY:
        print("The base is Git's empty tree, since the remote has nothing yet.")


def described(saved: dict) -> str:
    head = f"Round {saved['number']} ({saved['commit_sha'][:7]})"
    return f"{head}: findings\n{push.listed(saved['findings'], True)}" if saved["findings"] else f"{head}: clean"


def save_round(root: Path, args: argparse.Namespace) -> None:
    row = loaded(root, args.number)
    if row["reviewer"] != args.name or row["result"] is not None:
        raise ValueError(f"{args.name} can't save a round for review {args.number}. Only its reviewer can, before answering.")
    if len(db.rounds(args.number, args.name)) >= MAX_ROUNDS:
        raise ValueError(f"review {args.number} already has {MAX_ROUNDS} rounds; run the checks and answer now")
    next_num = len(db.rounds(args.number)) + 1
    commit = reviewed_head(root, row)
    found = findings(root, args.findings) if args.findings else None
    if not db.save_round(args.number, args.name, next_num, commit, found):
        raise ValueError(f"{args.name} can't save a round for review {args.number}. Only its reviewer can, before answering.")
    drafts.warn()
    kind = "findings" if found else "clean"
    print(f"Saved: review {args.number} round {next_num} at {commit[:7]} ({kind}).")


def check_rejected(last: str | None, found: str | None) -> None:
    if last is None:
        if found:
            raise ValueError("the last round was clean; answer `pass` without --findings")
        return
    if not found:
        raise ValueError("the last round had findings; `pass` needs a clean last round, or --findings <file> with each one rejected")
    judged = json.loads(found)
    if not all(f.get("verdict") == "rejected" and str(f.get("reason") or "").strip() for f in judged):
        raise ValueError('each finding in that file needs `"verdict": "rejected"` and a `reason`')
    missing = {(f.get("path"), f["summary"]) for f in json.loads(last)} - {(f.get("path"), f["summary"]) for f in judged}
    if missing:
        raise ValueError("that file leaves out findings of the last round: " + "; ".join(sorted(summary for _, summary in missing)))


def check_loop_pass(root: Path, row: dict, saved_rounds: list[dict], commit: str, found: str | None) -> None:
    if not saved_rounds:
        raise ValueError("save at least one round before answering `pass`")
    last = saved_rounds[-1]
    check_rejected(last["findings"], found)
    if last["commit_sha"] != commit:
        raise ValueError(f"the last round was on {last['commit_sha'][:7]}, not {commit[:7]}; save a round on {commit[:7]} before answering `pass`")
    result, base = db.saved_check(row["repo"], row["remote"], commit)
    if result not in ("pass", "no_tests") or not push.on_remote(root, base, row["remote"]):
        raise ValueError(push.unchecked(root, row["remote"], row["branch"], commit))


def answer_commit(root: Path, row: dict, args: argparse.Namespace, found: str | None) -> str | None:
    loop = for_path(str(root)).get("review_loop", True)
    saved_rounds = db.rounds(args.number, args.name)
    if args.result == "pass" and (loop or saved_rounds):
        if row["reviewer"] != args.name or row["result"] is not None:
            raise ValueError(f"{args.name} can't answer review {args.number}. Only its reviewer can, once, with the name "
                             "`review take` printed, and only if no newer review replaced it")
        target = reviewed_head(root, row)
        check_loop_pass(root, row, saved_rounds, target, found)
        return target
    if args.result == "pass" and found:
        raise ValueError("`pass` takes --findings only after a round with findings")
    if args.result == "findings" and saved_rounds:
        return saved_rounds[-1]["commit_sha"]
    return None


def next_steps(root: Path, row: dict) -> str:
    if not for_path(str(root)).get("review_loop", True) or not db.goal_of(row["branch"], row["repo"]):
        return ""
    if row["result"] == "pass":
        from . import squash

        try:
            published = squash.remote_branch(root, row["remote"], row["branch"])
        except ValueError:
            return ""
        if published:
            return f"\n{row['remote']}/{row['branch']} is already on the remote, so there is no squash. Ask the user to push."
        squash_cmd = guard_command("squash", row["remote"], "--as", row["author"], "--repo", f'"{root.as_posix()}"')
        gate_cmd = guard_command("gate", "--push", row["remote"], "--repo", f'"{root.as_posix()}"')
        return (f"\nNext, before the first push: squash with `{squash_cmd}`, run the checks again with `{gate_cmd}`, "
                "then ask the user to push.")
    if row["result"] == "findings":
        return "\nProblems are left. Tell the user what they are, and ask the user before sending another reviewer."
    return ""


def answer(root: Path, args: argparse.Namespace) -> None:
    row = loaded(root, args.number)
    if args.result == "findings" and not args.findings or args.findings and args.result not in ("findings", "pass"):
        raise ValueError("give --findings <file> with the answer `findings`, or a `pass` over rejected findings")
    found = findings(root, args.findings) if args.findings else None
    target = answer_commit(root, row, args, found)
    saved = db.answer_review(args.number, args.name, args.result, found, target)
    if not saved:
        raise ValueError(f"{args.name} can't answer review {args.number}. Only its reviewer can, once, with the name "
                         "`review take` printed, and only if no newer review replaced it")
    drafts.drop(args.findings or str(draft(args.name, "json")))
    print(f"Saved: review {args.number} is {args.result}.")
    if for_path(str(root)).get("review_loop", True):
        print("Tell whoever started you this result, once. The next steps are the lead's.")
        if found:
            print(("Rejected findings:\n" if args.result == "pass" else "") + push.listed(found, args.result == "pass"))


def show(root: Path, args: argparse.Namespace) -> None:
    row = loaded(root, args.number)
    state = row["result"] or ("not answered yet" if row["reviewer"] else "not taken yet")
    print(f"Review {row['id']}: {state}, round {row['round']}\nCommits: {row['base_sha'][:7]}..{row['commit_sha'][:7]} "
          f"for {row['remote']}/{row['branch']}\nAuthor: {row['author']}\nReviewer: {row['reviewer'] or 'nobody yet'}\n"
          f"Changed: {row['changed_at']} UTC\n\nGoal:\n{row['brief']}")
    for saved in db.rounds(row["id"]):
        print(f"\n{described(saved)}")
    if row["findings"]:
        title = "Rejected findings" if row["result"] == "pass" else "Findings"
        print(f"\n{title}:\n{push.listed(row['findings'], True)}")
    if steps := next_steps(root, row):
        print(steps)


def main(argv: list[str]) -> int:
    args = parse(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        root = toplevel(resolve(args.repo, ""))
        if root is None:
            raise ValueError(f"{args.repo} is not inside a git repo")
        if args.command != "show":
            db.rows("INSERT INTO agents (name, app, repo, last_msg_id, team_seen) "
                    "VALUES (?, ?, ?, (SELECT ifnull(max(id), 0) FROM messages), '') ON CONFLICT (name) DO UPDATE "
                    "SET repo = CASE WHEN repo <> '' AND watches(excluded.repo, repo) THEN repo ELSE excluded.repo END, "
                    "last_seen = CURRENT_TIMESTAMP",
                    args.name, args.name.split("-")[0], repo_key(root))
        args.run(root, args)
    except drafts.Missed as missed:
        print(f"agent-guard: {missed}\n  `{drafts.again('review', argv, args.name)}`", file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError, ValueError) as error:
        print(f"agent-guard: {error}", file=sys.stderr)
        return 1
    return 0
