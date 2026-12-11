import re
import subprocess
from pathlib import Path

HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")


def git(root, *args) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-c", "diff.noprefix=false", "-C", str(root), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return None
    return out.stdout if out.returncode == 0 else None


def toplevel(path) -> Path | None:
    out = git(path, "rev-parse", "--show-toplevel")
    return Path(out.strip()) if out else None


def target(line: str) -> str | None:
    return None if line[4:] == "/dev/null" else line[6:].rstrip("\t")


def parse_diff(diff: str) -> dict[str, set[int] | None]:
    files, current, added, header = {}, None, False, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current, added, header = None, False, True
        elif header and line.startswith("--- "):
            added = line[4:] == "/dev/null"
        elif header and line.startswith("+++ "):
            current = target(line)
            if current:
                files[current] = None if added else set()
        elif header and line.startswith(("rename to ", "copy to ")):
            files.setdefault(line.split(" to ", 1)[1], set())
        elif m := HUNK.match(line):
            header = False
            if current and files[current] is not None:
                start, count = int(m.group(1)), int(m.group(2) or 1)
                files[current].update(range(start, start + count))
    return files


class GitError(Exception):
    pass


def required(root, *args) -> str:
    out = git(root, *args)
    if out is None:
        raise GitError(f"git {' '.join(args[:2])} failed in {root}; no files were checked")
    return out


def listed(out: str) -> list[str]:
    return [line for line in out.splitlines() if line]


def collect(root: Path, mode: str) -> dict[str, set[int] | None]:
    untracked = {p: None for p in listed(required(root, "ls-files", "--others", "--exclude-standard"))}
    has_head = git(root, "rev-parse", "--verify", "-q", "HEAD") is not None
    diff_args = ["diff", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=ACMR"]
    if mode == "staged":
        found = parse_diff(required(root, *diff_args, "--cached"))
    elif mode == "changed" and has_head:
        found = {**parse_diff(required(root, *diff_args, "HEAD")), **untracked}
    else:
        found = {**{p: None for p in listed(required(root, "ls-files"))}, **untracked}
    return {p: lines for p, lines in found.items() if mode == "staged" or (root / p).is_file()}


def in_head(root: Path, rel: str) -> bool:
    return git(root, "cat-file", "-e", f"HEAD:{rel}") is not None


def origin(root: Path, rel: str, staged: bool) -> str:
    out = git(root, "diff", "-M", "--name-status", "--diff-filter=R", *(["--cached"] if staged else []), "HEAD") or ""
    return next((old for _, old, new in (line.split("\t") for line in out.splitlines()) if new == rel), rel)


def head_lines(root: Path, rel: str, staged: bool = False) -> int:
    text = git(root, "show", f"HEAD:{rel}")
    if text is None:
        text = git(root, "show", f"HEAD:{origin(root, rel, staged)}")
    return len((text or "").splitlines())


def binary(text: str) -> bool:
    return "\0" in text[:8192]


def content(root: Path, rel: str, staged: bool) -> str | None:
    if staged:
        data = subprocess.run(["git", "-C", str(root), "show", f":{rel}"], capture_output=True).stdout
    else:
        try:
            data = (root / rel).read_bytes()
        except OSError:
            return None
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n")
