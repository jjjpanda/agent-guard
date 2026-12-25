import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run(name: str) -> tuple[str, int, str]:
    out = subprocess.run([sys.executable, "-I", "-S", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-p", f"{name}.py"],
                         cwd=HERE.parent, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, check=False, text=True, encoding="utf-8", errors="replace")
    return name, out.returncode, out.stdout


SLOW_FIRST = (
    "test_guard",
    "test_gate_more",
    "test_gate",
    "test_team",
    "test_team_guards",
    "test_review",
    "test_review_more",
    "test_push_check",
    "test_push",
    "test_syntax",
    "test_team_repos",
    "test_team_waits",
    "test_scenarios",
)


def main() -> int:
    failed = []
    rank = {name: i for i, name in enumerate(SLOW_FIRST)}
    names = sorted((p.stem for p in HERE.glob("test_*.py")), key=lambda n: (rank.get(n, len(rank)), n))
    with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
        for name, code, output in pool.map(run, names):
            print(f"{name}: {output.strip().splitlines()[-1]}" if code == 0 else f"{name}: exit {code}\n{output}")
            failed += [name] if code else []
    print(f"FAILED: {', '.join(failed)}" if failed else "OK")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
