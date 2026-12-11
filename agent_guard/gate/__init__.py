import argparse
import importlib
import shutil
import sys
import time
from pathlib import Path

from .. import scanners
from ..core import leak, loop
from ..core.config import OUTSIDE, PLACEMENT, enabled, load, misplaced
from . import checks, commit, files, local, tools
from .install import check_hooks, install


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agent-guard gate")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--changed", action="store_true", help="check only lines changed since HEAD, plus untracked files")
    scope.add_argument("--staged", action="store_true", help="check only staged lines (pre-commit)")
    parser.add_argument("--run-tests", action="store_true", help="also run the project tests")
    scope.add_argument("--commit-msg", metavar="FILE", help="check a commit message and the commit identity (commit-msg)")
    parser.add_argument("--install-hooks", action="store_true", help="write commit and push hooks into this repo")
    parser.add_argument("--check-hooks", action="store_true", help="list repos whose commit and push hooks are missing or stale")
    parser.add_argument("--repo", default=".", help="repo path (default: cwd)")
    parser.add_argument("--dirty", metavar="SESSION", help="gate every repo this session edited and did not verify (ignores --repo)")
    return parser.parse_args(argv)


def plugin(name: str, root: Path, cfg: dict) -> tuple[list[str], list[str]]:
    if name.startswith(OUTSIDE):
        raise ValueError("a plugin file must sit inside the folder that holds the .agents/ listing it")
    if name.endswith(".py"):
        return local.run(name, root, cfg)
    try:
        return importlib.import_module(f"agent_guard.plugins.{name}").check(root, cfg)
    except ModuleNotFoundError:
        return [f"unknown plugin: {name}"], []


def file_checks(root: Path, changed: dict, cfg: dict, staged: bool) -> tuple[list[str], list[str]]:
    errors, warnings, regexes = [], [], leak.patterns(cfg, leak.identity(root))
    for rel, lines in sorted(changed.items()):
        text = files.content(root, rel, staged)
        if text is None:
            continue
        if files.binary(text):
            errors += checks.leaks(rel, text, None, regexes) if enabled(cfg, "leak") else []
            continue
        errors += checks.run(rel, text, lines, cfg, regexes, files.head_lines(root, rel, staged) if lines else 0)
        if lines is None or lines:
            warnings += unchecked(rel)
    return errors, list(dict.fromkeys(warnings))


def placement(root: Path, changed: dict, cfg: dict) -> list[str]:
    return [PLACEMENT.format(path=rel) for rel in sorted(changed) if misplaced(str(root / rel), cfg) and not files.in_head(root, rel)]


def unchecked(rel: str) -> list[str]:
    if not scanners.scanner(rel):
        return [] if scanners.exempt(rel) else [f"no comment scanner for {scanners.kind(rel) or Path(rel).name}, not checked"]
    return [f"{name} not found; {what} skipped (install: uv tool install {package})"
            for name, package, what in (("pygmentize", "pygments", "comment and debug checks"),
                                        ("lizard", "lizard", "complexity and block checks"))
            if shutil.which(name) is None]


def check(root: Path, cfg: dict, mode: str, with_tests: bool, edit_seconds: float | None = None) -> tuple[list[str], list[str]]:
    try:
        changed = files.collect(root, mode)
    except files.GitError as error:
        return [str(error)], []
    errors, warnings = file_checks(root, changed, cfg, mode == "staged")
    errors += placement(root, changed, cfg) if mode == "staged" else []
    if enabled(cfg, "tools"):
        found, warned = tools.run_tools(root, [r for r, lines in changed.items() if lines is None or lines])
        errors, warnings = errors + found, warnings + warned
    for name in cfg["plugins"]:
        try:
            found, warned = plugin(name, root, cfg)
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
    if args.check_hooks:
        return check_hooks(root)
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
