import os
import re
import subprocess

from .event import Decision

TEST_FILE = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.(py|go)|[^/]+\.(test|spec)\.[cm]?[jt]sx?|tests/[^/]+\.rs)$")
SETUP = re.compile(r"(^|/)(conftest\.py|pytest\.ini|(jest|vitest|playwright|cypress)\.config\.[cm]?[jt]s|\.mocharc\.\w+|karma\.conf\.js)$")


def test_files(root) -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [rel for rel in out.splitlines() if TEST_FILE.search(rel)]


def new_test(path: str) -> bool:
    rel = path.replace("\\", "/")
    return bool(TEST_FILE.search(rel) or SETUP.search(rel)) and not os.path.exists(path)


def check(path: str, cfg: dict, checked: set | None = None) -> Decision:
    root, limit = cfg["root"], cfg["seed_tests"]
    if root is None or not limit or (checked is not None and root in checked) or not new_test(path):
        return Decision()
    if checked is not None:
        checked.add(root)
    count = len(test_files(root))
    if count >= limit:
        return Decision()
    return Decision("force_ask", f"agent-guard: {path} would add to this repo's first {limit} test files (it has {count}). "
                                 "Tests must earn their keep; the user decides if this one is worth it.")
