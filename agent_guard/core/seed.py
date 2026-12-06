import os
import re
import subprocess

from .event import Decision

TEST_FILE = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.(py|go)|[^/]+\.(test|spec)\.[cm]?[jt]sx?|tests/[^/]+\.rs)$")


def test_files(root) -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [rel for rel in out.splitlines() if TEST_FILE.search(rel)]


def check(path: str, cfg: dict) -> Decision:
    root, limit = cfg["root"], cfg["seed_tests"]
    if root is None or os.path.exists(path) or not TEST_FILE.search(path.replace("\\", "/")):
        return Decision()
    count = len(test_files(root))
    if count >= limit:
        return Decision()
    return Decision("force_ask", f"agent-guard: {path} would be test file {count + 1} of this repo's first {limit}. "
                                 "Tests must earn their keep; the user decides if this one is worth it.")
