from .config import enabled, for_path

PROMPT = (
    "agent-guard: before you reply, ask yourself: Is this too much text? Will this confuse the user? "
    "Will this overwhelm the user? If yes, cut it down to what the user needs."
)


def prompt(cwd: str) -> str:
    return PROMPT if enabled(for_path(cwd or "."), "brevity") else ""
