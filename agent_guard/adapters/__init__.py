import os
from pathlib import PureWindowsPath


def working_directory(cwd: str, override: str | None) -> str:
    if not override:
        return cwd
    if os.path.isabs(override) or PureWindowsPath(override).is_absolute():
        return override
    return os.path.realpath(os.path.join(cwd, override))
