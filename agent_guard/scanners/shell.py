import re

from .lexer import Span, brace_scores, find_end, keyword_depth, scan

EXTENSIONS = {
    ".sh", ".bash", ".zsh", ".ksh",
    ".ps1", ".psm1", ".psd1",
    ".yaml", ".yml", ".toml",
    ".cmake", "cmakelists.txt",
}
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
SH_STRINGS = (("'", "'", None, False), ('"', '"', "\\", False), ("`", "`", "\\", False))
PS_STRINGS = (('@"', '"@', None, False), ("@'", "'@", None, False), ('"', '"', "`", False), ("'", "'", None, False))
TOML_STRINGS = (('"""', '"""', "\\", False), ("'''", "'''", None, False), ('"', '"', "\\", True), ("'", "'", None, True))
YAML_STRINGS = (('"', '"', "\\", True), ("'", "'", None, True))
CMAKE_STRINGS = (('"', '"', "\\", False), ("[[", "]]", None, False))
CMAKE_BRACKET = re.compile(r"#\[(=*)\[")
SH = {".sh", ".bash", ".zsh", ".ksh"}
POWERSHELL = {".ps1", ".psm1", ".psd1"}
SH_BRANCH = re.compile(r"(?<![\w-])(?:if|elif|for|while|until|case)(?![\w=-])|&&|\|\|")
SH_OPEN = re.compile(r"(?<![\w-])(?:if|for|while|until|case|select)(?![\w=-])")
SH_CLOSE = re.compile(r"(?<![\w-])(?:fi|done|esac)(?![\w=-])")
PS_BRANCH = re.compile(r"\b(?:if|elseif|for|foreach|while|until|catch|trap)\b|-and\b|-or\b|&&|\|\|", re.I)
PS_CONTROL = re.compile(r"(?:if|elseif|else|for|foreach|while|do|switch|try|catch|finally)\b", re.I)
NEVER = re.compile(r"(?!)")
BLOCK_SCALAR = re.compile(r"[|>][0-9+-]{0,2}[ \t]*(?:#[^\r\n]*)?(?=\r?\n|$)")


def heredoc(text: str, i: int) -> Span | None:
    m = HEREDOC.match(text, i)
    if not m:
        return None
    body = text.find("\n", m.end())
    if body < 0:
        return None
    end = re.compile(rf"^\s*{m.group(2)}\s*$", re.M).search(text, body + 1)
    return Span("string", body + 1, end.end() if end else len(text))


def indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def block_scalar(text: str, i: int) -> Span | None:
    start = text.rfind("\n", 0, i) + 1
    if not text[start:i].rstrip().endswith((":", "-", "?")) or not BLOCK_SCALAR.match(text, i):
        return None
    body = text.find("\n", i)
    if body < 0:
        return None
    base, end = indent(text[start:i]), body + 1
    while end < len(text):
        stop = text.find("\n", end)
        line = text[end : len(text) if stop < 0 else stop]
        if line.strip() and indent(line) <= base:
            break
        end = len(text) if stop < 0 else stop + 1
    return Span("string", body + 1, end)


def cmake_bracket(text: str, i: int) -> Span | None:
    m = CMAKE_BRACKET.match(text, i)
    return Span("comment", i, find_end(text, "]" + m.group(1) + "]", m.end())) if m else None


def spans(text: str, ext: str) -> list[Span]:
    if ext in POWERSHELL:
        return scan(text, line=("#",), blocks=(("<#", "#>"),), strings=PS_STRINGS, breaks=" \t\n;|&({")
    if ext == ".toml":
        return scan(text, line=("#",), strings=TOML_STRINGS)
    if ext in (".yaml", ".yml"):
        return scan(text, line=("#",), strings=YAML_STRINGS, breaks=" \t\n", special=block_scalar)
    if ext in (".cmake", "cmakelists.txt"):
        return scan(text, line=("#",), strings=CMAKE_STRINGS, special=cmake_bracket)
    return scan(text, line=("#",), strings=SH_STRINGS, breaks=" \t\n;|&", special=heredoc)


def complexity(text: str, ext: str) -> list[tuple[str, int, int, int, int]]:
    if ext in POWERSHELL:
        return brace_scores(text, spans(text, ext), PS_BRANCH, PS_CONTROL)
    if ext in SH:
        return brace_scores(text, spans(text, ext), SH_BRANCH, NEVER, lambda body: keyword_depth(body, SH_OPEN, SH_CLOSE))
    return []
