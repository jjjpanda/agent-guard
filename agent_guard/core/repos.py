import re

from . import allow, shell
from .config import for_path, resolve, state_dir, under
from .event import Decision

VALUE_FLAGS = {
    "-b", "-B", "-c", "-j", "-o", "-u", "--branch", "--config", "--depth", "--filter", "--initial-branch", "--jobs",
    "--object-format", "--origin", "--reason", "--ref-format", "--reference", "--separate-git-dir", "--template",
    "--upload-pack", "--upstream-remote-name",
}
# Quoted text, escapes and comments are matched first, so they stay as they are. A backtick at a line end is PowerShell's, not a pair.
SUBSTITUTION = re.compile(r"""'[^']*'|"(?:\\.|[^"\\$`])*"|\\.|(?<![^\s;&|(])#[^\n]*|\$\(([^()]*)\)|`(?![\r\n])([^`]*)`""")
PLACEHOLDER = re.compile("\\$\0([0-9]+)")


def collapsed(command: str) -> tuple[str, list[str]]:
    inner: list[str] = []

    def hold(found: re.Match) -> str:
        if found.lastindex is None:
            return found[0]
        inner.append(found[found.lastindex])
        return f"$\0{len(inner) - 1}"

    while (replaced := SUBSTITUTION.sub(hold, command)) != command:
        command = replaced
    return command, inner


def positional(args: list[str]) -> list[str]:
    return [arg for before, arg in zip(["", *args], args) if not arg.startswith("-") and before not in VALUE_FLAGS]


def new_repo(words: list[str], cwd: str) -> str:
    found = allow.names(words[0])
    if "git" in found:
        sub, args, base = shell.git_invocation(words[1:], cwd)
    elif "gh" in found and words[1:3] == ["repo", "clone"]:
        sub, args, base = "clone", words[3:], cwd
    else:
        return ""
    makes = sub in ("init", "clone") or (sub == "worktree" and args[:1] == ["add"])
    if not makes or {"-h", "--help"} & set(args):
        return ""
    return resolve((positional(args)[sub != "init":] or ["."])[0], base)


def temp_folders(cwd: str) -> list[str]:
    return [str(state_dir().parent), resolve("/tmp", cwd)]


def check(command: str, cwd: str) -> list[Decision]:
    return check_outer(*collapsed(command), cwd)


def check_outer(command: str, inner: list[str], cwd: str) -> list[Decision]:
    for segment, here in shell.segments(command, cwd):
        for number in PLACEHOLDER.findall(segment):
            if decisions := check_outer(inner[int(number)], inner, here):
                return decisions
    for words, here in allow.placed(shell.expanded(command), cwd):
        folders = for_path(resolve(".", here))["repo_folders"]
        if not folders or not (path := new_repo(words, here)) or "$" in path:
            continue
        allowed = [resolve(folder, here) for folder in folders]
        if not any(under(path, folder) for folder in allowed + temp_folders(here)):
            return [Decision("deny", f"agent-guard: new repos and worktrees go in {' or '.join(folders)}, or the temp folder. "
                                     f"{path} is outside them. Pick a path there.", fix=True)]
    return []
