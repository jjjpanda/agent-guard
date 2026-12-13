import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from pathlib import Path

from ..core.verification import Tool
from ..scanners import on_path

PACING = (
    "Tests should not take longer than the edit. For heavy work (backtests, big data), own the feature: "
    "run a fast subset here, run the slow suite in the background, and pace the edit, test, edit loop; "
    "or raise test_timeout in .agents/guard.toml."
)
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def executable(root: Path, tool: Tool) -> str | None:
    local = shutil.which(str(root / "node_modules" / ".bin" / tool.name)) if tool.node else None
    return local or on_path(tool.name, root)


def run_tools(root: Path, rels: list[str], tools: list[tuple[Tool, tuple]]) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    for tool, commands in tools:
        files = [r for r in rels if Path(r).suffix.lower() in tool.extensions]
        if not files:
            continue
        binary = executable(root, tool)
        extra = rust_edition(root) if tool.name == "rustfmt" else []
        if binary is None:
            warnings.append(f"{tool.name} is not installed; skipped")
            continue
        for command in commands:
            out = subprocess.run([binary, *command[1:], *extra, *files], cwd=root, capture_output=True, text=True, errors="replace")
            if out.returncode != 0 or (tool.output_fails and out.stdout.strip()):
                detail = (out.stdout + out.stderr).strip().splitlines()
                errors.append(f"{' '.join(command)} failed: {' | '.join(detail[:10])}")
    return errors, warnings


def rust_edition(root: Path) -> list[str]:
    try:
        edition = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8")).get("package", {}).get("edition")
    except (OSError, ValueError):
        return []
    return ["--edition", str(edition)] if isinstance(edition, str) else []


def runnable(root: Path, command: str) -> str | None:
    try:
        words = shlex.split(command, posix=False)
    except ValueError:
        return None
    k = next((i for i, w in enumerate(words) if not ASSIGNMENT.match(w)), len(words))
    if k == len(words):
        return None
    name = words[k].strip("\"'")
    if "/" in name or "\\" in name:
        return command if (root / name).is_file() else None
    if shutil.which(name):
        return command
    if name == "python" and shutil.which("python3"):
        return " ".join([*words[:k], "python3", *words[k + 1 :]])
    return None


def bounded(command: str, root: Path, budget: float) -> int | None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    proc = subprocess.Popen(command, cwd=root, shell=True, env=env, start_new_session=os.name != "nt")
    try:
        return proc.wait(timeout=budget)
    except BaseException as exc:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            return None
        raise


def run_tests(root: Path, cfg: dict, tests: tuple[list[str], list[str]],
              edit_seconds: float | None = None) -> tuple[list[str], list[str]]:
    commands, warnings = tests
    if not commands:
        return [], warnings + ["no test command found; tests skipped"]
    errors, budget = [], max(edit_seconds or 0, cfg["test_timeout"])
    for command in commands:
        resolved = runnable(root, command)
        if resolved is None and cfg["test_command"]:
            errors.append(f"{command}: test_command from .agents/guard.toml cannot run; runner not found")
            continue
        if resolved is None:
            warnings.append(f"{command}: runner not installed; skipped")
            continue
        print(f"agent-guard: running {resolved}", flush=True)
        started = time.time()
        code = bounded(resolved, root, budget)
        if code is None:
            errors.append(f"{command} ran past the test budget ({budget:.0f}s: edit time or test_timeout). " + PACING)
            continue
        print(f"agent-guard: {command} took {time.time() - started:.1f}s of a {budget:.0f}s budget", flush=True)
        if code != 0:
            errors.append(f"{command} failed with exit code {code}")
    return errors, warnings
