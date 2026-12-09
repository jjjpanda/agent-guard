import re

from .lexer import Span, brace_blocks, brace_scores, find_end, scan

EXTENSIONS = {
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".ino",
    ".cu", ".cuh", ".m", ".mm",
    ".java", ".kt", ".kts", ".scala", ".swift", ".dart",
    ".go", ".rs", ".cs", ".zig",
}
CPP_RAW = re.compile(r'(?:u8|[uUL])?R"([^()\\\s]{0,16})\(')
RUST_RAW = re.compile(r'b?r(#*)"')
BRANCH = re.compile(r"\b(?:if|for|foreach|while|case|catch|when|guard)\b|&&|\|\|")
CONTROL = re.compile(r"(?:if|else|for|foreach|while|do|switch|try|catch|finally|loop|match|select|when|guard|defer)\b|unsafe\s*$")
CHAR = re.compile(r"'(?:\\.[^'\n]{0,10}|[^\\'\n])'")
STRINGS = (('"', '"', "\\", True),)
DART_STRINGS = (("r'''", "'''", None, False), ('r"""', '"""', None, False), ("r'", "'", None, True), ('r"', '"', None, True),
                ("'''", "'''", "\\", False), ("'", "'", "\\", True), *STRINGS)


def identifier_before(text: str, i: int) -> bool:
    return i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_")


def verbatim(text: str, i: int, start: int) -> Span:
    j, n = start, len(text)
    while j < n:
        if text[j] == '"':
            if text.startswith('""', j):
                j += 2
                continue
            return Span("string", i, j + 1)
        j += 1
    return Span("string", i, n)


def nested_comment(text: str, i: int) -> Span:
    depth, j, n = 0, i, len(text)
    while j < n:
        if text.startswith("/*", j):
            depth, j = depth + 1, j + 2
        elif text.startswith("*/", j):
            depth, j = depth - 1, j + 2
            if depth == 0:
                return Span("comment", i, j)
        else:
            j += 1
    return Span("comment", i, n)


def special_for(ext: str):
    def special(text: str, i: int) -> Span | None:
        c = text[i]
        if text.startswith('"""', i):
            return Span("string", i, find_end(text, '"""', i + 3))
        if c == "'" and ext != ".dart":
            m = CHAR.match(text, i)
            return Span("string", i, m.end()) if m else Span("code", i, i + 1)
        if c == "`" and ext == ".go":
            return Span("string", i, find_end(text, "`", i + 1))
        if ext == ".rs" and text.startswith("/*", i):
            return nested_comment(text, i)
        return None if identifier_before(text, i) else prefixed(text, i)

    def prefixed(text: str, i: int) -> Span | None:
        c = text[i]
        if c in "uULR" and (m := CPP_RAW.match(text, i)):
            return Span("string", i, find_end(text, ")" + m.group(1) + '"', m.end()))
        if c in "br" and ext == ".rs" and (m := RUST_RAW.match(text, i)):
            return Span("string", i, find_end(text, '"' + m.group(1), m.end()))
        if ext == ".cs" and (m := re.match(r'(?:\$@|@\$|@)"', text[i : i + 3])):
            return verbatim(text, i, i + m.end())
        return None

    return special


def spans(text: str, ext: str) -> list[Span]:
    strings = DART_STRINGS if ext == ".dart" else STRINGS
    return scan(text, line=("//",), blocks=(("/*", "*/"),), strings=strings, special=special_for(ext))


def long_blocks(text: str, ext: str, limit: int) -> list[tuple[int, int]]:
    return brace_blocks(text, spans(text, ext), limit)


def complexity(text: str, ext: str) -> list[tuple[str, int, int, int, int]]:
    return brace_scores(text, spans(text, ext), BRANCH, CONTROL)
