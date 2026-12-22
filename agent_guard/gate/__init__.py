import argparse
import importlib
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import scanners
from ..core import leak, loop, prose, verification
from ..core.config import OUTSIDE, PLACEMENT, enabled, load, matches, misplaced, trusted_repo
from ..core.ratchet import picked
from . import checks, commit, files, local, tools
from .install import check_hooks, install


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agent-guard gate")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--changed", action="store_true", help="check only lines changed since HEAD, plus untracked files")
    scope.add_argument("--staged", action="store_true", help="check only staged lines (pre-commit)")
    parser.add_argument("--run-tests", action="store_true", help="also run the project tests")
    parser.add_argument("--git-hook", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--check-trust", action="store_true", help=argparse.SUPPRESS)
    scope.add_argument("--commit-msg", metavar="FILE", help="check a commit message and the commit identity (commit-msg)")
    parser.add_argument("--install-hooks", action="store_true", help="write commit and push hooks into this repo")
    parser.add_argument("--check-hooks", action="store_true", help="list repos whose commit and push hooks are missing or stale")
    parser.add_argument("--repo", default=".", help="repo path (default: cwd)")
    parser.add_argument("--dirty", metavar="SESSION", help="gate every repo this session edited and did not verify (ignores --repo)")
    parser.add_argument("--trusted-only", action="store_true", help="with --dirty, skip repos that are not trusted")
    return parser.parse_args(argv)


def plugin(name: str, is_local: bool, root: Path, cfg: dict) -> tuple[list[str], list[str]]:
    if name.startswith(OUTSIDE):
        raise ValueError("a plugin file must sit inside the folder that holds the .agents/ listing it")
    if is_local:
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
        errors += checks.run(rel, text, lines, cfg, regexes, files.head_lines(root, rel, staged) if lines else 0, warnings, root)
        if lines is None or lines:
            warnings += unchecked(rel)
    return errors, list(dict.fromkeys(warnings))


def placement(root: Path, changed: dict, cfg: dict) -> list[str]:
    return [PLACEMENT.format(path=rel) for rel in sorted(changed) if misplaced(str(root / rel), cfg) and not files.in_head(root, rel)]


def docs(root: Path, changed: dict, cfg: dict, staged: bool) -> list[str]:
    rels = [rel for rel in sorted(changed) if matches(str(root / rel), cfg["prose_files"])]
    args = prose.doc_args(cfg) if rels and enabled(cfg, "prose") else []
    if not args:
        return []
    jobs = [(rel, start, text, args, root) for rel in rels
            if (body := files.content(root, rel, staged)) and not files.binary(body)
            for start, end, text in prose.sections(body) if text.strip() and picked(changed[rel], start, end)]
    with ThreadPoolExecutor(4) as pool:
        return [warning for found in pool.map(lambda job: prose.check_section(*job), jobs) for warning in found]


def unchecked(rel: str) -> list[str]:
    if not scanners.scanner(rel):
        return [] if scanners.exempt(rel) else [f"no comment scanner for {scanners.kind(rel) or Path(rel).name}, not checked"]
    return [f"{name} not found; {what} skipped (install: uv tool install {package})"
            for name, package, what in (("pygmentize", "pygments", "comment and debug checks"),
                                        ("lizard", "lizard", "complexity and block checks"))
            if shutil.which(name) is None]


def check(root: Path, cfg: dict, mode: str, plan: verification.Plan, edit_seconds: float | None) -> tuple[list[str], list[str]]:
    try:
        changed = files.collect(root, mode)
    except files.GitError as error:
        return [str(error)], []
    errors, warnings = file_checks(root, changed, cfg, mode == "staged")
    warnings += docs(root, changed, cfg, mode == "staged") if mode != "all" else []
    errors += placement(root, changed, cfg) if mode == "staged" else []
    if plan.tools:
        found, warned = tools.run_tools(root, [r for r, lines in changed.items() if lines is None or lines], plan.tools)
        errors, warnings = errors + found, warnings + warned
    for name, is_local in plan.plugins:
        try:
            found, warned = plugin(name, is_local, root, cfg)
        except Exception as error:
            found, warned = [f"plugin {name} crashed: {type(error).__name__}: {error}"], []
        errors, warnings = errors + found, warnings + warned
    if plan.tests and not errors:
        found, warned = tools.run_tests(root, cfg, plan.tests, edit_seconds)
        errors, warnings = errors + found, warnings + warned
    return errors, warnings


def check_commit(root: Path, path: str) -> tuple[list[str], list[str]]:
    if not enabled(load(root), "commit"):
        return [], []
    return commit.message(Path(path)) + commit.identity(root), []


def main(argv: list[str]) -> int:
    args = parse(argv)
    paths = [args.repo] if args.dirty is None else loop.dirty(args.dirty)
    if args.trusted_only and args.dirty is not None:
        skipped = [path for path in paths if not trusted_path(path)]
        paths = [path for path in paths if path not in skipped]
        for path in skipped:
            print(f"agent-guard gate: SKIPPED {path}: not in trusted_repos, still unverified")
    if not paths:
        print("agent-guard gate: no repos to check")
        return 0
    return max([gate(path, args) for path in paths])


def trusted_path(path: str) -> bool:
    root = files.toplevel(Path(path).resolve())
    return root is not None and trusted_repo(load(root))


def unsaved(root: Path) -> str:
    changed = len((files.git(root, "status", "--porcelain") or "").splitlines())
    ahead = (files.git(root, "rev-list", "--count", "HEAD", "--not", "--remotes") or "0").strip()
    return f"{changed} uncommitted / {ahead} unpushed"


def untrusted(root: Path) -> int:
    print(f"[FAIL] Git hook cannot run repository code in {root}. Review it before adding its exact "
          "root to trusted_repos in ~/.agents/guard.toml.", file=sys.stderr)
    return 1


def gate(path: str, args: argparse.Namespace) -> int:
    root = files.toplevel(Path(path).resolve())
    if root is None:
        print(f"agent-guard: {path} is not inside a git repo", file=sys.stderr)
        return 2
    if args.install_hooks:
        return install(root)
    if args.check_hooks:
        return check_hooks(root)
    if args.check_trust:
        return 0 if trusted_repo(load(root)) else untrusted(root)
    return verify(root, args)


def verify(root: Path, args: argparse.Namespace) -> int:
    started = time.time()
    mode = "staged" if args.staged else "changed" if args.changed else "all"
    edit_seconds = loop.edit_seconds(args.dirty, root) if args.dirty else None
    if args.commit_msg:
        errors, warnings = check_commit(root, args.commit_msg)
    else:
        cfg = load(root)
        plan = verification.plan(cfg, args.run_tests, approved=not args.git_hook)
        if plan is None:
            return untrusted(root)
        errors, warnings = check(root, cfg, mode, plan, edit_seconds)
    for warning in warnings:
        print(f"[WARN] {warning}")
    for error in errors:
        print(f"[FAIL] {error}")
    if errors:
        print(f"agent-guard gate: FAIL ({len(errors)} problem(s)) in {root}")
        return 1
    if args.run_tests and mode != "staged" and not args.commit_msg:
        loop.record_pass(root, started)
    print(f"agent-guard gate: PASS in {root}" + ("" if args.commit_msg else f" ({unsaved(root)})"))
    return 0
