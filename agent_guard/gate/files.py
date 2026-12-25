import re
import subprocess
from pathlib import Path

EMPTY = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
DIFF = ("diff", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=ACMR")
HISTORY = ("-c", "log.showRoot=true", "log", "-p", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--remerge-diff",
           "--format=commit %h")
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")


def git(root, *args, codes=(0,), timeout=None) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-c", "diff.noprefix=false", "-C", str(root), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode in codes else None


def toplevel(path) -> Path | None:
    out = git(path, "rev-parse", "--show-toplevel")
    return Path(out.strip()) if out else None


def target(line: str) -> str | None:
    return None if line[4:] == "/dev/null" else line[6:].rstrip("\t")


def named(line: str) -> str | None:
    rest = line[len("diff --git "):]
    half = (len(rest) - 1) // 2
    return rest[2:half] if rest[half:half + 3] == " b/" and rest[2:half] == rest[half + 3:] else None


def headed(line: str, files: dict, current: str | None, added: bool) -> tuple[str | None, bool]:
    if line.startswith("--- "):
        return current, line[4:] == "/dev/null"
    if line.startswith("+++ "):
        current = target(line)
        if current:
            files[current] = None if added else set()
    elif line.startswith(("rename to ", "copy to ")):
        current = line.split(" to ", 1)[1]
        files.setdefault(current, set())
    elif current and line.startswith(("new file mode", "Binary files ")):
        files[current] = None
    return current, added


def parse_diff(diff: str) -> dict[str, set[int] | None]:
    files, current, added, header = {}, None, False, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current, added, header = named(line), False, True
        elif m := HUNK.match(line):
            header = False
            if current and files[current] is not None:
                start, count = int(m.group(1)), int(m.group(2) or 1)
                files[current].update(range(start, start + count))
        elif header:
            current, added = headed(line, files, current, added)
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
    if mode == "staged":
        found = parse_diff(required(root, *DIFF, "--cached"))
    elif mode == "changed" and has_head:
        found = {**parse_diff(required(root, *DIFF, "HEAD")), **untracked}
    else:
        found = {**{p: None for p in listed(required(root, "ls-files"))}, **untracked}
    return {p: lines for p, lines in found.items() if mode == "staged" or (root / p).is_file()}


def starts(root: Path, remote: str = "", tip: str = "HEAD") -> list[str]:
    known = f"--remotes={remote}" if remote else "--remotes"
    lines = listed(required(root, "rev-list", "--boundary", tip, "--not", known))
    return [line[1:] for line in lines if line.startswith("-")] or [EMPTY] if lines else []


def base(root: Path, found: list[str]) -> str:
    return found[0] if len(found) == 1 else (git(root, "merge-base", "--octopus", *found) or EMPTY).strip()


def joined(root: Path, found: list[str]) -> str:
    whole, *rest = found or [""]
    for start in rest:
        tree = (git(root, "merge-tree", "--write-tree", whole, start, codes=(0, 1)) or "").split("\n")[0]
        whole = (git(root, "commit-tree", tree, "-p", whole, "-p", start, "-m", "already pushed") or "").strip() if tree else ""
        if not whole:
            break
    return whole


def new_since(root: Path, found: list[str]) -> dict[str, set[int] | None]:
    diffs = [parse_diff(required(root, *DIFF, start, "HEAD")) for start in found]
    new = {}
    for rel in set.intersection(*map(set, diffs)) if diffs else ():
        parts = [diff[rel] for diff in diffs if diff[rel] is not None]
        new[rel] = set.intersection(*parts) if parts else None
    return {rel: lines for rel, lines in new.items() if (lines is None or lines) and (root / rel).is_file()}


def added_lines(root: Path, remote: str):
    commit, rel, body = "", "", False
    for line in required(root, *HISTORY, "HEAD", "--not", f"--remotes={remote}").split("\n"):
        if line.startswith("commit "):
            commit = line[len("commit "):]
        elif line.startswith("diff --git "):
            body = False
        elif line.startswith("@@ "):
            body = True
        elif line.startswith("+++ ") and not body:
            rel = target(line) or ""
        elif line.startswith("+") and body:
            yield commit, rel, line[1:]


def in_head(root: Path, rel: str) -> bool:
    return git(root, "cat-file", "-e", f"HEAD:{rel}") is not None


def origin(root: Path, rel: str, staged: bool, start: str = "HEAD") -> str:
    out = git(root, "diff", "-M", "--name-status", "--diff-filter=R", *(["--cached"] if staged else []), start) or ""
    return next((old for _, old, new in (line.split("\t") for line in out.splitlines()) if new == rel), rel)


def head_lines(root: Path, rel: str, staged: bool = False, start: str = "HEAD") -> int:
    text = git(root, "show", f"{start}:{rel}")
    if text is None:
        text = git(root, "show", f"{start}:{origin(root, rel, staged, start)}")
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
    return data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
