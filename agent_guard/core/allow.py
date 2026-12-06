import fnmatch
import os
import re

from .config import GUARD_ROOT, STRATA, enabled, for_path, resolve
from .shell import tokens

QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\`$]|\\.)*\"")
UNSAFE = re.compile(r"[`<>()\r]|\$\(|(?<!&)&(?!&)")
SPLIT = re.compile(r"&&|\|\||;|\||\n")
HELPERS = ("echo *", "printf *")
BUILTIN = (
    "python* -I -S guard.py gate *",
    "python* guard.py gate *",
    f"{STRATA.as_posix()} check *",
    f"{STRATA.as_posix()} score *",
)


def masked(command: str) -> str:
    return QUOTED.sub(lambda m: m.group(0)[0] + "x" * (len(m.group(0)) - 2) + m.group(0)[-1], command)


def segments(command: str) -> list[str] | None:
    mask = masked(command)
    if UNSAFE.search(mask):
        return None
    cuts = [0] + [p for m in SPLIT.finditer(mask) for p in (m.start(), m.end())] + [len(command)]
    parts = [command[cuts[i]:cuts[i + 1]].strip() for i in range(0, len(cuts), 2)]
    return [p for p in parts if p]


def word(token: str, base: str) -> str:
    if token == "-" or token.startswith("-"):
        return token
    path = resolve(token, base)
    return path.replace("\\", "/") if os.path.isfile(path) else token


def program(token: str, base: str) -> str:
    if "/" in token.replace("\\", "/"):
        return resolve(token, base).replace("\\", "/")
    return os.path.basename(token).lower().removesuffix(".exe")


def normal(text: str, base: str) -> list[str]:
    words = tokens(text)
    return [program(words[0], base)] + [word(t, base) for t in words[1:]] if words else []


def head(words: list[str], pattern: list[str]) -> list[str]:
    if words and pattern and "/" not in pattern[0]:
        return [program(os.path.basename(words[0]), "")] + words[1:]
    return words


def fits(words: list[str], pattern: list[str]) -> bool:
    if pattern and pattern[-1] == "*":
        return len(words) >= len(pattern) - 1 and fits(words[:len(pattern) - 1], pattern[:-1])
    fold, words = os.path.normcase, head(words, pattern)
    return len(words) == len(pattern) and all(fnmatch.fnmatchcase(fold(w), fold(p)) for w, p in zip(words, pattern))


def patterns(cfg: dict) -> list[list[str]]:
    builtin = [normal(p, str(GUARD_ROOT)) for p in BUILTIN]
    return builtin + [normal(p, str(base)) for base, p in cfg["allow"]]


def approved(command: str, cwd: str) -> bool:
    cfg = for_path(resolve(".", cwd))
    parts = segments(command or "")
    if not parts or not enabled(cfg, "allow"):
        return False
    known, helpers = patterns(cfg), [normal(p, cwd) for p in HELPERS]
    found = [normal(p, cwd) for p in parts]
    if not all(any(fits(w, p) for p in known + helpers) for w in found):
        return False
    return any(any(fits(w, p) for p in known) for w in found)
