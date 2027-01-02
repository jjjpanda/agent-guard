import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import helpers, push_cases

HERE = Path(__file__).resolve().parent
SHARD = 8
UNITTEST = "import sys, unittest; sys.path.insert(0, '.'); unittest.main(module=None)"


def ids(suite: unittest.TestSuite) -> list[str]:
    return [found for item in suite for found in (ids(item) if isinstance(item, unittest.TestSuite) else [item.id()])]


def shards(name: str) -> list[tuple[str, list[str]]]:
    loader = unittest.TestLoader()
    found = ids(loader.discover("tests", pattern=f"{name}.py", top_level_dir=str(HERE.parent)))
    if loader.errors or not found:
        return [(name, [f"tests.{name}"])]
    count = -(-len(found) // SHARD)
    return [(name, found[i::count]) for i in range(count)]


def run(shard: tuple[str, list[str]]) -> tuple[str, int, str]:
    name, tests = shard
    out = subprocess.run([sys.executable, "-I", "-S", "-c", UNITTEST, *tests], cwd=HERE.parent, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, check=False, text=True, encoding="utf-8", errors="replace")
    return name, out.returncode, out.stdout


SLOW_FIRST = (
    "test_push_check",
    "test_review_loop",
    "test_review",
    "test_team_repos",
    "test_team",
    "test_squash",
    "test_review_more",
    "test_push",
    "test_scenarios",
    "test_gate",
    "test_team_guards",
    "test_team_waits",
    "test_gate_more",
    "test_guard",
    "test_message",
    "test_syntax",
)


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    failed = []
    rank = {name: i for i, name in enumerate(SLOW_FIRST)}
    names = sorted((p.stem for p in HERE.glob("test_*.py")), key=lambda n: (rank.get(n, len(rank)), n))
    with tempfile.TemporaryDirectory(prefix="ag-templates-") as shared:
        base = helpers.template()
        bare = push_cases.bare_template()
        os.environ["AG_TEST_TEMPLATE"] = shared
        helpers.shutil.copytree(base / "repo", Path(shared) / "repo")
        helpers.shutil.copy(base / "gitconfig", Path(shared) / "gitconfig")
        helpers.shutil.copytree(bare, Path(shared) / "origin.git")
        unittest.doModuleCleanups()
        try:
            with ThreadPoolExecutor(min(24, os.cpu_count() or 1)) as pool:
                for name, code, output in pool.map(run, [shard for n in names for shard in shards(n)]):
                    print(f"{name}: {output.strip().splitlines()[-1]}" if code == 0 else f"{name}: exit {code}\n{output}")
                    failed += [name] if code and name not in failed else []
        finally:
            os.environ.pop("AG_TEST_TEMPLATE", None)
    print(f"FAILED: {', '.join(failed)}" if failed else "OK")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
