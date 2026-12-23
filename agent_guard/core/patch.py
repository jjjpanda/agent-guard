import re
from dataclasses import replace

from .event import Event

HEADER = re.compile(r"^\s*\*\*\* (Add|Delete|Update) File: (.+)$")
MOVE = "*** Move to: "


def sections(text: str) -> list[tuple[str, str]]:
    found = []
    for line in text.splitlines():
        if m := HEADER.match(line):
            found.append((m[1], m[2].strip()))
        elif found and line.lstrip().startswith(MOVE):
            found.append(("Move", line.lstrip()[len(MOVE):].strip()))
    return found


def events(text: str, base: Event) -> list[Event]:
    found = [replace(base, tool="write" if kind in ("Add", "Delete") else "edit", path=path) for kind, path in sections(text)]
    return found or [replace(base, tool="unparsed", name=base.name or "apply_patch")]
