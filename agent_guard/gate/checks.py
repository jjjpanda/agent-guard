from .. import scanners
from ..core import complexity, leak
from ..core.config import enabled
from ..core.ratchet import length, picked, ratchet


def comments(rel: str, text: str, lines) -> list[str]:
    return [
        f"{rel}:{c.start}: comment is banned: {c.text.strip().splitlines()[0][:60]}"
        for c in scanners.comments(rel, text)
        if picked(lines, c.start, c.end)
    ]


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
