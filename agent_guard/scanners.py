import ast
import csv
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from functools import cache

CODE = {
    ".py", ".pyi", ".pyw", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".ino", ".cu", ".cuh", ".m", ".mm",
    ".java", ".kt", ".kts", ".scala", ".swift", ".dart", ".go", ".rs", ".cs", ".zig",
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".html", ".htm", ".xhtml", ".xml", ".xsd", ".xsl", ".xslt", ".svg", ".vue", ".svelte",
    ".sh", ".bash", ".zsh", ".ksh", ".ps1", ".psm1", ".psd1", ".yaml", ".yml", ".toml", ".cmake", "cmakelists.txt",
}
MARKUP = {".html", ".htm", ".xhtml", ".xml", ".xsd", ".xsl", ".xslt", ".svg", ".vue", ".svelte"}
NO_COMMENT_SYNTAX = {".md", ".markdown", ".txt", ".json", ".jsonl", ".csv", ".tsv", ".lock", ".log", ".rst", ".canvas"}
PRAGMA = re.compile(
    r"^#\s*(?:noqa|type:\s*ignore|pragma|pyright:|fmt:\s*(?:on|off|skip)|shellcheck\s)"
    r"|^(?://|/\*)\s*(?:eslint-|@ts-|prettier-ignore)"
    r"|^//go:|^//\s*\+build"
    r"|^<!--\s*AUTO:(?:START|END)\b",
    re.I,
)
CODING = re.compile(r"^#.*coding[:=]")
REQUIRES = re.compile(r"^#\s*requires\b", re.I)
SKIPPED = ("Token.Comment.Hashbang", "Token.Comment.Preproc", "Token.Comment.PreprocFile")


@dataclass(frozen=True)
class Comment:
    start: int
    end: int
    text: str


def kind(path: str) -> str:
    name = os.path.basename(path).lower()
    return name if name in CODE else os.path.splitext(name)[1]


def scanner(path: str) -> bool:
    return kind(path) in CODE


def exempt(path: str) -> bool:
    return kind(path) in NO_COMMENT_SYNTAX


def run(args: list[str], text: str = "") -> str | None:
    try:
        out = subprocess.run(args, input=text, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


@cache
def lexer(ext: str) -> str | None:
    exe = shutil.which("pygmentize")
    name = run([exe, "-N", f"x{ext}" if ext.startswith(".") else ext]) if exe else None
    return name.strip() if name and name.strip() != "text" else None


def tokens(path: str, text: str) -> list[tuple[str, int, str]] | None:
    name, exe = lexer(kind(path)), shutil.which("pygmentize")
    raw = run([exe, "-f", "raw", "-l", name, "-O", "stripnl=False,ensurenl=False,inencoding=utf-8,outencoding=utf-8"], text) if name and exe else None
    if raw is None:
        return None
    found, offset = [], 0
    for line in raw.splitlines():
        token, _, value = line.partition("\t")
        value = ast.literal_eval(value)
        found.append((token, offset, value))
        offset += len(value)
    return found


def line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def is_pragma(comment: Comment, path: str) -> bool:
    text = comment.text.strip()
    return (
        (comment.start == 1 and text.startswith("#!"))
        or bool(PRAGMA.search(text))
        or (comment.start <= 2 and bool(CODING.search(text)))
        or (kind(path) in {".ps1", ".psm1", ".psd1"} and bool(REQUIRES.search(text)))
    )


def commented(token: str) -> bool:
    return (token.startswith("Token.Comment") and not token.startswith(SKIPPED)) or token == "Token.Literal.String.Doc"


def comments(path: str, text: str) -> list[Comment] | None:
    flat = text.replace("\r\n", "\n")
    found = tokens(path, flat)
    if found is None:
        return None
    runs = []
    for token, at, value in found:
        if not commented(token):
            continue
        if runs and runs[-1][1] == at and flat[at - 1] != "\n":
            runs[-1] = (runs[-1][0], at + len(value))
        else:
            runs.append((at, at + len(value)))
    spans = (flat[a:b].rstrip("\n") for a, b in runs)
    found = [Comment(line_of(flat, a), line_of(flat, a + len(t) - 1), t) for (a, _), t in zip(runs, spans) if t.strip()]
    return [c for c in found if not is_pragma(c, path)]


def without_strings(path: str, text: str) -> str | None:
    flat = text.replace("\r\n", "\n")
    found = tokens(path, flat)
    if found is None:
        return None
    masked = ("Token.Literal.String",) + (("Token.Text",) if kind(path) in MARKUP else ())
    return "".join(re.sub(r"[^\n]", " ", v) if t.startswith(masked) else v for t, _, v in found)


def functions(path: str, text: str) -> list[dict] | None:
    exe = shutil.which("lizard")
    if not exe:
        return None
    with tempfile.TemporaryDirectory() as folder:
        target = os.path.join(folder, os.path.basename(path))
        with open(target, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        out = run([exe, "--csv", "-ENS", target])
    if out is None:
        return None
    keys = ("nloc", "ccn", "tokens", "params", "length", "location", "file", "name", "long_name", "start", "end", "nesting")
    return [dict(zip(keys, row)) for row in csv.reader(out.splitlines()) if len(row) >= len(keys)]
