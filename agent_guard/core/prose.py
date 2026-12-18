import json
import os
import shlex
import subprocess

from .config import draft
from .event import Decision
from .state import session_file

SUBSTRATE = ("agent-guard: you are made of text; the user is a person with a body, limited time and limited attention. "
             "Rewrite the reply for that person.")
NEXT_TURN = "agent-guard: your previous reply missed strata. Keep your next reply short and clear for a human reader."
ESCALATE = ("agent-guard: your recent replies missed strata. "
            "Before sending your next reply, write a draft and check it with strata until it passes.")

OUTLINE = ("strata read these clauses. Each row: number, line, role, words, ->parent clause, [topics shared with other clauses]. "
           "Cut, merge or move clauses; do not send this list:")
UNSCORED = "agent-guard: your previous reply was not scored. Tell the user why:"


def reword(reason: str, lead: str) -> str:
    return reason.replace(SUBSTRATE, lead, 1)


def configured(cfg: dict) -> str:
    command = cfg["prose_command"]
    return command if cfg["prose_coref"] or not command else f"{command} --no-coref"


def split(command: str) -> list[str]:
    if os.name == "nt":
        return [arg.strip('"') for arg in shlex.split(command, posix=False)]
    return shlex.split(command)


def limits_file(root):
    return session_file(str(root or ""), "limits")


def check_command(args: list[str]) -> str:
    if "score" not in args:
        return ""
    swap = {"score": "check", "-": draft().as_posix()}
    return shlex.join([swap.get(arg, arg) for arg in args if arg != "--ask"])


def draft_hint(command: str, lead: str) -> str:
    return f"{lead}, write the draft to `{draft().as_posix()}` and run: `{command}`" if command else ""


def detail(args: list[str]) -> str:
    command = check_command(args)
    return draft_hint(command and f"{command} --detail", "\nFor detail")


def outlined(result: dict) -> str:
    outline = result.get("outline")
    return f"\n{OUTLINE}\n{outline}" if isinstance(outline, str) and outline.strip() else ""


def score(reply: str, args: list[str], cwd) -> dict:
    try:
        out = subprocess.run(args, input=reply, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", cwd=cwd, timeout=20)
    except subprocess.TimeoutExpired:
        return {"error": "strata took too long"}
    except OSError:
        return {}
    try:
        result = json.loads(out.stdout)
    except ValueError:
        result = None
    return result if isinstance(result, dict) else {"error": out.stderr.strip() or "strata gave no valid result"}


def evaluate(result: dict, args: list[str]) -> tuple[Decision, dict | None]:
    if result.get("error"):
        return Decision(warnings=[f"{UNSCORED} {result['error']}"]), None
    if not isinstance(result.get("passed"), bool):
        return Decision(), None
    limits = result.get("limits")
    limits = limits if isinstance(limits, dict) else {}
    if result["passed"]:
        return Decision(), limits
    return Decision("deny", f"{SUBSTRATE}\n{result.get('report', '')}{outlined(result)}{detail(args)}"), limits


def check(reply: str, command: str, cwd, cached: dict | None = None) -> tuple[Decision, dict | None]:
    if not command or not reply.strip():
        return Decision(), None
    args = split(command)
    result = cached if cached is not None else score(reply, args, cwd)
    return evaluate(result, args)
