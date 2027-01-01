import json
import os
import re
import shlex
import subprocess

from .config import GUARD_ROOT, draft, enabled
from .state import session_file

NEXT_TURN = "agent-guard: your previous reply missed strata. Keep your next reply short and clear for a human reader."
UNSCORED = "agent-guard: your previous reply was not scored. Tell the user why:"

HEADING = re.compile(r"#{2,4} ")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
DOC_LIMITS = ("--reply-words", "300", "--code-spans", "30", "--peak-live", "8")


def configured(cfg: dict) -> str:
    command = cfg["prose_command"]
    return command if cfg["prose_coref"] or not command else f"{command} --no-coref"


def split(command: str) -> list[str]:
    if os.name == "nt":
        return [arg.strip('"') for arg in shlex.split(command, posix=False)]
    return shlex.split(command)


def warm(cfg: dict) -> None:
    if not enabled(cfg, "prose") or not cfg["prose_coref"]:
        return
    try:
        args = split(cfg["prose_command"])
        if "score" not in args:
            return
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        subprocess.Popen([*args[:args.index("score")], "coref"], cwd=GUARD_ROOT,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    except (OSError, ValueError):
        pass


def limits_file(root):
    return session_file(str(root or ""), "limits")


def habits_file(app: str):
    return session_file(app, "habits")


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


def fixes(result: dict, whole: str = "Reply") -> str:
    worst = {}
    for problem in result.get("problems") or []:
        worst.setdefault(problem["rule"], problem)
    return "".join(f"\n- {whole if p['line'] is None else 'Line ' + str(p['line'])}: {p['fix']}" for p in worst.values())


def score(reply: str, args: list[str], cwd, timeout: int = 20) -> dict:
    try:
        out = subprocess.run(args, input=reply, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": "strata took too long"}
    except OSError:
        return {}
    try:
        result = json.loads(out.stdout)
    except ValueError:
        result = None
    return result if isinstance(result, dict) else {"error": out.stderr.strip() or "strata gave no valid result"}


def check(reply: str, command: str, cwd) -> tuple[list[str], dict | None, list[str]]:
    if not command or not reply.strip():
        return [], None, []
    args = split(command)
    result = score(reply, args, cwd)
    if result.get("error"):
        return [f"{UNSCORED} {result['error']}"], None, []
    if not isinstance(result.get("passed"), bool):
        return [], None, []
    limits = result.get("limits")
    limits = limits if isinstance(limits, dict) else {}
    if result["passed"]:
        return [], limits, []
    missed = sorted({problem["rule"] for problem in result.get("problems") or []})
    return [f"{NEXT_TURN}\n{result.get('report', '')}{fixes(result)}{detail(args)}"], limits, missed


def sections(text: str) -> list[tuple[int, int, str]]:
    lines, starts, fence = text.splitlines(), [1], ""
    for k, line in enumerate(lines, 1):
        mark = FENCE.match(line)
        if mark and not fence:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and line.strip() == mark[1]:
            fence = ""
        elif not fence and k > 1 and HEADING.match(line):
            starts.append(k)
    ends = [start - 1 for start in starts[1:]] + [len(lines)]
    return [(start, end, "\n" * (start - 1) + "\n".join(lines[start - 1:end])) for start, end in zip(starts, ends)]


def doc_args(cfg: dict) -> list[str]:
    args = split(configured(cfg))
    return [arg for arg in args if arg != "--ask"] + [*DOC_LIMITS] if "score" in args else []


def check_section(rel: str, start: int, text: str, args: list[str], cwd) -> list[str]:
    result = score(text, args, cwd)
    if result.get("error"):
        return [f"{rel}:{start}: section was not scored: {result['error']}"]
    worst = {p["rule"]: p for p in reversed(result.get("problems") or [])}
    return [f"{rel}:{p['line'] or start}: {p['fix']}" for p in worst.values()]
