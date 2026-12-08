import sys

USAGE = "usage: guard.py claude | antigravity | codex | opencode | gate [--changed|--staged] [--run-tests] [--install-hooks] [--repo PATH | --dirty SESSION]"


def main(argv: list[str]) -> int:
    if argv[:1] == ["claude"]:
        from .adapters import claude

        return claude.main()
    if argv[:1] == ["antigravity"]:
        from .adapters import antigravity

        return antigravity.main()
    if argv[:1] == ["codex"]:
        from .adapters import codex

        return codex.main()
    if argv[:1] == ["opencode"]:
        from .adapters import opencode

        return opencode.main()
    if argv[:1] == ["gate"]:
        from .gate import main as gate

        return gate(argv[1:])
    print(USAGE, file=sys.stderr)
    return 2
