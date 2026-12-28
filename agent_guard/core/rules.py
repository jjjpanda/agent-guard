import fnmatch
import os
import re
from pathlib import Path

from .config import GUARD_ROOT, draft, enabled, home, is_draft, matches, notes_dir, same, state_dir, store_dir, under
from .event import Decision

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
MANUAL_ONLY = "agent-guard: protected file. Ask the user to make this edit by hand, or to approve it in manual mode."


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
    return any(same(path, f) for f in HOME_FILES) or any(under(path, d) for d in HOME_DIRS)


def guard_file(path: str, cfg: dict) -> bool:
    return (
        bool(cfg["leak_patterns_file"] and same(path, cfg["leak_patterns_file"]))
        or any(same(path, p) for p in cfg["plugins"] if p.endswith(".py"))
        or under(path, GUARD_ROOT)
        or (under(path, state_dir()) and not is_draft(path))
        or (under(path, store_dir()) and not under(path, notes_dir()))
    )


def misnamed(path: str, cfg: dict) -> Decision | None:
    if not same(os.path.dirname(path), state_dir()) or is_draft(path) or os.path.exists(path):
        return None
    if git_file(path) or agent_file(path) or matches(path, cfg["protected"]):
        return None
    if re.search(r"[*?[{$]", os.path.basename(path)):
        return None
    stem, suffix = os.path.splitext(os.path.basename(path))
    name = re.sub(r"[^\w-]+", "-", stem.removeprefix("draft")).strip("-")
    right = draft(name, "json" if suffix.lower() == ".json" else "md").as_posix()
    return Decision("deny", f"agent-guard: {path} has a wrong name for the guard's temp folder, where only "
                            f"draft-<name>.md and draft-<name>.json work. Write {right} instead.", fix=True)


def private(path: str, cfg: dict) -> Decision:
    if enabled(cfg, "private") and matches(path, cfg["private"]):
        return Decision("ask", f"agent-guard: {path} is private; confirm before it is read or changed.")
    return Decision()


def protected(path: str, cfg: dict) -> bool:
    return git_file(path) or agent_file(path) or home_file(path) or guard_file(path, cfg) or matches(path, cfg["protected"])
