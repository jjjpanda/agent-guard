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
            found[-1][0] = "Move"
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
    pairs = [([l[1:] for l in g if l[0] in " -"], [l[1:] for l in g if l[0] in " +"]) for g in groups if g]
    return [{"old": "\n".join(old), "new": "\n".join(new), "replace_all": False} for old, new in pairs]


def event(kind: str, path: str, lines: list[str], base: Event) -> Event:
    if kind == "Add":
        return replace(base, tool="write", path=path, content="\n".join(l[1:] for l in lines if l.startswith("+")))
    if kind == "Delete":
        return replace(base, tool="write", path=path, content="")
    if kind == "Update":
        return replace(base, tool="edit", path=path, edits=hunks(lines))
    return replace(base, tool="tool", name="apply_patch move")


def events(text: str, base: Event) -> list[Event]:
    found = [event(kind, path, lines, base) for kind, path, lines in sections(text)]
    return found or [replace(base, tool="tool", name="apply_patch")]
