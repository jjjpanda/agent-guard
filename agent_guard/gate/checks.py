import re
from pathlib import PurePosixPath

from .. import scanners
from ..core import complexity, leak
from ..core.config import enabled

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


def comments(rel: str, text: str, lines) -> list[str]:
    return [
        f"{rel}:{c.start}: comment is banned: {c.text.strip().splitlines()[0][:60]}"
        for c in scanners.comments(rel, text)
        if picked(lines, c.start, c.end)
    ]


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


def complex_blocks(rel: str, text: str, lines, cfg: dict) -> list[str]:
    hits = (s for s in complexity.over(rel, text, cfg) if picked(lines, s.start, s.end))
    return [f"{rel}:{s.start}: {complexity.describe(s)}" for s in hits]


def leaks(rel: str, text: str, lines, regexes) -> list[str]:
    errors = []
    for k, line in enumerate(text.splitlines(), 1):
        if picked(lines, k):
            errors += [f"{rel}:{k}: leaks {hit}" for hit in leak.scan(line, regexes)]
    return errors


def run(rel: str, text: str, lines, cfg: dict, regexes, before: int = 0) -> list[str]:
    errors = []
    if scanners.scanner(rel):
        if enabled(cfg, "comments"):
            errors += comments(rel, text, lines)
        if enabled(cfg, "ratchet"):
            errors += ratchet(rel, text, lines)
        if enabled(cfg, "length"):
            errors += length(rel, text, lines, cfg, before)
        if enabled(cfg, "complexity"):
            errors += complex_blocks(rel, text, lines, cfg)
    if enabled(cfg, "leak"):
        errors += leaks(rel, text, lines, regexes)
    return errors
