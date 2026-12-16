import fnmatch
import os
from functools import lru_cache
from pathlib import Path

from .config import GUARD_ROOT, draft, home, matches, same, state_dir, under

RULE_FILES = {"agents.md", "claude.md", "gemini.md", "opencode.json", "opencode.jsonc"}
CONFIG = {
    (".claude", "*"),
    (".claude-plugin", "*"),
    (".codex", "*"),
    (".opencode", "*"),
    (".agents", "hooks.json"),
    (".agents", "guard.toml"),
    ("hooks", "hooks.json"),
    ("antigravity-cli", "settings*.json"),
}
HOME_FILES = (home() / ".claude.json", home() / ".gitconfig")
HOME_DIRS = (home() / ".claude" / "scripts", home() / ".codex", home() / ".config" / "opencode")
MANUAL_ONLY = "agent-guard: protected file. Halt and ask the user to make this edit by hand, or to approve it in manual mode."


@lru_cache
def real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def config_file(name: str, parent: str) -> bool:
    return any(parent == folder and fnmatch.fnmatch(name, glob) for folder, glob in CONFIG)


def claude_plugin(folder: Path) -> bool:
    return (folder / ".claude-plugin" / "plugin.json").is_file()


def plugin_root(path: str) -> bool:
    folder = Path(path).parent
    if claude_plugin(folder) or (folder.name == "hooks" and claude_plugin(folder.parent)):
        return True
    return (folder / "plugin.json").is_file() and (folder / "hooks.json").is_file()


def git_file(path: str) -> bool:
    return ".git" in (part.lower() for part in Path(path).parts)


def agent_file(path: str) -> bool:
    name = os.path.basename(path).lower()
    parent = os.path.basename(os.path.dirname(path)).lower()
    return name in RULE_FILES or name in {".agents", ".claude"} or config_file(name, parent) or plugin_root(path)


def home_file(path: str) -> bool:
    return any(os.path.normcase(path) == real(str(f)) for f in HOME_FILES) or any(under(path, d) for d in HOME_DIRS)


def guard_file(path: str, cfg: dict) -> bool:
    return (
        bool(cfg["leak_patterns_file"] and same(path, cfg["leak_patterns_file"]))
        or any(same(path, p) for p in cfg["plugins"] if p.endswith(".py"))
        or under(path, GUARD_ROOT)
        or (under(path, state_dir()) and not same(path, draft()))
    )


def protected(path: str, cfg: dict) -> bool:
    return git_file(path) or agent_file(path) or home_file(path) or guard_file(path, cfg) or matches(path, cfg["protected"])
