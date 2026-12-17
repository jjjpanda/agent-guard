from .. import scanners
from ..core import leak
from ..core.config import enabled
from ..core.ratchet import complex_blocks, length, picked, ratchet


def comments(rel: str, text: str, lines, tokens) -> list[str]:
    return [
        f"{rel}:{c.start}: comment is banned: {c.text.strip().splitlines()[0][:60]}"
        for c in scanners.comment_spans(rel, text, tokens)
        if picked(lines, c.start, c.end)
    ]


def leaks(rel: str, text: str, lines, regexes) -> list[str]:
    errors = []
    for k, line in enumerate(text.splitlines(), 1):
        if picked(lines, k):
            errors += [f"{rel}:{k}: leaks {hit}" for hit in leak.scan(line, regexes)]
    return errors


def scan(rel: str, text: str, lines, cfg: dict, warnings: list[str], root) -> list[str]:
    if not (enabled(cfg, "comments") or enabled(cfg, "ratchet")) or lines == set():
        return []
    tokens = scanners.tokens(rel, text, root)
    if tokens is None:
        warnings.append(f"{rel}: lexer unavailable or failed; comment and debug checks skipped")
        return []
    errors = comments(rel, text, lines, tokens) if enabled(cfg, "comments") else []
    if enabled(cfg, "ratchet"):
        errors += ratchet(rel, scanners.masked_code(rel, tokens), lines)
    return errors


def run(rel: str, text: str, lines, cfg: dict, regexes, before: int, warnings: list[str], root) -> list[str]:
    errors = []
    if scanners.scanner(rel):
        errors += scan(rel, text, lines, cfg, warnings, root)
        wanted = enabled(cfg, "length") or enabled(cfg, "complexity")
        found = scanners.functions(rel, text, root) if wanted and (lines is None or lines) else None
        if enabled(cfg, "length"):
            errors += length(rel, text, lines, cfg, before, found)
        if enabled(cfg, "complexity"):
            errors += complex_blocks(rel, lines, cfg, found)
    if enabled(cfg, "leak"):
        errors += leaks(rel, text, lines, regexes)
    return errors
