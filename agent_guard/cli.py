import sys

USAGE = "usage: guard.py claude | antigravity | codex | opencode | gate [--changed|--staged|--push REMOTE] [--run-tests] [--install-hooks] [--repo PATH] | squash REMOTE --as NAME [--repo PATH] | review ask|take|round|answer|show | team status|take|... | feedback add|list|show|close | message send|list|read | freezes | report ID FILE"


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
    if argv == ["freezes"] or (argv[:1] == ["report"] and len(argv) == 3):
        from .core import db

        return db.main(argv)
    if argv[:1] == ["squash"]:
        from . import squash

        return squash.main(argv[1:])
    if argv[:1] == ["review"]:
        from . import review

        return review.main(argv[1:])
    if argv[:1] == ["team"]:
        from . import team

        return team.main(argv[1:])
    if argv[:1] == ["feedback"]:
        from . import feedback

        return feedback.main(argv[1:])
    if argv[:1] == ["message"]:
        from . import message

        return message.main(argv[1:])
    print(USAGE, file=sys.stderr)
    return 2
