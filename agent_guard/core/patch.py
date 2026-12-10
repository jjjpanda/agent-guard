import re
from dataclasses import replace

from .event import Event

HEADER = re.compile(r"^\*\*\* (Add|Delete|Update) File: (.+)$")
MOVE = "*** Move to: "


def sections(text: str) -> list[list]:
    found = []
    for line in text.splitlines():
        if m := HEADER.match(line):
            found.append([m[1], m[2].strip(), []])
        elif found and line.startswith(MOVE):
            found.append(["Move", line[len(MOVE):].strip(), found[-1][2]])
        elif found and not line.startswith("*** "):
            found[-1][2].append(line)
    return found


def hunks(lines: list[str]) -> list[dict]:
    groups = [[]]
    for line in lines:
        if line.startswith("@@"):
            groups.append([])
        elif line[:1] in (" ", "-", "+") and line:
            groups[-1].append(line)
    pairs = [([row[1:] for row in g if row[0] in " -"], [row[1:] for row in g if row[0] in " +"]) for g in groups if g]
    return [{"old": "\n".join(old), "new": "\n".join(new), "replace_all": False} for old, new in pairs]


def event(kind: str, path: str, lines: list[str], base: Event) -> Event:
    if kind == "Add":
        return replace(base, tool="write", path=path, content="\n".join(row[1:] for row in lines if row.startswith("+")))
    if kind == "Delete":
        return replace(base, tool="write", path=path, content="")
    return replace(base, tool="edit", path=path, edits=hunks(lines))


def events(text: str, base: Event) -> list[Event]:
    found = [event(kind, path, lines, base) for kind, path, lines in sections(text)]
    return found or [replace(base, tool="unparsed", name="apply_patch")]
