import re
from pathlib import PurePosixPath

from .. import scanners

DEBUG = re.compile(
    r"\b(?:TODO|FIXME|HACK|XXX)\b|\bbreakpoint\s*\(|\bpdb\.set_trace\b|\bdebugger\s*;"
    r"|(?i:\bconsole\.debug\s*\()"
)


def is_test(rel: str) -> bool:
    path = PurePosixPath(rel.lower())
    name = path.name
    return (
        bool({"test", "tests", "__tests__", "spec"} & set(path.parts[:-1]))
        or name.startswith("test_")
        or path.stem.endswith(("_test", ".test", ".spec"))
    )


def picked(lines: set[int] | None, start: int, end: int | None = None) -> bool:
    return lines is None or bool(lines & set(range(start, (end or start) + 1)))


def ratchet(rel: str, text: str, lines) -> list[str]:
    if lines is not None and not lines:
        return []
    code = scanners.without_strings(rel, text).splitlines()
    return [f"{rel}:{k}: debug leftover or TODO marker" for k, line in enumerate(code, 1) if picked(lines, k) and DEBUG.search(line)]


def length(rel: str, text: str, lines, cfg: dict, before: int = 0) -> list[str]:
    if is_test(rel) or (lines is not None and not lines):
        return []
    errors = []
    total, max_file, max_block = len(text.splitlines()), cfg["max_file_lines"], cfg["max_block_lines"]
    if total > max_file and (lines is None or total > before):
        errors.append(f"{rel}: {total} lines (max {max_file})")
    errors += [
        f"{rel}:{start}: block is {size} lines (max {max_block})"
        for start, size in scanners.long_blocks(rel, text, max_block)
        if picked(lines, start, start + size - 1)
    ]
    return errors
