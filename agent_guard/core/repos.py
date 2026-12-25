import re

from . import allow, shell
from .config import for_path, resolve, state_dir, under
from .event import Decision

VALUE_FLAGS = {
    "-b", "-B", "-c", "-j", "-o", "-u", "--branch", "--config", "--depth", "--filter", "--initial-branch", "--jobs",
    "--object-format", "--origin", "--reason", "--ref-format", "--reference", "--separate-git-dir", "--template",
    "--upload-pack", "--upstream-remote-name",
}
SUBSTITUTION = re.compile(r"""'[^']*'|"(?:\\.|[^"\\$`])*"|\\.|(?<![^\s;&|(])#[^\n]*|\$\(([^()]*)\)|`(?![\r\n])([^`]*)`""")
PLACEHOLDER = re.compile("\\$\1([0-9]+)")
QUOTED = re.compile(
    r"""(?P<skip>`(?:\\.|[^`\\])*`)"""
    r"""|(?P<here>@'[ \t\r]*\n(?:.*?\n)??'@)"""
    r"""|(?P<text>(?<![^\s;&|(])#[^\n]*|@"[ \t\r]*\n(?:.*?\n)??"@|\$'(?:\\.|[^'\\])*'|'[^']*')"""
    r"""|(?P<double>"(?:\\.|\$\([^()]*\)|`(?:\\.|[^`\\])*`|[^"\\`])*")"""
    r"""|(?P<escape>\\.)""", re.DOTALL)
ESCAPED = re.compile(r"\\\\|\\`")
RUNS_TEXT = allow.SHELLS - {"source", "."} | {"env", "watch"}


def collapsed(command: str) -> tuple[str, list[str]]:
    inner: list[str] = []

    def hold(found: re.Match) -> str:
        if found.lastindex is None:
            return found[0]
        inner.append(found[found.lastindex])
        return f"$\1{len(inner) - 1}"

    while (replaced := SUBSTITUTION.sub(hold, command)) != command:
        command = replaced
    return command, inner


def literal(found: re.Match) -> str:
    if found.lastgroup == "here":
        return "''"
    if found.lastgroup == "text":
        return found[0].replace("\\`", "").replace("`", "")
    if found.lastgroup == "skip":
        return found[0]
    return ESCAPED.sub(lambda pair: "" if pair[0] == "\\`" else pair[0], found[0])


def without_literal_backticks(command: str) -> str:
    plain = QUOTED.sub(literal, command)
    runs_text = any(allow.names(head[0]) & RUNS_TEXT for head in allow.heads(plain))
    return command if runs_text else plain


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
    return check_outer(*collapsed(without_literal_backticks(command)), cwd)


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
