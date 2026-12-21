import json
import os
import shlex
import subprocess

from .config import draft
from .state import session_file

NEXT_TURN = "agent-guard: your previous reply missed strata. Keep your next reply short and clear for a human reader."
UNSCORED = "agent-guard: your previous reply was not scored. Tell the user why:"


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


def fixes(result: dict) -> str:
    worst = {}
    for problem in result.get("problems") or []:
        worst.setdefault(problem["rule"], problem)
    return "".join(f"\n- {'Reply' if p['line'] is None else 'Line ' + str(p['line'])}: {p['fix']}" for p in worst.values())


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


def check(reply: str, command: str, cwd) -> tuple[list[str], dict | None]:
    if not command or not reply.strip():
        return [], None
    args = split(command)
    result = score(reply, args, cwd)
    if result.get("error"):
        return [f"{UNSCORED} {result['error']}"], None
    if not isinstance(result.get("passed"), bool):
        return [], None
    limits = result.get("limits")
    limits = limits if isinstance(limits, dict) else {}
    if result["passed"]:
        return [], limits
    return [f"{NEXT_TURN}\n{result.get('report', '')}{fixes(result)}{detail(args)}"], limits
