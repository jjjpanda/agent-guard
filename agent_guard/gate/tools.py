import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Tool:
    name: str
    extensions: frozenset
    commands: tuple
    markers: tuple
    output_fails: bool = False
    bare: tuple = ()


TOOLS = (
    Tool("ruff", frozenset({".py", ".pyi"}), (("ruff", "check"), ("ruff", "format", "--check")),
         ("ruff.toml", ".ruff.toml", "pyproject.toml:[tool.ruff]"), bare=(("ruff", "check", "--isolated", "--select", "E4,E7,E9,F"),)),
    Tool("eslint", frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}), (("eslint",),),
         ("eslint.config.*", ".eslintrc*", "package.json:\"eslintConfig\"")),
    Tool("prettier", frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".css", ".scss", ".html", ".vue"}),
         (("prettier", "--check"),), (".prettierrc*", "prettier.config.*", "package.json:\"prettier\"")),
    Tool("clang-format", frozenset({".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".cu", ".cuh"}),
         (("clang-format", "--dry-run", "--Werror"),), (".clang-format", "_clang-format")),
    Tool("gofmt", frozenset({".go"}), (("gofmt", "-l"),), ("go.mod",), output_fails=True),
    Tool("rustfmt", frozenset({".rs"}), (("rustfmt", "--check"),), ("Cargo.toml",)),
)
NODE_TOOLS = {"eslint", "prettier"}
PACING = (
    "Tests should not take longer than the edit. For heavy work (backtests, big data), own the feature: "
    "run a fast subset here, run the slow suite in the background, and pace the edit, test, edit loop; "
    "or raise test_timeout in .agents/guard.toml."
)
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def has_marker(root: Path, marker: str) -> bool:
    name, _, needle = marker.partition(":")
    files = list(root.glob(name))
    if not needle:
        return bool(files)
    return any(needle in f.read_text(encoding="utf-8", errors="replace") for f in files if f.is_file())


def executable(root: Path, name: str) -> str | None:
    local = shutil.which(name, path=str(root / "node_modules" / ".bin")) if name in NODE_TOOLS else None
    return local or shutil.which(name)


def run_tools(root: Path, rels: list[str]) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    for tool in TOOLS:
        files = [r for r in rels if Path(r).suffix.lower() in tool.extensions]
        configured = any(has_marker(root, m) for m in tool.markers)
        commands = tool.commands if configured else tool.bare
        if not files or not commands:
            continue
        binary = executable(root, tool.name)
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


def package_test(root: Path) -> str | None:
    try:
        script = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {}).get("test", "")
    except (OSError, ValueError):
        return None
    return "npm test" if script and "no test specified" not in script else None


def uses_pytest(root: Path) -> bool:
    return any(has_marker(root, m) for m in ("pytest.ini", "conftest.py", "pyproject.toml:pytest", "setup.cfg:[tool:pytest]", "tox.ini:[pytest]"))


def test_commands(root: Path, cfg: dict) -> tuple[list[str], list[str]]:
    custom = cfg["test_command"]
    if custom:
        return ([custom] if isinstance(custom, str) else list(custom)), []
    commands, warnings = [], []
    if uses_pytest(root):
        commands.append("python -m pytest -q")
    elif any(root.glob("tests/test_*.py")):
        commands.append("python -m unittest discover -s tests -t .")
    if npm := package_test(root):
        commands.append(npm)
    if (root / "Cargo.toml").is_file():
        commands.append("cargo test")
    if (root / "go.mod").is_file():
        commands.append("go test ./...")
    if (root / "CMakeLists.txt").is_file():
        if (root / "build").is_dir():
            commands.append("ctest --test-dir build -C Release --output-on-failure")
        else:
            warnings.append("CMakeLists.txt found but build/ is missing; ctest skipped")
    return commands, warnings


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


def run_tests(root: Path, cfg: dict, edit_seconds: float | None = None) -> tuple[list[str], list[str]]:
    commands, warnings = test_commands(root, cfg)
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
