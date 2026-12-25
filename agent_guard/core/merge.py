import json
import re
import subprocess
import time

from . import pr
from .event import Decision, Event
from .shell import expanded, strip_redirects

FIELDS = "state,isDraft,mergeable,statusCheckRollup"
VALUED = {"-A", "--author-email", "-b", "--body", "-F", "--body-file", "-t", "--subject", "--match-head-commit", "-R", "--repo"}
LATER = {"--auto", "--disable-auto", "--help"}
RUNNING = {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED", "EXPECTED"}
FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
LIMIT = 3


def target(args: list[str]) -> list[str]:
    names = [arg for before, arg in zip(["", *args], args) if not arg.startswith("-") and before not in VALUED]
    repo = pr.flag_value(args, ("-R", "--repo"))
    return [*names[:1], *(["-R", repo] if repo else [])]


def looked_up(words: list[str], cwd: str) -> dict:
    try:
        out = subprocess.run(["gh", "pr", "view", *words, "--json", FIELDS], check=False, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", cwd=cwd, timeout=LIMIT)
        return json.loads(out.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def found(words: list[str], cwd: str) -> dict:
    result = looked_up(words, cwd)
    if result.get("state") == "OPEN" and result.get("mergeable") == "UNKNOWN":
        time.sleep(1)
        return looked_up(words, cwd) or result
    return result


def tests(result: dict, states: set[str]) -> str:
    runs = sorted(result.get("statusCheckRollup") or [], key=lambda run: run.get("startedAt") or run.get("createdAt") or "")
    newest = {(run.get("workflowName"), run.get("name") or run.get("context")): run for run in runs}
    return ", ".join(str(name) for (_, name), run in newest.items()
                     if (run.get("conclusion") or run.get("status") or run.get("state")) in states)


def blockers(result: dict) -> list[str]:
    if result.get("state") != "OPEN":
        return []
    failed, running = tests(result, FAILED), tests(result, RUNNING)
    return [reason for reason, true in (
        ("It is a draft. Mark it ready first.", result.get("isDraft")),
        ("It clashes with its base branch. Fix the conflicts and push.", result.get("mergeable") == "CONFLICTING"),
        (f"Failed on GitHub: {failed}. Find out why, and fix it.", failed),
        (f"Still running on GitHub: {running}. Wait for it to finish.", running),
    ) if true]


def check(event: Event) -> Decision:
    if "gh" not in event.command or not re.search(r"\smerge\b", event.command):
        return Decision()
    command = expanded(strip_redirects(pr.marked(event.command)[0]))
    for args, cwd in pr.pr_commands(command, event.cwd, ("merge",)):
        words = target(args)
        cut_short = args[-1:] == ["$"] and words[:1] in ([], ["-R"])
        if cut_short or LATER & set(args) or any(pr.UNKNOWN.search(word) for word in words):
            continue
        if reasons := blockers(found(words, cwd)):
            return Decision("deny", "agent-guard: this pull request isn't ready to merge.\n" + "\n".join(f"- {r}" for r in reasons)
                            + "\nThen run the merge again, by itself.", fix=True)
    return Decision()
