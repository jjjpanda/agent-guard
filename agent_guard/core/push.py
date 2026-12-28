import json
import re
import secrets
import sqlite3
from pathlib import Path

from ..gate.files import EMPTY, git
from . import allow, db, shell
from .config import draft, for_path, recall, repo_key, trusted_repo
from .event import Decision, Event

QUIET = {"--quiet", "--verbose", "--no-verify", "--verify", "--set-upstream", "--progress", "--no-progress",
         "--porcelain", "--atomic", "--force-if-includes", "--no-tags"}
SHORT_FLAGS = re.compile(r"-[qvuf]+")
FORCE = re.compile(r"--force|--force-with-lease(=.*)?")
NAME = re.compile(r"[^-+:*?\s][^:*?\s]*")
NOT_COMMANDS = re.compile(r"push|\d+(\.\d+)?[smhd]?")
COMMENT = re.compile(r"""\\.|"(?:\\.|[^"\\])*"|'[^']*'|(?<![^\s;&|(])#[^\n]*""")
ROUNDS = 3
ONE = "Push one branch or tag by name, such as `git push {remote} {branch}`."


def fix(reason: str) -> Decision:
    return Decision("deny", f"agent-guard: {reason}", fix=True)


def ask(reason: str) -> Decision:
    return Decision("ask", f"agent-guard: {reason}")


def pushes(command: str, cwd: str) -> tuple[list[tuple[list[str], str]], bool]:
    found, before = [], False
    for words, here in allow.placed(command, cwd):
        names = allow.names(words[0])
        if "git" in names and shell.git_invocation(words[1:], here)[0] == "push":
            found += [(words, here)] if (words, here) not in found else []
        elif not found and not (names & (shell.CHDIR | allow.WRAPPERS | allow.SHELLS) or NOT_COMMANDS.fullmatch(words[0])):
            before = True
    return found, before


def cached_git(root: Path, *args: str) -> str | None:
    return recall("git", (str(root), args), lambda key: git(root, *key[1]))


def config_key(key: str) -> str:
    parts = key.split(".")
    if len(parts) < 2:
        return key.lower()
    return ".".join([parts[0].lower(), *parts[1:-1], parts[-1].lower()])


def settings(root: Path) -> dict[str, str]:
    def load(_key):
        found = {}
        for entry in (git(root, "config", "--list", "-z") or "").split("\0"):
            if entry:
                name, sep, value = entry.partition("\n")
                found[config_key(name)] = value if sep else "true"
        return found

    return recall("git", (str(root), ("__config__",)), load)


def setting(root: Path, key: str) -> str:
    return settings(root).get(config_key(key), "").strip()


def default_remote(root: Path, branch: str) -> str:
    keys = (f"branch.{branch}.pushRemote", "remote.pushDefault", f"branch.{branch}.remote")
    return next((value for key in keys if (value := setting(root, key))), "origin")


def sends_more(root: Path, remote: str, named: bool) -> bool:
    if setting(root, f"remote.{remote}.mirror") == "true":
        return True
    return not named and bool(setting(root, "push.default") == "matching" or setting(root, f"remote.{remote}.push"))


def check(event: Event) -> Decision:
    if "push" not in event.command:
        return Decision()
    command = COMMENT.sub(lambda m: "" if m[0][0] == "#" else m[0], shell.without_heredocs(event.command))
    found, before = pushes(command, event.cwd)
    places = [shell.git_invocation(words[1:], here) for words, here in found]
    configs = [for_path(folder) for _, _, folder in places]
    has_dir_flag = any(word.startswith(("--git-dir", "--work-tree")) for words, _ in found for word in words)
    if not any(trusted_repo(cfg) for cfg in configs) and not (has_dir_flag and any(trusted_repo(for_path(here)) for _, here in found)):
        return Decision()
    if before:
        return fix("run the push by itself, after the other commands. The guard checks the commit that exists before the command runs.")
    if len(found) > 1:
        return fix("push one branch per command.")
    if any(word.startswith(("--git-dir", "--work-tree")) for word in found[0][0]):
        return fix("name the repo with `git -C <folder> push`, not --git-dir or --work-tree.")
    return one_push(configs[0]["root"], places[0][1], event.app)


def deletes(names: list[str]) -> bool:
    return bool({"-d", "--delete"} & set(names)) or (len(names) > 1 and all(name.startswith(":") for name in names[1:]))


def known(root: Path, remote: str) -> bool:
    return remote in (cached_git(root, "remote") or "").split()


def unclear(root: Path, names: list[str], remote: str, branch: str, current: str) -> str:
    if not known(root, remote) and (NAME.fullmatch(remote) or "://" in remote or "@" in remote):
        return f"{remote} is not a named remote here. Add it with `git remote add <name> <address>`, then push to that name."
    example = ONE.format(remote=remote if known(root, remote) else "origin", branch=current or "<branch>")
    if len(names) > 2 or not all(map(NAME.fullmatch, names)):
        return f"this push doesn't send one clear branch. {example}"
    if not branch:
        return "no branch is checked out here. Check out the branch you want to push first."
    if sends_more(root, remote, len(names) == 2):
        return f"Git's settings don't make clear which branch this sends. {example}"
    return "" if commit_of(root, branch) else f"{branch} is not a branch or tag here. {example}"


def commit_of(root: Path, name: str, kind: str = "heads") -> str:
    return (cached_git(root, "rev-parse", "--verify", "-q", f"refs/{kind}/{name}^{{commit}}") or "").strip()


def tag_push(root: Path, remote: str, tag: str, commit: str, force: bool) -> Decision:
    if not on_remote(root, commit, remote):
        return fix(f"tag {tag} is on commit {commit[:7]}, which {remote} doesn't have. Push the branch that holds it first, then the tag.")
    return ask(f"push of tag {tag} to {remote}. Its commit {commit[:7]} is already there. Force: {'yes' if force else 'no'}.")


def split_args(args: list[str]) -> tuple[bool, list[str]]:
    force, names, i = False, [], 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            names.extend(args[i + 1:])
            break
        if arg in ("-o", "--push-option") and i + 1 < len(args):
            i += 2
            continue
        if arg.startswith("--push-option="):
            i += 1
            continue
        if SHORT_FLAGS.fullmatch(arg):
            force = force or "f" in arg
        elif FORCE.fullmatch(arg):
            force = True
        elif arg not in QUIET:
            names.append(arg)
        i += 1
    return force, names


def one_push(root: Path, args: list[str], app: str) -> Decision:
    if {"-n", "--dry-run"} & set(args):
        return Decision()
    force, names = split_args(args)
    if deletes(names):
        return ask("this push only deletes on the remote.")
    current = (cached_git(root, "branch", "--show-current") or "").strip()
    remote = names[0] if names else default_remote(root, current)
    branch = names[1] if len(names) == 2 and names[1] != "HEAD" else current
    tag = branch.removeprefix("refs/tags/")
    if len(names) == 2 and not commit_of(root, branch) and (tagged := commit_of(root, tag, "tags")) and known(root, remote):
        return tag_push(root, remote, tag, tagged, force)
    if reason := unclear(root, names, remote, branch, current):
        return fix(reason)
    return verdict(root, remote, branch, commit_of(root, branch), force, app)


def on_remote(root: Path, commit: str, remote: str) -> bool:
    return commit == EMPTY or cached_git(root, "rev-list", "-1", commit, "--not", f"--remotes={remote}") == ""


def counted(root: Path, commit: str, remote: str) -> str:
    count = (cached_git(root, "rev-list", "--count", commit, "--not", f"--remotes={remote}") or "?").strip()
    return f"{count} commit{'' if count == '1' else 's'}"


def unsquashed(root: Path, remote: str, branch: str, commit: str, app: str) -> str:
    try:
        if not db.goal_of(branch, repo_key(root)):
            return ""
    except (sqlite3.Error, OSError) as error:
        return f"could not read the goals ({error}). Try again."
    from ..squash import remote_branch

    try:
        published = remote_branch(root, remote, branch)
    except ValueError as error:
        return str(error)
    count = cached_git(root, "rev-list", "--count", commit, "--not", f"--remotes={remote}")
    if published or (count or "").strip() == "1":
        return ""
    command = allow.guard_command("squash", remote, "--as", app, "--repo", f'"{root.as_posix()}"')
    return f"the first push of {branch} needs exactly one new commit. {checkout(root, branch, commit)}Run `{command}`, then run the checks again."


def verdict(root: Path, remote: str, branch: str, commit: str, force: bool, app: str) -> Decision:
    if reason := unsquashed(root, remote, branch, commit, app):
        return fix(reason)
    tests, review = "already on the remote", ""
    if not on_remote(root, commit, remote):
        try:
            result, base = db.saved_check(repo_key(root), remote, commit)
            row = db.newest_review(repo_key(root), remote, commit)
        except (sqlite3.Error, OSError) as error:
            return fix(f"could not read the saved checks ({error}). Try again.")
        if result not in ("pass", "no_tests") or not on_remote(root, base, remote):
            return fix(unchecked(root, remote, branch, commit))
        if reason := unreviewed(root, remote, branch, commit, row, app):
            return fix(reason)
        tests = "pass" if result == "pass" else "none in this project"
        review = f" {reviewed(row)}"
    done = ((" Nothing new to check." if tests == "already on the remote" else " Checks passed.")
            + " Ask the user to run the push.") if app == "codex" else ""
    return ask(f"push of {counted(root, commit, remote)} to {remote}/{branch}. "
               f"Tests: {tests}.{review} Force: {'yes' if force else 'no'}.{done}")


def checkout(root: Path, branch: str, commit: str) -> str:
    return "" if (git(root, "rev-parse", "HEAD") or "").strip() == commit else f"Check out {branch} first. "


def unchecked(root: Path, remote: str, branch: str, commit: str) -> str:
    command = allow.guard_command("gate", "--push", remote, "--repo", f'"{root.as_posix()}"')
    return f"commit {commit[:7]} has no passing checks. {checkout(root, branch, commit)}Run `{command}`, then push again."


def unreviewed(root: Path, remote: str, branch: str, commit: str, row: dict | None, app: str) -> str:
    folder = f'"{root.as_posix()}"'
    file = f'"{draft(f"{app}-{secrets.token_hex(4)}").as_posix()}"'
    again = (f"{checkout(root, branch, commit)}Write the goal, and what done means, in short, plain lines, to {file}, "
             f"without your reasoning. Then run `{allow.guard_command('review', 'ask', remote, '--as', app, '--brief', file, '--repo', folder)}`.")
    if row is None or not on_remote(root, row["base_sha"], remote):
        return f"commit {commit[:7]} needs a review. {again}"
    if row["reviewer"] is None:
        take = allow.guard_command("review", "take", row["id"], "--as", app, "--repo", folder)
        return (f"review {row['id']} has no reviewer yet. Give the user this line to paste in a new chat, "
                f"with that app's name after --as: Run `{take}` and do what it says. "
                "Only as a last resort, with the user's approval, start a fresh helper with a shell and give it only that line.")
    if row["result"] is None:
        return f"{row['reviewer']} has not answered review {row['id']} yet. Wait for it. If it is gone, ask again. {again}"
    if row["result"] == "findings":
        if row["round"] >= ROUNDS:
            return ""
        if for_path(str(root)).get("review_loop", True):
            saved_rounds = db.rounds(row["id"], row["reviewer"])
            if len(saved_rounds) >= ROUNDS:
                return ""
            ask_approved = allow.guard_command("review", "ask", remote, "--as", app, "--brief", file, "--approved", "--repo", folder)
            return (f"{reviewed(row)} The loop stopped after {len(saved_rounds)} of {ROUNDS} rounds with findings open. "
                    f"Ask the user before starting another reviewer. "
                    f"If the user approves, {checkout(root, branch, commit)}write the brief to {file} and run `{ask_approved}`.")
        return (f"{reviewed(row)} Fix them in a new commit, then run the checks and ask for a review again. "
                f"If one is wrong, ask again for this commit. {again} In that file, do say why the finding is wrong.")
    return ""


def reviewed(row: dict) -> str:
    found = f"\n{listed(row['findings'])}\n" if row["findings"] else ""
    return f"Review {row['id']} by {row['reviewer']}: {row['result']}, round {row['round']}.{found}"


def listed(findings: str, evidence: bool = False) -> str:
    return "\n".join(f"- {f.get('path')}{':' + str(f['line']) if f.get('line') else ''} [{f.get('kind')}] {f['summary']}"
                     + (f"\n  {f['evidence']}" if evidence and f.get("evidence") else "")
                     + (f"\n  Rejected: {f['reason']}" if evidence and f.get("verdict") == "rejected" and f.get("reason") else "")
                     for f in json.loads(findings))
