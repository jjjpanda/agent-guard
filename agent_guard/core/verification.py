import json
import re
from dataclasses import dataclass
from pathlib import Path

from .config import enabled, trusted_repo


@dataclass(frozen=True)
class Tool:
    name: str
    extensions: frozenset
    commands: tuple
    markers: tuple
    node: bool = False
    output_fails: bool = False
    bare: tuple = ()


TOOLS = (
    Tool("ruff", frozenset({".py", ".pyi"}), (("ruff", "check"), ("ruff", "format", "--check")),
         ("ruff.toml", ".ruff.toml", "pyproject.toml:[tool.ruff]"), bare=(("ruff", "check", "--isolated", "--select", "E4,E7,E9,F"),)),
    Tool("eslint", frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}), (("eslint",),),
         ("eslint.config.*", ".eslintrc*", "package.json:\"eslintConfig\""), node=True),
    Tool("prettier", frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".css", ".scss", ".html", ".vue"}),
         (("prettier", "--check"),), (".prettierrc*", "prettier.config.*", "package.json:\"prettier\""), node=True),
    Tool("clang-format", frozenset({".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".cu", ".cuh"}),
         (("clang-format", "--dry-run", "--Werror"),), (".clang-format", "_clang-format")),
    Tool("gofmt", frozenset({".go"}), (("gofmt", "-l"),), ("go.mod",), output_fails=True),
    Tool("rustfmt", frozenset({".rs"}), (("rustfmt", "--check"),), ("Cargo.toml",)),
)


def has_marker(root: Path, marker: str) -> bool:
    name, _, needle = marker.partition(":")
    files = list(root.glob(name))
    if not needle:
        return bool(files)
    return any(needle in f.read_text(encoding="utf-8", errors="replace") for f in files if f.is_file())


def configured_tools(root: Path) -> list[tuple[Tool, tuple]]:
    tools = []
    for tool in TOOLS:
        commands = tool.commands if any(has_marker(root, m) for m in tool.markers) else tool.bare
        if commands:
            tools.append((tool, commands))
    return tools


def package_test(root: Path) -> str | None:
    try:
        script = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {}).get("test", "")
    except (OSError, ValueError):
        return None
    return "npm test" if script and "no test specified" not in script else None


def uses_pytest(root: Path) -> bool:
    return any(has_marker(root, m) for m in ("pytest.ini", "conftest.py", "pyproject.toml:pytest", "setup.cfg:[tool:pytest]", "tox.ini:[pytest]"))


def cmake_tests(root: Path) -> bool:
    try:
        text = (root / "CMakeLists.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r"^\s*(?:enable_testing\s*\(|include\s*\(\s*CTest\b)", text, re.I | re.M))


def test_commands(root: Path, cfg: dict) -> tuple[list[str], list[str]]:
    custom = cfg["test_command"]
    if custom:
        return ([custom] if isinstance(custom, str) else list(custom)), []
    commands, errors = [], []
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
    if cmake_tests(root):
        if (root / "build").is_dir():
            commands.append("ctest --test-dir build -C Release --output-on-failure")
        else:
            errors.append("CMakeLists.txt lists tests but build/ is missing; build the project first")
    return commands, errors


@dataclass
class Plan:
    tools: list[tuple[Tool, tuple]]
    plugins: list[tuple[str, bool]]
    tests: tuple[list[str], list[str]] | None


def plan(cfg: dict, with_tests: bool, *, approved: bool = False) -> Plan | None:
    root = cfg["root"]
    trusted = approved or trusted_repo(cfg)
    plugins = [(name, name.endswith(".py")) for name in cfg["plugins"]]
    if not trusted and any(local for _, local in plugins):
        return None
    tools = configured_tools(root) if enabled(cfg, "tools") else []
    if not trusted and any(tool.node for tool, _ in tools):
        return None
    tests = test_commands(root, cfg) if with_tests and enabled(cfg, "tests") else None
    if tests and tests[0] and not trusted:
        return None
    return Plan(tools, plugins, tests)
