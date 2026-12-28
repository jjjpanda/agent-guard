import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path

from .core import prose
from .core.allow import guard_command
from .core.config import enabled, is_draft, load, resolve

warnings = []


class Missed(ValueError):
    pass


def contents(path: str) -> str:
    text = Path(resolve(path, "")).read_text(encoding="utf-8-sig").strip()
    if not text:
        raise ValueError(f"{path} is empty")
    return text


def check(root: Path, path: str, parts: dict[str, str], strict: bool = False) -> None:
    warnings.clear()
    cfg = load(root)
    args = prose.doc_args(cfg) if enabled(cfg, "prose") else []
    with ThreadPoolExecutor(4) as pool:
        found = dict(zip(parts, pool.map(lambda text: prose.score(text, args, root) if args else {}, parts.values())))
    failed = {name: result for name, result in found.items() if result.get("error") or not isinstance(result.get("passed"), bool)}
    if missed := [name + prose.fixes(result, "All of it") for name, result in found.items() if name not in failed and not result["passed"]]:
        if strict:
            raise Missed(f"strata found text that is hard to read, so nothing was saved. Fix {path}:\n" + "\n".join(missed) + "\nThen run:")
        warnings.append("Warning: strata found text that is hard to read. It was saved anyway, so don't run the command again. "
                        "Hints for next time:\n" + "\n".join(missed))
    if failed:
        why = next((result["error"] for result in failed.values() if result.get("error")), "it is off or not set up")
        print(f"Strata did not check all of this text: {why}")


def text(root: Path, path: str, strict: bool = False) -> str:
    found = contents(path)
    check(root, path, {f"From line {start}:": part for start, _, part in prose.sections(found) if part.strip()}, strict)
    return found


def warn() -> None:
    while warnings:
        print(warnings.pop())


def drop(path: str) -> None:
    warn()
    real = resolve(path, "")
    if is_draft(real):
        with suppress(OSError):
            Path(real).unlink()


def again(kind: str, argv: list[str], name: str) -> str:
    words = [name if before == "--as" else word for before, word in zip(["", *argv], argv)]
    return guard_command(kind, *(f'"{word}"' if re.search(r"[^\w.:/-]", word) else word for word in words))
