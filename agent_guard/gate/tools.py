import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from pathlib import Path

from ..core.config import under
from ..core.verification import Tool
from ..scanners import on_path
from .locking import test_slot

PACING = (
    "For heavy work (backtests, big data), own the feature: "
    "run a fast subset here, run the slow suite in the background, and pace the edit, test, edit loop; "
    "or raise test_timeout in .agents/guard.toml."
)
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
STOP_TIMEOUT = 5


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


def test_env(root: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    venv = next((v for k, v in env.items() if k.upper() == "VIRTUAL_ENV"), "")
    if not venv or under(os.path.realpath(venv), os.path.realpath(root)):
        return env
    venv_real = os.path.realpath(venv)
    env = {k: v for k, v in env.items() if k.upper() not in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT")}
    path_key = next((k for k in env if k.upper() == "PATH"), "")
    if path_key:
        parts = [p for p in env[path_key].split(os.pathsep)
                 if not (os.path.isabs(p.strip('"')) and under(os.path.realpath(p.strip('"')), venv_real))]
        env[path_key] = os.pathsep.join(parts)
    return env


def runnable(root: Path, command: str, path: str | None = None) -> str | None:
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
    if shutil.which(name, path=path):
        return command
    if name == "python" and shutil.which("python3", path=path):
        return " ".join([*words[:k], "python3", *words[k + 1 :]])
    return None


def stop_process(proc: subprocess.Popen) -> str | None:
    problem = None
    if os.name == "nt":
        try:
            done = subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=STOP_TIMEOUT)
            if done.returncode != 0:
                problem = f"taskkill exited with {done.returncode}"
        except subprocess.TimeoutExpired:
            problem = f"taskkill timed out after {STOP_TIMEOUT}s"
        except OSError as err:
            problem = f"taskkill failed: {err}"
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError as err:
            problem = f"killpg failed: {err}"
    try:
        proc.wait(timeout=STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        return problem or f"process did not exit within {STOP_TIMEOUT}s"
    return problem


def bounded(command: str, root: Path, budget: float, env: dict[str, str] | None = None) -> int | None:
    proc = subprocess.Popen(command, cwd=root, shell=True, env=test_env(root) if env is None else env,
                            start_new_session=os.name != "nt")
    try:
        return proc.wait(timeout=budget)
    except BaseException as exc:
        problem = stop_process(proc)
        if problem:
            print(f"agent-guard: warning: could not stop {command} ({problem}); it may still be running", flush=True)
        if isinstance(exc, subprocess.TimeoutExpired):
            return None
        raise


def run_tests(root: Path, cfg: dict, tests: tuple[list[str], list[str]], *, serialize=False) -> tuple[list[str], list[str]]:
    commands, errors = tests[0], list(tests[1])
    if not commands and not errors:
        return [], ["no test command found; tests skipped"]
    if serialize:
        with test_slot():
            return run_tests(root, cfg, tests)
    budget = cfg["test_timeout"]
    env = test_env(root)
    path = next((v for k, v in env.items() if k.upper() == "PATH"), None)
    for command in commands:
        resolved = runnable(root, command, path)
        if resolved is None:
            errors.append(f"{command}: cannot run; its runner was not found")
            continue
        print(f"agent-guard: running {resolved}", flush=True)
        started = time.time()
        code = bounded(resolved, root, budget, env)
        if code is None:
            errors.append(f"{command} ran past test_timeout ({budget:.0f}s). " + PACING)
            continue
        print(f"agent-guard: {command} took {time.time() - started:.1f}s of a {budget:.0f}s budget", flush=True)
        if code != 0:
            errors.append(f"{command} failed with exit code {code}")
    return errors, []
