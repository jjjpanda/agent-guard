import json
import re
import shlex
import shutil
import subprocess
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


TOOLS = (
    Tool("ruff", frozenset({".py", ".pyi"}), (("ruff", "check"), ("ruff", "format", "--check")),
         ("ruff.toml", ".ruff.toml", "pyproject.toml:[tool.ruff]")),
    Tool("eslint", frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}), (("eslint",),),
         ("eslint.config.*", ".eslintrc*", "package.json:\"eslintConfig\"")),
    Tool("prettier", frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".css", ".scss", ".html", ".vue"}),
         (("prettier", "--check"),), (".prettierrc*", "prettier.config.*", "package.json:\"prettier\"")),
    Tool("clang-format", frozenset({".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".cu", ".cuh"}),
         (("clang-format", "--dry-run", "--Werror"),), (".clang-format", "_clang-format")),
    Tool("gofmt", frozenset({".go"}), (("gofmt", "-l"),), ("go.mod",), output_fails=True),
    Tool("rustfmt", frozenset({".rs"}), (("rustfmt", "--check"),), ("Cargo.toml",)),
)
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
    return shutil.which(name, path=str(root / "node_modules" / ".bin")) or shutil.which(name)


def run_tools(root: Path, rels: list[str]) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    for tool in TOOLS:
        files = [r for r in rels if Path(r).suffix.lower() in tool.extensions]
        if not files or not any(has_marker(root, m) for m in tool.markers):
            continue
        binary = executable(root, tool.name)
        extra = rust_edition(root) if tool.name == "rustfmt" else []
        if binary is None:
            warnings.append(f"{tool.name} is configured but not installed; skipped")
            continue
        for command in tool.commands:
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


def run_tests(root: Path, cfg: dict, edit_seconds: float | None = None) -> tuple[list[str], list[str]]:
    commands, warnings = test_commands(root, cfg)
    if not commands:
        return [], warnings + ["no tests found: prove the change by running what changed; if it cannot run, ask the user"]
    errors, budget = [], max(edit_seconds, cfg["test_timeout"]) if edit_seconds is not None else None
    for command in commands:
        resolved = runnable(root, command)
        if resolved is None and cfg["test_command"]:
            errors.append(f"{command}: test_command from .agents/guard.toml cannot run; runner not found")
            continue
        if resolved is None:
            warnings.append(f"{command}: runner not installed; skipped")
            continue
        print(f"agent-guard: running {resolved}", flush=True)
        try:
            code = subprocess.run(resolved, cwd=root, shell=True, timeout=budget).returncode
        except subprocess.TimeoutExpired:
            errors.append(f"{command} ran past the test budget ({budget:.0f}s, the time spent editing). " + PACING)
            continue
        if code != 0:
            errors.append(f"{command} failed with exit code {code}")
    return errors, warnings
