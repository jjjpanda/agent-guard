from . import allow, shell
from .config import for_path, resolve, state_dir, under
from .event import Decision

VALUE_FLAGS = {
    "-b", "-B", "-c", "-j", "-o", "-u", "--branch", "--config", "--depth", "--filter", "--initial-branch", "--jobs",
    "--object-format", "--origin", "--reason", "--ref-format", "--reference", "--separate-git-dir", "--template",
    "--upload-pack", "--upstream-remote-name",
}


def positional(args: list[str]) -> list[str]:
    return [arg for before, arg in zip(["", *args], args) if not arg.startswith("-") and before not in VALUE_FLAGS]


def new_repo(words: list[str], cwd: str) -> str:
    found = allow.names(words[0])
    if "git" in found:
        sub, args, base = shell.git_invocation(words[1:], cwd)
        action, skip = (sub, *args[:1]), {"init": 0, "clone": 1, "worktree": 1}.get(sub)
    elif "gh" in found:
        args, base, action, skip = words[3:], cwd, tuple(words[1:3]), 1
    else:
        return ""
    if skip is None or "-h" in args or (action[0] in ("worktree", "repo") and action not in (("worktree", "add"), ("repo", "clone"))):
        return ""
    return resolve((positional(args)[skip:] or ["."])[0], base)


def check(command: str, cwd: str) -> list[Decision]:
    if "$(" in command or "`" in command:
        return []
    for words, here in allow.placed(shell.expanded(command), cwd):
        folders = for_path(resolve(".", here))["repo_folders"]
        if not folders or not (path := new_repo(words, here)) or "$" in path:
            continue
        allowed = [resolve(folder, here) for folder in folders]
        if not any(under(path, folder) for folder in (*allowed, state_dir().parent, resolve("/tmp", here))):
            return [Decision("deny", f"agent-guard: new repos and worktrees go in {' or '.join(folders)}, or the temp folder. "
                                     f"{path} is outside them. Pick a path there.", fix=True)]
    return []
