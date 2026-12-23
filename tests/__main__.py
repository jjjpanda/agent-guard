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


def main() -> int:
    failed = []
    with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
        for name, code, output in pool.map(run, sorted(path.stem for path in HERE.glob("test_*.py"))):
            print(f"{name}: {output.strip().splitlines()[-1]}" if code == 0 else f"{name}: exit {code}\n{output}")
            failed += [name] if code else []
    print(f"FAILED: {', '.join(failed)}" if failed else "OK")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
