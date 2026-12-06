import re
from pathlib import Path

from .files import git

AGENTS = r"claude|anthropic|copilot|openai|chatgpt|gpt-?\d|gemini|cursor|codex|devin|aider|windsurf|antigravity|\bai\b|\bllm\b|🤖"
ATTRIBUTION = re.compile(rf"^\s*(co-authored-by:.*({AGENTS})|.*generated (with|by)\b.*({AGENTS})|.*🤖)", re.I)
EMAIL = re.compile(r"[\w.+-]+@(?:[\w-]+\.)+[A-Za-z]{2,}\b")
SCISSORS = re.compile(r"^\S+ -+ >8 -+$", re.M)
PRIVATE = re.compile(r"@users\.noreply\.github\.com$", re.I)


def message(path: Path) -> list[str]:
    text = SCISSORS.split(path.read_text(encoding="utf-8", errors="replace"), 1)[0]
    lines = [line for line in text.splitlines() if not line.startswith("#")]
    found = [f"commit message has an agent attribution: {line.strip()}" for line in lines if ATTRIBUTION.match(line)]
    return found + public([m.group(0) for line in lines for m in EMAIL.finditer(line)], "commit message")


def identity(root: Path) -> list[str]:
    found = []
    for role in ("AUTHOR", "COMMITTER"):
        ident = git(root, "var", f"GIT_{role}_IDENT") or ""
        found += public([m.group(0) for m in EMAIL.finditer(ident)] or [ident.strip() or "none"], role.lower())
    return found


def public(emails: list[str], where: str) -> list[str]:
    return [f"{where} uses a public email: {email} (use a GitHub noreply address)" for email in emails if not PRIVATE.search(email)]
