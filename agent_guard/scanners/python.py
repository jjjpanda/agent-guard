import ast
import io
import tokenize

from .lexer import Lines, Span, scan

EXTENSIONS = {".py", ".pyi", ".pyw"}
FALLBACK_STRINGS = (
    ('"""', '"""', "\\", False),
    ("'''", "'''", "\\", False),
    ('"', '"', "\\", True),
    ("'", "'", "\\", True),
)
STATEMENT_START = {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, None}
STATEMENT_END = {tokenize.NEWLINE, tokenize.ENDMARKER}


def push(code: list, token: tokenize.TokenInfo) -> None:
    if token.type == tokenize.STRING and code and code[-1].type == tokenize.STRING:
        code[-1] = tokenize.TokenInfo(tokenize.STRING, "", code[-1].start, token.end, "")
    else:
        code.append(token)


def spans(text: str, ext: str) -> list[Span]:
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return scan(text, line=("#",), strings=FALLBACK_STRINGS)
    lines = Lines(text)

    def span(kind, token):
        return Span(kind, lines.offset(*token.start), lines.offset(*token.end))

    found = [span("comment", t) for t in tokens if t.type == tokenize.COMMENT]
    code, opened = [], []
    for token in tokens:
        name = tokenize.tok_name[token.type]
        if name.endswith("STRING_START"):
            opened.append(token)
        elif name.endswith("STRING_END") and opened:
            start = opened.pop()
            if not opened:
                push(code, tokenize.TokenInfo(tokenize.STRING, "", start.start, token.end, ""))
        elif not opened and token.type not in (tokenize.NL, tokenize.COMMENT):
            push(code, token)
    for k, token in enumerate(code):
        if token.type != tokenize.STRING:
            continue
        before = code[k - 1].type if k else None
        after = code[k + 1].type if k + 1 < len(code) else tokenize.ENDMARKER
        docstring = before in STATEMENT_START and after in STATEMENT_END
        found.append(span("comment" if docstring else "string", token))
    return found


def long_blocks(text: str, ext: str, limit: int) -> list[tuple[int, int]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    functions = (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    sizes = ((n.lineno, (n.end_lineno or n.lineno) - n.lineno + 1) for n in functions)
    return [(line, size) for line, size in sizes if size > limit]
