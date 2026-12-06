import ast
import io
import sys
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
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.comprehension, ast.match_case)
NESTS = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith, ast.Match)


def push(code: list, token: tokenize.TokenInfo) -> None:
    if token.type == tokenize.STRING and code and code[-1].type == tokenize.STRING:
        code[-1] = tokenize.TokenInfo(tokenize.STRING, "", code[-1].start, token.end, "")
    else:
        code.append(token)


def significant(tokens: list[tokenize.TokenInfo]) -> list[tokenize.TokenInfo]:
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
    return code


def spans(text: str, ext: str) -> list[Span]:
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return scan(text, line=("#",), strings=FALLBACK_STRINGS)
    lines = Lines(text)

    def span(kind, token):
        return Span(kind, lines.offset(*token.start), lines.offset(*token.end))

    found = [span("comment", t) for t in tokens if t.type == tokenize.COMMENT]
    code = significant(tokens)
    for k, token in enumerate(code):
        if token.type != tokenize.STRING:
            continue
        before = code[k - 1].type if k else None
        after = code[k + 1].type if k + 1 < len(code) else tokenize.ENDMARKER
        docstring = before in STATEMENT_START and after in STATEMENT_END
        found.append(span("comment" if docstring else "string", token))
    return found


def functions(text: str) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
    except SyntaxError:
        return []
    return [n for n in ast.walk(tree) if isinstance(n, FUNCTIONS)]


def long_blocks(text: str, ext: str, limit: int) -> list[tuple[int, int]]:
    sizes = ((n.lineno, (n.end_lineno or n.lineno) - n.lineno + 1) for n in functions(text))
    return [(line, size) for line, size in sizes if size > limit]


def own(node: ast.AST):
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, FUNCTIONS):
            yield child
            yield from own(child)


def branches(node: ast.AST) -> int:
    if isinstance(node, ast.BoolOp):
        return len(node.values) - 1
    if isinstance(node, ast.comprehension):
        return 1 + len(node.ifs)
    return isinstance(node, BRANCHES)


def cyclomatic(function: ast.AST) -> int:
    return 1 + sum(branches(n) for n in own(function))


def deepens(parent: ast.AST, child: ast.AST) -> bool:
    is_elif = (
        isinstance(parent, ast.If)
        and isinstance(child, ast.If)
        and parent.orelse == [child]
        and child.col_offset == parent.col_offset
    )
    return isinstance(child, NESTS) and not is_elif


def nesting(node: ast.AST) -> int:
    depths = (nesting(c) + deepens(node, c) for c in ast.iter_child_nodes(node) if not isinstance(c, FUNCTIONS))
    return max(depths, default=0)


def qualified(node: ast.AST, prefix: str = ""):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (*FUNCTIONS, ast.ClassDef)):
            if isinstance(child, FUNCTIONS):
                yield prefix + child.name, child
            yield from qualified(child, f"{prefix}{child.name}.")
        else:
            yield from qualified(child, prefix)


def complexity(text: str, ext: str) -> list[tuple[str, int, int, int, int]] | None:
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
        return [(name, n.lineno, n.end_lineno or n.lineno, cyclomatic(n), nesting(n)) for name, n in qualified(tree)]
    except SyntaxError:
        return None
    except RecursionError:
        depth = sys.getrecursionlimit()
        return [("<module>", 1, len(text.splitlines()), depth, depth)]
