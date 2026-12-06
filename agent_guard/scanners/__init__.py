import importlib
import os
import pkgutil
import re
from dataclasses import dataclass

from .lexer import Lines, mask

REGISTRY = {}

NO_COMMENT_SYNTAX = {".md", ".markdown", ".txt", ".json", ".csv", ".tsv", ".lock", ".log", ".rst", ".canvas"}
PRAGMA = re.compile(
    r"^#\s*(?:noqa|type:\s*ignore|pragma|pyright:|fmt:\s*(?:on|off|skip)|shellcheck\s)"
    r"|^(?://|/\*)\s*(?:eslint-|@ts-|prettier-ignore)"
    r"|^//go:|^//\s*\+build"
    r"|^<!--\s*AUTO:(?:START|END)\b",
    re.I,
)
CODING = re.compile(r"^#.*coding[:=]")
REQUIRES = re.compile(r"^#\s*requires\b", re.I)
POWERSHELL = {".ps1", ".psm1", ".psd1"}


@dataclass(frozen=True)
class Comment:
    start: int
    end: int
    text: str


def registry() -> dict:
    if not REGISTRY:
        for info in pkgutil.iter_modules(__path__):
            module = importlib.import_module(f"{__name__}.{info.name}")
            REGISTRY.update(dict.fromkeys(getattr(module, "EXTENSIONS", ()), module))
    return REGISTRY


def kind(path: str) -> str:
    name = os.path.basename(path).lower()
    return name if name in registry() else os.path.splitext(name)[1]


def scanner(path: str):
    return registry().get(kind(path))


def exempt(path: str) -> bool:
    return kind(path) in NO_COMMENT_SYNTAX


def is_pragma(comment: Comment, path: str) -> bool:
    text = comment.text.strip()
    return (
        (comment.start == 1 and text.startswith("#!"))
        or bool(PRAGMA.search(text))
        or (comment.start <= 2 and bool(CODING.search(text)))
        or (kind(path) in POWERSHELL and bool(REQUIRES.search(text)))
    )


def spans(path: str, text: str):
    module = scanner(path)
    return module.spans(text, kind(path)) if module else []


def comments(path: str, text: str) -> list[Comment]:
    lines = Lines(text)
    found = (
        Comment(lines.line(s.start), lines.line(max(s.start, s.end - 1)), text[s.start : s.end])
        for s in spans(path, text)
        if s.kind == "comment"
    )
    return [c for c in found if not is_pragma(c, path)]


def without_strings(path: str, text: str) -> str:
    return mask(text, spans(path, text), kinds=("string", "text"))


def long_blocks(path: str, text: str, limit: int) -> list[tuple[int, int]]:
    module = scanner(path)
    hook = getattr(module, "long_blocks", None)
    return hook(text, kind(path), limit) if hook else []


def complexity(path: str, text: str) -> list[tuple[str, int, int, int, int]] | None:
    hook = getattr(scanner(path), "complexity", None)
    return hook(text, kind(path)) if hook else []
