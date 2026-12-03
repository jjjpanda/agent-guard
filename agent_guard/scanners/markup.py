import re

from . import javascript
from .lexer import Span, find_end, scan

EXTENSIONS = {".html", ".htm", ".xhtml", ".xml", ".xsd", ".xsl", ".xslt", ".svg", ".vue", ".svelte"}
OPENER = re.compile(r"<!--|<!\[CDATA\[|<(script|style)\b[^>]*>", re.I)
CSS_STRINGS = (('"', '"', "\\", True), ("'", "'", "\\", True))


def embedded(tag: str, body: str, offset: int) -> list[Span]:
    found = javascript.spans(body, ".js") if tag == "script" else scan(body, blocks=(("/*", "*/"),), strings=CSS_STRINGS)
    return [Span(s.kind, s.start + offset, s.end + offset) for s in found]


def spans(text: str, ext: str) -> list[Span]:
    found, i = [], 0
    while m := OPENER.search(text, i):
        if m.start() > i:
            found.append(Span("text", i, m.start()))
        if m.group() == "<!--":
            i = find_end(text, "-->", m.end())
            found.append(Span("comment", m.start(), i))
        elif m.group(1) is None:
            i = find_end(text, "]]>", m.end())
            found.append(Span("string", m.start(), i))
        else:
            tag = m.group(1).lower()
            close = re.compile(rf"</{tag}\s*>", re.I).search(text, m.end())
            body_end = close.start() if close else len(text)
            found += embedded(tag, text[m.end() : body_end], m.end())
            i = close.end() if close else len(text)
    if i < len(text):
        found.append(Span("text", i, len(text)))
    return found
