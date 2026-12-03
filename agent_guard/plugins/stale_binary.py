from pathlib import Path


def check(root: Path, cfg: dict) -> tuple[list[str], list[str]]:
    errors = []
    for binary, patterns in cfg.get("stale_binary", {}).items():
        target = root / binary
        if not target.is_file():
            errors.append(f"{binary}: binary missing; rebuild")
            continue
        built = target.stat().st_mtime
        sources = (p for pattern in ([patterns] if isinstance(patterns, str) else patterns) for p in root.glob(pattern))
        newer = next((p for p in sources if p.is_file() and p.stat().st_mtime > built + 1.0), None)
        if newer:
            errors.append(f"{binary}: stale ({newer.relative_to(root).as_posix()} is newer); rebuild")
    return errors, []
