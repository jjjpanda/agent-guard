import os
import re
from urllib.parse import urlsplit

from .event import Decision
from .shell import SEGMENTS, command, pipes, split_outside

WORDS = re.compile(r"[\s'\"`()|;&<>]+")
OPTION = re.compile(r"^(?:-+[\w-]*[=:]|[A-Za-z_]\w*=)")
SCHEME = re.compile(r"^[a-z][\w+.-]*://", re.I)
HOSTS = ("github.com", "githubusercontent.com")
EXEMPT = {"docs.github.com"}
FETCHERS = {"curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod", "xh", "aria2c", "http", "https"}
LIBRARIES = re.compile(r"urlopen|requests\.|httpx|webclient|httpclient", re.I)
USE_GH = "use the gh CLI (gh api, gh pr, gh issue, gh repo) instead"


def host(word: str) -> str:
    word = OPTION.sub("", word)
    try:
        name = (urlsplit(word if SCHEME.match(word) else "//" + word).hostname or "").rstrip(".")
    except ValueError:
        return ""
    return name if name not in EXEMPT and any(name == h or name.endswith("." + h) for h in HOSTS) else ""


def fetcher(word: str) -> bool:
    return not host(word) and os.path.basename(word).lower().removesuffix(".exe") in FETCHERS


def direct(stage: str) -> bool:
    name, args = command(stage)
    return name in FETCHERS and any(host(a) for a in args)


def check_url(url: str) -> Decision:
    return Decision("deny", f"agent-guard: {url} is GitHub; {USE_GH}.") if host(url.strip()) else Decision()


def check_segment(segment: str) -> Decision | None:
    words = WORDS.split(segment)
    hits = [w for w in words if host(w)]
    if not hits:
        return None
    if any(direct(stage) for stage in pipes(segment)):
        return Decision("deny", f"agent-guard: {hits[0]} is GitHub; {USE_GH}.")
    if any(fetcher(w) for w in words):
        return Decision("ask", f"agent-guard: {hits[0]} may be fetched without gh; {USE_GH}.")
    name, args = command(segment)
    if name == "git" and "clone" in (a.lower() for a in args):
        return Decision("ask", f"agent-guard: git clone {hits[0]}; prefer gh repo clone.")
    return None


def check_whole(command_line: str) -> list[Decision]:
    words = WORDS.split(command_line)
    hits = [w for w in words if host(w)]
    if hits and (any(fetcher(w) for w in words) or LIBRARIES.search(command_line)):
        return [Decision("ask", f"agent-guard: {hits[0]} may be fetched without gh; {USE_GH}.")]
    return []


def check(command_line: str) -> list[Decision]:
    return [d for d in map(check_segment, split_outside(SEGMENTS, command_line or "")) if d] or check_whole(command_line or "")
