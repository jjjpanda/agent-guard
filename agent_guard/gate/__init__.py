import argparse
import importlib
import shutil
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import scanners
from ..core import db, leak, prose, verification
from ..core.config import OUTSIDE, PLACEMENT, enabled, load, matches, misplaced, repo_key, trusted_repo
from ..core.ratchet import picked
from . import checks, commit, files, local, tools
from .install import check_hooks, install


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agent-guard gate")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--changed", action="store_true", help="check only lines changed since HEAD, plus untracked files")
    scope.add_argument("--staged", action="store_true", help="check only staged lines (pre-commit)")
    scope.add_argument("--push", metavar="REMOTE", help="check and test the commits this remote lacks, and save the result")
    parser.add_argument("--run-tests", action="store_true", help="also run the project tests")
    parser.add_argument("--git-hook", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--check-trust", action="store_true", help=argparse.SUPPRESS)
    scope.add_argument("--commit-msg", metavar="FILE", help="check a commit message and the commit identity (commit-msg)")
    parser.add_argument("--install-hooks", action="store_true", help="write the pre-commit hook into this repo")
    parser.add_argument("--check-hooks", action="store_true", help="list repos whose pre-commit hook is missing or stale")
    parser.add_argument("--repo", default=".", help="repo path (default: cwd)")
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


def safe_plugin(name: str, is_local: bool, root: Path, cfg: dict) -> tuple[list[str], list[str]]:
    try:
        return plugin(name, is_local, root, cfg)
    except Exception as error:
        return [f"plugin {name} crashed: {type(error).__name__}: {error}"], []


def secrets(root: Path, cfg: dict, remote: str) -> list[str]:
    if not enabled(cfg, "leak"):
        return []
    regexes = leak.patterns(cfg, leak.identity(root))
    found = [f"{rel} in commit {commit}: leaks {hit}" for commit, rel, line in files.added_lines(root, remote)
             for hit in leak.scan(line, regexes)]
    for rel in sorted(files.new_since(root, files.starts(root, remote))):
        if (text := files.content(root, rel, False)) and files.binary(text):
            found += checks.leaks(rel, text, None, regexes)
    advice = "a later commit can't undo a leak; rewrite the unpushed commits so none of them holds it"
    return [*dict.fromkeys(found), advice] if found else []


def file_checks(root: Path, changed: dict, cfg: dict, staged: bool, before=("HEAD",), regexes=None) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    regexes = leak.patterns(cfg, leak.identity(root)) if regexes is None else regexes
    for rel, lines in sorted(changed.items()):
        text = files.content(root, rel, staged)
        if text is None:
            continue
        if files.binary(text):
            errors += checks.leaks(rel, text, None, regexes) if enabled(cfg, "leak") else []
            continue
        longest = max(files.head_lines(root, rel, staged, start) for start in before) if lines else 0
        errors += checks.run(rel, text, lines, cfg, regexes, longest, warnings, root)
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


def check(root: Path, cfg: dict, mode: str, plan: verification.Plan, *, remote: str = "",
          failed: Counter) -> tuple[list[str], list[str]]:
    try:
        before = files.starts(root) if remote else ["HEAD"]
        changed = files.new_since(root, before) if remote else files.collect(root, mode)
        found = secrets(root, cfg, remote) if remote else []
    except files.GitError as error:
        failed["git"] += 1
        return [str(error)], []
    failed["leak"] += len(found)
    errors, warnings = file_checks(root, changed, cfg, mode == "staged", before, [] if remote else None)
    failed["files"] += len(errors)
    errors += found
    warnings += docs(root, changed, cfg, mode == "staged") if mode != "all" else []
    errors += placement(root, changed, cfg) if mode == "staged" else []
    if plan.tools:
        found, warned = tools.run_tools(root, [r for r, lines in changed.items() if lines is None or lines], plan.tools)
        errors, warnings = errors + found, warnings + warned
        failed["tools"] += len(found)
    for name, is_local in plan.plugins:
        found, warned = safe_plugin(name, is_local, root, cfg)
        failed["plugins"] += len(found)
        errors, warnings = errors + found, warnings + warned
    if plan.tests and not errors:
        found, warned = tools.run_tests(root, cfg, plan.tests, serialize=mode == "push")
        failed["tests"] += len(found)
        errors, warnings = errors + found, warnings + warned
    return errors, warnings


def check_commit(root: Path, path: str) -> tuple[list[str], list[str]]:
    if not enabled(load(root), "commit"):
        return [], []
    return commit.message(Path(path)) + commit.identity(root), []


def main(argv: list[str]) -> int:
    args = parse(argv)
    return gate(args.repo, args)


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
    if args.push:
        return verify_push(root, args.push)
    return verify(root, args)


def refusal(root: Path, remote: str) -> str:
    if remote not in (files.git(root, "remote") or "").split():
        return f"{root} has no remote named {remote}"
    if files.git(root, "status", "--porcelain") != "":
        return "the working tree is not clean; commit your changes first, so the result matches the commit"
    return ""


def verify_push(root: Path, remote: str) -> int:
    if reason := refusal(root, remote):
        print(f"[FAIL] {reason}")
        return 1
    try:
        commit, found = files.required(root, "rev-parse", "HEAD").strip(), files.starts(root, remote)
    except files.GitError as error:
        print(f"[FAIL] {error}")
        return 1
    if not found:
        print(f"agent-guard gate: {remote} already has every commit; nothing to check")
        return 0
    cfg = load(root)
    plan = verification.plan(cfg, True, approved=True)
    failed = Counter()
    errors, warnings = check(root, cfg, "push", plan, remote=remote, failed=failed)
    result = "fail" if errors else "pass" if plan.tests and any(plan.tests) else "no_tests"
    try:
        key = repo_key(root)
        goal = db.goal_of((files.git(root, "branch", "--show-current") or "").strip(), key)
        db.save_check(key, remote, commit, files.base(root, found), result, list(+failed),
                      goal and goal["id"])
    except (sqlite3.Error, OSError) as error:
        errors.append(f"could not save the result: {error}. Run this again")
    return report(root, errors, warnings, f"{commit[:7]} for {remote}, tests: {result}")


def report(root: Path, errors: list[str], warnings: list[str], detail: str) -> int:
    for warning in warnings:
        print(f"[WARN] {warning}")
    for error in errors:
        print(f"[FAIL] {error}")
    if errors:
        print(f"agent-guard gate: FAIL ({len(errors)} problem(s)) in {root}")
        return 1
    print(f"agent-guard gate: PASS in {root}" + (f" ({detail})" if detail else ""))
    return 0


def verify(root: Path, args: argparse.Namespace) -> int:
    mode = "staged" if args.staged else "changed" if args.changed else "all"
    if args.commit_msg:
        errors, warnings = check_commit(root, args.commit_msg)
    else:
        cfg = load(root)
        plan = verification.plan(cfg, args.run_tests, approved=not args.git_hook)
        if plan is None:
            return untrusted(root)
        errors, warnings = check(root, cfg, mode, plan, failed=Counter())
    return report(root, errors, warnings, "" if args.commit_msg else unsaved(root))
