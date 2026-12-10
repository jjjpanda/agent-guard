import bisect
import re
from dataclasses import dataclass

KEYWORDS = r"\b(?:namespace|class|struct|union|enum|interface|impl|trait|mod|object|module|extern|record)\b"
CONTAINER = re.compile(KEYWORDS)
NAMED = re.compile(KEYWORDS + r"\s+[\w$]+\s*(?:<[^()]*>)?\s*$")
ASSIGNS = re.compile(r"(?:[=(\[,]|\bexport\s+default)\s*$")
OPERATOR = re.compile(r"\boperator\s*[^\w\s]*\s*$")
HERITAGE = re.compile(KEYWORDS + r"(?:\s*<|\s+[\w$]+\s*(?:<.*?>)?\s*(?::|(?:extends|implements|for|where)\b))")
PARENS = re.compile(r"\([^()]*\)")
NAME = re.compile(r"([A-Za-z_$][\w$-]*)\s*(?:<[^()]*>)?\s*(?::[^=()]*)?=?\s*$")
RECEIVER = re.compile(r"\bfunc\s*\([^)]*\)\s*")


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


def container(header: str) -> bool:
    bare = without_parens(header)
    if ASSIGNS.search(bare) and not OPERATOR.search(bare):
        return True
    head = header.split("->", 1)[0]
    cut = head.find("(")
    if cut >= 0 and CONTAINER.search(head[:cut]):
        return bool(NAMED.search(head[:cut]) or HERITAGE.search(head[:cut]))
    return bool(CONTAINER.search(without_parens(head)))


def brace_blocks(text: str, spans, limit: int) -> list[tuple[int, int]]:
    masked, lines = mask(text, spans), Lines(text)
    found, stack, last = [], [], 0
    for m in re.finditer(r"[{};]", masked):
        ch, i = m.group(), m.start()
        if ch == "{":
            inside = any(fn for fn, _ in stack)
            stack.append((not inside and not container(masked[last:i]), lines.line(i)))
        elif ch == "}" and stack:
            fn, start = stack.pop()
            length = lines.line(i) - start + 1
            if fn and length > limit:
                found.append((start, length))
        last = i + 1
    return found


def header_name(header: str) -> str:
    header = RECEIVER.sub("func ", header)
    cut = header.find("(")
    m = NAME.search(header[:cut] if cut >= 0 else header)
    return m.group(1) if m else "<block>"


def opens_control(text: str, last: int, i: int, control: re.Pattern) -> bool:
    line = re.split(r"[{}]", text[text.rfind("\n", 0, i) + 1:i])[-1].strip()
    return bool(control.match(line) or control.match(text[last:i].strip()))


def function_bodies(masked: str, control: re.Pattern) -> list[tuple[str, int, int]]:
    found, stack, last = [], [], 0
    for m in re.finditer(r"[{};]", masked):
        ch, i = m.group(), m.start()
        if ch == "{":
            header = masked[last:i]
            outer = not any(fn for fn, _, _ in stack) and not opens_control(masked, last, i, control)
            stack.append((outer and not container(header), i, header_name(header)))
        elif ch == "}" and stack:
            fn, start, name = stack.pop()
            if fn:
                found.append((name, start, i))
        last = i + 1
    return found


def brace_depth(body: str, control: re.Pattern) -> int:
    stack, deepest, last = [], 0, 0
    for m in re.finditer(r"[{};]", body):
        ch, i = m.group(), m.start()
        if ch == "{":
            stack.append(opens_control(body, last, i, control))
            deepest = max(deepest, sum(stack))
        elif ch == "}" and stack:
            stack.pop()
        last = i + 1
    return deepest


def keyword_depth(body: str, opener: re.Pattern, closer: re.Pattern) -> int:
    depth = deepest = 0
    for m in re.finditer(rf"{opener.pattern}|{closer.pattern}", body):
        depth += 1 if opener.fullmatch(m.group()) else -1
        deepest = max(deepest, depth)
    return deepest


def brace_scores(text: str, spans, branch: re.Pattern, control: re.Pattern, depth=None) -> list[tuple[str, int, int, int, int]]:
    masked, lines = mask(text, spans), Lines(text)
    scores = []
    for name, start, end in function_bodies(masked, control):
        body = masked[start + 1:end]
        nest = depth(body) if depth else brace_depth(body, control)
        scores.append((name, lines.line(start), lines.line(end), 1 + len(branch.findall(body)), nest))
    return scores
