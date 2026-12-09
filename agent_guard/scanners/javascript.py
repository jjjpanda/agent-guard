import re

from .lexer import Span, brace_blocks, brace_scores, find_end

EXTENSIONS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
BRANCH = re.compile(r"\b(?:if|for|while|case|catch)\b|&&|\|\||\?\?")
CONTROL = re.compile(r"(?:if|else|for|while|do|switch|try|catch|finally)\b")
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
    if c == "<":
        stack[-1][1] += 1
        return i + 1, None
    if c == ">" and stack[-1][1]:
        stack[-1][1] -= 1
        return i + 1, None
    if c == ">":
        stack.pop()
        if stack and stack[-1][0] == "children":
            stack[-1][1] += 1
        else:
            stack.append(["children", 1])
        return i + 1, None
    return i + 1, None


def comment(text: str, i: int, found: list) -> int | None:
    if text.startswith("//", i):
        end = text.find("\n", i)
        end = len(text) if end < 0 else end
    elif text.startswith("/*", i):
        end = find_end(text, "*/", i + 2)
    else:
        return None
    found.append(Span("comment", i, end))
    return end


def literal(text: str, i: int, depth: list, prev: str) -> tuple[int, bool] | None:
    c = text[i]
    if c in "'\"":
        return quoted(text, i), False
    if c == "`" or (c == "}" and depth and depth[-1] == ["tpl", 0]):
        if c == "}":
            depth.pop()
        end, opened = template(text, i + 1)
        if opened:
            depth.append(["tpl", 0])
        return end, opened
    if c == "/" and prev in REGEX_AFTER and (end := regex(text, i)):
        return end, False
    return None


def code(text: str, i: int, depth: list, prev: str, jsx: bool) -> tuple[int, str]:
    c = text[i]
    if c == "}" and depth and depth[-1] == ["expr", 0]:
        depth.pop()
        return i + 1, "}"
    if jsx and c == "<" and prev in REGEX_AFTER and JSX_START.match(text, i):
        depth.append(["tag", 0])
        return i + 1, prev
    if m := WORD.match(text, i):
        return m.end(), m.group()
    if depth and c in "{}":
        depth[-1][1] += 1 if c == "{" else -1
    return i + 1, c


def step(text: str, i: int, depth: list, prev: str, found: list, jsx: bool) -> tuple[int, str]:
    mode = depth[-1][0] if depth else ""
    if mode in ("children", "tag"):
        i, after = (children if mode == "children" else tag)(text, i, depth, found)
        return i, after or prev
    if text[i].isspace():
        return i + 1, prev
    if (end := comment(text, i, found)) is not None:
        return end, prev
    if (hit := literal(text, i, depth, prev)) is not None:
        found.append(Span("string", i, hit[0]))
        return hit[0], "{" if hit[1] else '"'
    return code(text, i, depth, prev, jsx)


def spans(text: str, ext: str) -> list[Span]:
    jsx = ext in (".jsx", ".tsx")
    found, depth, prev, i = [], [], "", 0
    while i < len(text):
        i, prev = step(text, i, depth, prev, found, jsx)
    return found


def long_blocks(text: str, ext: str, limit: int) -> list[tuple[int, int]]:
    return brace_blocks(text, spans(text, ext), limit)


def complexity(text: str, ext: str) -> list[tuple[str, int, int, int, int]]:
    return brace_scores(text, spans(text, ext), BRANCH, CONTROL)
