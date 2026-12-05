import os
import re

from .event import Decision
from .shell import SEGMENTS, tokens

GITHUB = re.compile(r"^(?:https?://|git@)?(?:[\w-]+\.)*(?:github\.com|githubusercontent\.com)(?:[/:?#]|$)", re.I)
FETCHERS = {"curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm", "http", "https", "xh"}
USE_GH = "use the gh CLI (gh api, gh pr, gh issue, gh repo) instead"


def is_github(url: str) -> bool:
    return bool(GITHUB.match(url.strip().strip("\"'")))


def check_url(url: str) -> Decision:
    return Decision("deny", f"agent-guard: {url} is GitHub; {USE_GH}.") if is_github(url) else Decision()


def check(command_line: str):
    for segment in SEGMENTS.split(command_line or ""):
        for stage in segment.split("|"):
            words = tokens(stage)
            urls = [w for w in words if is_github(w)]
            names = {os.path.basename(w).lower().removesuffix(".exe") for w in words}
            if urls and names & FETCHERS:
                yield Decision("deny", f"agent-guard: {stage.strip()} hits GitHub; {USE_GH}.")
            elif urls and {"git", "clone"} <= names:
                yield Decision("ask", f"agent-guard: git clone {urls[0]}; prefer gh repo clone.")
