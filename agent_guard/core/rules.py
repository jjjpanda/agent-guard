import fnmatch
import os

from .config import GUARD_ROOT, STATE_DIR, matches, same, under

RULE_FILES = {"agents.md", "claude.md", "gemini.md"}
MANUAL_ONLY = "agent-guard: protected file. Halt and ask the user to make this edit by hand, or to approve it in manual mode."


def protected(path: str, cfg: dict) -> bool:
    name = os.path.basename(path).lower()
    parent = os.path.basename(os.path.dirname(path)).lower()
    return (
        name in RULE_FILES
        or name in {".agents", ".claude"}
        or (parent == ".claude" and fnmatch.fnmatch(name, "settings*.json"))
        or (parent == ".agents" and name in {"hooks.json", "guard.toml"})
        or (parent == "hooks" and name == "hooks.json")
        or bool(cfg["leak_patterns_file"] and same(path, cfg["leak_patterns_file"]))
        or under(path, GUARD_ROOT)
        or under(path, STATE_DIR)
        or matches(path, cfg["protected"])
    )
