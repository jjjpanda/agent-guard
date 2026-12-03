import bisect
import re
from dataclasses import dataclass

CONTAINER = re.compile(
    r"\b(?:namespace|class|struct|union|enum|interface|impl|trait|mod|object|module|extern|record)\b|=\s*$"
)
PARENS = re.compile(r"\([^()]*\)")


@dataclass(frozen=True)
class Span:
    kind: str
    start: int
    end: int


class Lines:
    def __init__(self, text: str):
        self.starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def line(self, index: int) -> int:
        return bisect.bisect_right(self.starts, index)

    def offset(self, row: int, col: int) -> int:
        return self.starts[row - 1] + col


def find_end(text: str, marker: str, start: int) -> int:
    end = text.find(marker, start)
    return len(text) if end < 0 else end + len(marker)


def line_comment(text: str, i: int, markers, breaks: str | None) -> Span | None:
    for marker in markers:
        if text.startswith(marker, i) and (breaks is None or i == 0 or text[i - 1] in breaks):
            end = text.find("\n", i)
            return Span("comment", i, len(text) if end < 0 else end)
    return None


def block_comment(text: str, i: int, blocks) -> Span | None:
    for opener, closer in blocks:
        if text.startswith(opener, i):
            return Span("comment", i, find_end(text, closer, i + len(opener)))
    return None


def string(text: str, i: int, strings) -> Span | None:
    for opener, closer, escape, single_line in strings:
        if not text.startswith(opener, i):
            continue
        j, n = i + len(opener), len(text)
        while j < n and not text.startswith(closer, j):
            if escape and text[j] == escape:
                j += 1
            elif single_line and text[j] == "\n":
                return Span("string", i, j)
            j += 1
        return Span("string", i, min(n, j + len(closer)))
    return None


def scan(text: str, line=(), blocks=(), strings=(), breaks: str | None = None, special=None) -> list[Span]:
    spans, i, n, deferred = [], 0, len(text), None
    while i < n:
        if deferred and i >= deferred.start:
            spans.append(deferred)
            i, deferred = max(deferred.end, i + 1), None
            continue
        span = special(text, i) if special else None
        if span and span.start > i:
            deferred, span = deferred or span, None
        span = span or block_comment(text, i, blocks) or line_comment(text, i, line, breaks) or string(text, i, strings)
        if span:
            spans.append(span)
            i = max(span.end, i + 1)
        else:
            i += 1
    return spans + ([deferred] if deferred else [])


def mask(text: str, spans, kinds=("comment", "string", "text")) -> str:
    chars = list(text)
    for span in spans:
        if span.kind in kinds:
            for k in range(span.start, span.end):
                if chars[k] != "\n":
                    chars[k] = " "
    return "".join(chars)


def without_parens(text: str) -> str:
    while (stripped := PARENS.sub("", text)) != text:
        text = stripped
    return text


def brace_blocks(text: str, spans, limit: int) -> list[tuple[int, int]]:
    masked, lines = mask(text, spans), Lines(text)
    found, stack, last = [], [], 0
    for m in re.finditer(r"[{};]", masked):
        ch, i = m.group(), m.start()
        if ch == "{":
            inside = any(fn for fn, _ in stack)
            stack.append((not inside and not CONTAINER.search(without_parens(masked[last:i])), lines.line(i)))
        elif ch == "}" and stack:
            fn, start = stack.pop()
            length = lines.line(i) - start + 1
            if fn and length > limit:
                found.append((start, length))
        last = i + 1
    return found
