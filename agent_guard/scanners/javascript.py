import re

from .lexer import Span, brace_blocks, find_end

EXTENSIONS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
WORD = re.compile(r"[A-Za-z0-9_$]+")
REGEX_AFTER = set("(,=:[!&|?{};+-*%<>~^") | {"", "return", "typeof", "case", "do", "else", "in", "of", "new",
                                              "delete", "void", "throw", "yield", "await", "instanceof"}
JSX_START = re.compile(r"<(?:>|[A-Za-z_$][\w$.:-]*(?!\s*(?:,|extends\b))(?![\w$.:-]))")


def quoted(text: str, i: int) -> int:
    j, n, quote = i + 1, len(text), text[i]
    while j < n and text[j] != quote:
        if text[j] == "\\":
            j += 1
        elif text[j] == "\n":
            return j
        j += 1
    return min(n, j + 1)


def regex(text: str, i: int) -> int | None:
    j, n, in_class = i + 1, len(text), False
    while j < n:
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "\n":
            return None
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            m = WORD.match(text, j + 1)
            return m.end() if m else j + 1
        j += 1
    return None


def template(text: str, i: int) -> tuple[int, bool]:
    j, n = i, len(text)
    while j < n:
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == "`":
            return j + 1, False
        if text.startswith("${", j):
            return j + 2, True
        j += 1
    return n, False


def children(text: str, i: int, stack: list, found: list) -> tuple[int, str | None]:
    n = len(text)
    j = min((k for k in (text.find("<", i), text.find("{", i)) if k >= 0), default=n)
    if j > i:
        found.append(Span("text", i, j))
    if j >= n:
        return n, None
    if text[j] == "{":
        stack.append(["expr", 0])
        return j + 1, "{"
    if text.startswith("</", j):
        stack[-1][1] -= 1
        if stack[-1][1] == 0:
            stack.pop()
            return find_end(text, ">", j), ")"
        return find_end(text, ">", j), None
    stack.append(["tag", 0])
    return j + 1, None


def tag(text: str, i: int, stack: list, found: list) -> tuple[int, str | None]:
    c = text[i]
    if text.startswith("//", i):
        end = text.find("\n", i)
        end = len(text) if end < 0 else end
        found.append(Span("comment", i, end))
        return end, None
    if text.startswith("/*", i):
        end = find_end(text, "*/", i + 2)
        found.append(Span("comment", i, end))
        return end, None
    if c in "'\"":
        end = quoted(text, i)
        found.append(Span("string", i, end))
        return end, None
    if c == "{":
        stack.append(["expr", 0])
        return i + 1, "{"
    if text.startswith("/>", i):
        stack.pop()
        return i + 2, None if stack and stack[-1][0] == "children" else ")"
    if c == ">":
        stack.pop()
        if stack and stack[-1][0] == "children":
            stack[-1][1] += 1
        else:
            stack.append(["children", 1])
        return i + 1, None
    return i + 1, None


def spans(text: str, ext: str) -> list[Span]:
    jsx = ext in (".jsx", ".tsx")
    found, depth, prev, i, n = [], [], "", 0, len(text)
    while i < n:
        mode = depth[-1][0] if depth else ""
        if mode in ("children", "tag"):
            i, after = (children if mode == "children" else tag)(text, i, depth, found)
            prev = after or prev
            continue
        c, opened = text[i], False
        if c.isspace():
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
            found.append(Span("comment", i, end))
            i = end
            continue
        if text.startswith("/*", i):
            end = find_end(text, "*/", i + 2)
            found.append(Span("comment", i, end))
            i = end
            continue
        if c in "'\"":
            end = quoted(text, i)
        elif c == "`" or (c == "}" and depth and depth[-1] == ["tpl", 0]):
            if c == "}":
                depth.pop()
            end, opened = template(text, i + 1)
            if opened:
                depth.append(["tpl", 0])
        elif c == "}" and depth and depth[-1] == ["expr", 0]:
            depth.pop()
            prev, i = "}", i + 1
            continue
        elif c == "/" and prev in REGEX_AFTER and (end := regex(text, i)):
            pass
        elif jsx and c == "<" and prev in REGEX_AFTER and JSX_START.match(text, i):
            depth.append(["tag", 0])
            i += 1
            continue
        else:
            m = WORD.match(text, i)
            if m:
                prev, i = m.group(), m.end()
                continue
            if depth and c in "{}":
                depth[-1][1] += 1 if c == "{" else -1
            prev, i = c, i + 1
            continue
        found.append(Span("string", i, end))
        prev, i = "{" if opened else '"', end
    return found


def long_blocks(text: str, ext: str, limit: int) -> list[tuple[int, int]]:
    return brace_blocks(text, spans(text, ext), limit)
