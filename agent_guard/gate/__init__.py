import argparse
import importlib
import importlib.util
import sys
import time
from pathlib import Path

from ..core import leak, loop
from ..core.config import OUTSIDE, enabled, load
from . import checks, commit, files, tools
from .install import install


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agent-guard gate")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--changed", action="store_true", help="check only lines changed since HEAD, plus untracked files")
    scope.add_argument("--staged", action="store_true", help="check only staged lines (pre-commit)")
    parser.add_argument("--run-tests", action="store_true", help="also run the project tests")
    scope.add_argument("--commit-msg", metavar="FILE", help="check a commit message and the commit identity (commit-msg)")
    parser.add_argument("--install-hooks", action="store_true", help="write commit and push hooks into this repo")
    parser.add_argument("--repo", default=".", help="repo path (default: cwd)")
    parser.add_argument("--dirty", metavar="SESSION", help="gate every repo this session edited and did not verify (ignores --repo)")
    return parser.parse_args(argv)


def plugin(name: str):
    if name.startswith(OUTSIDE):
        raise ValueError("a plugin file must sit inside the folder of the guard.toml that lists it")
    if not name.endswith(".py"):
        try:
            return importlib.import_module(f"agent_guard.plugins.{name}")
        except ModuleNotFoundError:
            return None
    spec = importlib.util.spec_from_file_location(Path(name).stem, name) if Path(name).is_file() else None
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(root: Path, cfg: dict, mode: str, with_tests: bool, edit_seconds: float | None = None) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    changed = files.collect(root, mode)
    regexes = leak.patterns(cfg, leak.identity(root))
    for rel, lines in sorted(changed.items()):
        text = files.content(root, rel, mode == "staged")
        if text is not None:
            errors += checks.run(rel, text, lines, cfg, regexes)
    if enabled(cfg, "tools"):
        found, warned = tools.run_tools(root, [r for r, lines in changed.items() if lines is None or lines])
        errors, warnings = errors + found, warnings + warned
    for name in cfg["plugins"]:
        try:
            module = plugin(name)
            found, warned = module.check(root, cfg) if module else ([f"unknown plugin: {name}"], [])
        except Exception as error:
            found, warned = [f"plugin {name} crashed: {type(error).__name__}: {error}"], []
        errors, warnings = errors + found, warnings + warned
    if with_tests and enabled(cfg, "tests") and not errors:
        found, warned = tools.run_tests(root, cfg, edit_seconds)
        errors, warnings = errors + found, warnings + warned
    return errors, warnings


def check_commit(root: Path, path: str) -> tuple[list[str], list[str]]:
    if not enabled(load(root), "commit"):
        return [], []
    return commit.message(Path(path)) + commit.identity(root), []


def main(argv: list[str]) -> int:
    args = parse(argv)
    paths = [args.repo] if args.dirty is None else loop.dirty(args.dirty)
    if not paths:
        print("agent-guard gate: no unverified repos in this session")
        return 0
    return max([gate(path, args) for path in paths])


def gate(path: str, args: argparse.Namespace) -> int:
    root = files.toplevel(Path(path).resolve())
    if root is None:
        print(f"agent-guard: {path} is not inside a git repo", file=sys.stderr)
        return 2
    if args.install_hooks:
        return install(root)
    started = time.time()
    mode = "staged" if args.staged else "changed" if args.changed else "all"
    edit_seconds = loop.edit_seconds(args.dirty, root) if args.dirty else None
    errors, warnings = check_commit(root, args.commit_msg) if args.commit_msg else check(root, load(root), mode, args.run_tests, edit_seconds)
    for warning in warnings:
        print(f"[WARN] {warning}")
    for error in errors:
        print(f"[FAIL] {error}")
    if errors:
        print(f"agent-guard gate: FAIL ({len(errors)} problem(s)) in {root}")
        return 1
    if args.run_tests and mode != "staged":
        loop.record_pass(root, started)
    print(f"agent-guard gate: PASS in {root}")
    return 0
