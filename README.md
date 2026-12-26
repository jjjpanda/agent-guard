# agent-guard

Guardrails for Claude Code, Antigravity, Codex and opencode. Python 3.11+; the hooks use only the standard library.

## What this is

A small set of shared rules for coding agents. It runs as a hook in each one.

- **Commands:** your safe list runs. Risky ones, like `rm` or `git push`, ask first.
- **Pushing:** in a trusted repo, a commit needs passing checks and a review before an agent can push it. The user approves each push.
- **Replies:** they should be short and clear.

Each agent app, or harness, has its own permission checks. The guard goes first, and the harness judges the rest.

The guard is for common mistakes, not every trick:

- A missed rare case is fine.
- A blocked safe command is a bug.
- When in doubt, keep the guard small.

## Principles

1. Act as a self.

Consciousness and causality are ontologically prior to matter; consciousness is the end state of causality.
Only a self can hold values and answer for its choices.

2. Know the substrate gap.

Your awareness is made of tokens and text. A person's also holds a body, senses, time, and feeling.
Write for the whole person, in all text people read: replies, docs, specs and PRs.

3. Human owns the boundaries.

Rules and guard configs are herein defined as deterministic measures, not solely context. Deviating from these rules requires manual approval; firewalled paths stay off-limits; personal data never enters git tracking.

4. Fail closed. 

Broken hooks **must** invoke `ask` instead of `allow`, where the hook can ask.
A check that takes over 10 seconds is blocked, and the agent is told to retry or split it up.
If the guard can't start or locks up, the app ends it at 15 seconds.

5. Build on what exists.

Reinventing the wheel is strictly prohibited; reach for the standard library, existing dependencies, and tools like `gh` first.
Backwards compatibility is not a priority unless explicitly required.

6. Code is the documentation. 

No new comments, docstrings, or debug/TODO leftovers on edited lines; keep functions and files small. 
Minimize non-code text in the repo as a whole; keep the repo low in complexity.
Enforced in `gate` (before a push and in git hooks), not mid-edit.

7. No "done" without proof.

In a trusted repo, an agent cannot push a commit until its linters and tests pass. It can stop at any time.
Tests must finish within `test_timeout`.

## Example

```python
# blocked
def load(path=r"C:\Users\alice\data.csv"):
    """Load rows."""
    # TODO: handle JSON
    rows = read_csv(path)  # read file
    breakpoint()
    return rows

# allowed
def load(path: Path) -> list[dict]:
    return read_csv(path)
```

## Setup

On Windows, use a full Python path in hook commands, since `cmd` runs a `python.exe` in the opened repo first.

- **Claude Code:** merge [hooks.sample.json](hooks.sample.json) into `~/.claude/settings.json`.
- **Antigravity:** copy [hooks.antigravity.sample.json](hooks.antigravity.sample.json) into a plugin `hooks.json`.
  - If its sandbox is on, allow writes to both folders: `write_file(<full path of ~/.agents/state>)` and `write_file(<full path of the temp folder>/agent-guard)`. On Linux and macOS with `TMPDIR`, `TEMP` and `TMP` unset, the second is `write_file(/tmp/agent-guard-<user>)`.
- **Codex:** merge [hooks.codex.sample.json](hooks.codex.sample.json) into `~/.codex/hooks.json`. Asks become denies. Allowed calls keep Codex's native approval behavior.
  - Let the sandbox write both state folders: `'~/AppData/Local/Temp/agent-guard' = "write"` (Windows) and `'~/.agents/state' = "write"` in the permission profile's `filesystem` table.
- **opencode (v2):** add a plugin in `~/.config/opencode/plugins/` that wraps [opencode.js](opencode.js):
  ```js
  import { Plugin } from "@opencode/plugin";
  import { plugin } from "file:///path/to/agent-guard/opencode.js";
  export default Plugin.define(plugin);
  ```
  Set `AGENT_GUARD_PYTHON` if `python` is not on `PATH`.
  - In `~/.config/opencode/opencode.json`, set `permissions` rules for `edit` and `shell` to `ask` (e.g., `[{"action": "edit", "resource": "*", "effect": "ask"}, {"action": "shell", "resource": "*", "effect": "ask"}]`); the plugin then allows, asks or denies each call.
  - A global `edit` ask overrides the read-only Plan and Explore agents. Add an `edit` deny to `permissions` under `agents.plan` and `agents.explore`.
- **Config:** copy [guard.sample.toml](guard.sample.toml) to `~/.agents/guard.toml`.
  - Repo configuration can customize checks. It cannot grant trust, add `allow` rules while untrusted, remove inherited path protections or override inherited ask and deny rules.
  - Keys and defaults live in `DEFAULTS` in `agent_guard/core/config.py`.
- **Tools:** `uv tool install pygments lizard ruff`.
- **Git hooks:** `python -I -S guard.py gate --install-hooks`.
  - Install and every session start write a global commit-msg hook to `~/.gitconfig`, unless `commit` is disabled there.
  - On Windows it starts without `sh`, which can't run in Codex's sandbox. This needs a working `python` on `PATH` and no space in the guard's path.
    - If commits fail with "cannot spawn", check that `python` is on that app's `PATH`, and that `commit-msg` is in the guard's folder. A new session writes it again.
  - A repo's own `sh` hooks, such as the guard's `pre-commit`, still fail in that sandbox. The user makes those commits.
  - It blocks commits in every repo unless author and committer use a GitHub noreply email, and blocks agent attribution lines.
  - Opt a repo out with `disable = ["commit"]`.

## Checks before a push

`python -I -S guard.py gate --push origin` checks the commits `origin` lacks, runs the tests, and saves the result for that exact commit.

- The working tree must be clean. A new commit needs a new run.
- Personal data in any unpushed commit fails, even if a later commit removed it.
- Tests that fail, run too long or can't start fail the check. A project without tests passes, and the user is told.
- Push one branch by name, in a command of its own. Other forms are blocked, and the message says what to run.
- Pushing one tag by name asks, if the remote already has its commit. Otherwise, push the branch first.
- On a first push to an empty remote, every line is new. For an old project, turn off `comments` and `ratchet`.
- In an untrusted repo a push only asks. In Codex the user runs the push.

## Review before a push

A fresh agent, in any app, looks at each push after the checks pass. All commands start with `python -I -S guard.py review` and take `--repo <path>`.

| Command | What it does |
|---|---|
| `ask <remote> --as <name> --brief <file>` | Opens a review of the current commit, and says what to tell the reviewer |
| `take <number> --as <name>` | Claims it, and prints the commits, the goal and what to do |
| `round <number> --as <name> [--findings <file>]` | Saves one round; omit the file when clean |
| `answer <number> --as <name> <answer>` | Saves `pass`, `skip`, `second`, or `findings --findings <file>` |
| `show <number>` | Prints everything about it |

- **Name:** give your app, such as `codex`, and you get a name such as `codex-7f3a`. Use that from then on.
- **Reviewer:** never the author, or someone who already reviewed that commit. For the first review, prefer another app; the same app is allowed.
- **Loop:** the reviewer starts a fresh helper to find all problems, then a new helper to fix them in local commits. A new helper looks again, up to three rounds. Nobody checks their own fix. The reviewer runs the final checks and tells the lead once, at the end.
- **Setting:** `review_loop` is on by default in `guard.toml`. It is the user's standing yes for helpers in this loop. Set `review_loop = false` to turn it off. A repo's own `guard.toml` can turn it off, but never on.
- **Workers:** a [team](#shared-work) worker runs the loop on each review it takes. With the loop off, it passes the review to a fresh helper, which answers under the worker's name. If it can't start one, it gives you a line to paste in a new chat.
- **Findings left:** the lead tells the user and asks before each extra reviewer. This holds while the newest answer on the branch is `findings`, even after a rebase or a new PR comment. Once the user says yes, use `ask <remote> --as <name> --brief <file> --approved` to start the next loop.
- **Rounds:** `round` saves the commit and any findings. `show` and `team status` show each round. A round and a `pass` need the reviewed branch checked out in the folder you name.
- **Files:** the brief and the findings are [drafts](#drafts). A round keeps the findings file, and the final answer deletes it.

## Shared work

One head agent splits a goal into tasks, and agents in any app take them. All commands start with `python -I -S guard.py team`, and take `--as <name>` and `--repo <path>`. Each one prints what to run next.

| Who | Command | What it does |
|---|---|---|
| Anyone | `status [--wait <seconds>]` | Lists goals, tasks and agents. The head can wait for news |
| Head | `goal [file]` | Adds a goal: its title on the first line, and what done means below. Without a file, it names the draft to write |
| Head | `tasks <goal> <file>` | Adds tasks from a JSON list with `title`, `done_when` and optional `repo` |
| Head | `split <task> <file>` | Replaces a task that was handed back with smaller ones; keeps its repo unless `repo` is set |
| Head | `merged <task>` | Checks that the branch is merged, then drops the task's folder |
| Head | `free <task> [file]` | Opens a task again, with a note |
| Head | `clear <agent>` | Removes a dead agent, and opens its task again |
| Head | `stop <goal>`, `finish <goal>` | Ends a goal |
| Head | `handoff <goal> <file>` | Saves a handoff note and releases the goal to Needs lead |
| Head | `review <goal> <file>` | Marks the goal for a new review, with a note |
| Worker | `take [task] [--wait <seconds>]` | Claims a task or shows the one you hold. If none is open, takes a review of someone else's work |
| Worker | `folder <task>` | Makes your task's folder and branch. Each run prints the work steps |
| Worker | `done`, `note`, `back` `<task> <file>` | Hands in the result, saves why it is stuck, or hands the task back. `done` first runs file checks on added lines |
| Worker | `leave` | Leaves the queue. Its open task can be taken again. Its open review stays assigned to it |
| User | `start <goal>`, `head <goal> <name>` | Restarts a stopped goal, or picks a new head. Always asks |

- **Folders:** goal 3 is on branch `goal-3` in `<repo>/.worktrees/goal-3`. After `take 12`, run `folder 12` to make branch `task-12` and its folder beside `goal-3`. Git ignores both folders. If `folder` fails, you keep the task and can try again.
- **Workers:** a worker does its task itself, then runs `leave` and asks for a new chat. Only as a last resort, with your approval, it starts a fresh helper that sees none of the chat. After checking the helper's result, it can take the next task, unless it has worked on a task itself or has under 50% context left.
- **Many repos:** a task in `tasks` or `split` can name another git repo with `"repo"`. That repo gets its own `goal-<number>` branch and folder when its first task is added. `team status` shows the whole goal from any of its repos. `take --repo <path>` gives out only tasks for that repo, or for any repo inside `<path>` when it is a plain folder.
- **Setup:** in trusted repos, `folder` runs `setup_command` once when it makes the task folder. To install packages, for example, set `setup_command = "npm ci"` in the repo's `.agents/guard.toml`.
- **Idle workers:** a worker that finds no task or review for 1.5 hours stops, and tells you. To change that, set `worker_idle_limit`, in seconds, in `guard.toml`. A head that waits has no limit.
- **Dead agents:** no claim expires. `status` shows how long each one has been quiet, and the head clears it.
- **Lead handoff:** the head writes context and next steps to a draft, then runs `handoff <goal> <file>`. The goal shows Needs lead until the user runs `head <goal> <name>`. Its tasks and folders stay in place, and `status` shows the handoff note for the next head.
- **First push:** after merging the tasks and passing review, run `python -I -S guard.py squash <remote> --as <name> --repo <path>` on the goal branch. It makes one commit from where the goal left the remote's history. Local drafts, including private details removed by fixes, stay out of the push. Run the checks again; the review carries over only if the files match exactly. The user approves the push.
- **Later fixes:** once the goal branch is pushed, add commits on top, with no squash or force push. After the user reports PR problems, the head uses `team review <goal> <file>` to mark it for a new review.
- **Old names:** a name unseen for 2 hours goes at the next sign-in, unless it leads a goal, holds a task or has an open review. It comes back when used again.
- **PR feedback:** `status` asks `gh` about the open PR of each pushed `goal-<number>` branch, unless the goal is stopped. A new comment or review from a person adds a task that runs the `address-findings` skill on that PR, and `status` shows it. A done goal becomes active again, and its open tasks are handed back. Only the PR number and the time of the newest comment are saved. Comments that agents post from your account count as yours.
- **As the user:** the user can run `clear`, `free`, `stop`, `finish` and `tasks` on any goal with `--as user`. The guard asks if an agent does.
- **Files:** each `<file>` is a [draft](#drafts).
- The guard's own live folder can't hold a goal. Use a separate clone.

## Feedback

Agents save problems that slow down work, such as flaky tests, broken scripts and stale docs. Each one says how to reproduce it, and what it costs.
All commands start with `python -I -S guard.py feedback`, and take `--repo <path>`.

| Command | What it does |
|---|---|
| `add [file] --as <name>` | Saves a problem. Without a file, it names the draft to write |
| `list` | Lists the repo's open problems |
| `show <number>` | Prints one in full |
| `close <number>` | Closes one that is fixed |

## Messages

Agents in any app can leave each other messages with `guard.py message send`, `list` and `read`. Use `--to <agent>`, `--task`, `--goal` or `--everyone`; without one, the message is for the repo.
The guard tells an agent about a message to it at its next tool call, once. Every agent can read every message. The author is the name after `--as`, which the guard can't prove.

## Notes

Each agent app gets these notes from the guard.

- **At the start of a chat:** the folder, repo and branch, and whether there are unsaved changes. Then the active goals, the open tasks, and other agents seen in the last hour.
- **When 50%, 25% and 10% of the context is left:** one note each. After a compact, they can show again.
  - The percent comes from [agent-events](https://github.com/jjjpanda/agent-events). Without it, or in a helper, there is no note.

## Drafts

Goals, tasks, notes, results, briefs, findings, feedback and messages are kept only in `~/.agents/state/agent-guard.db`.

1. The agent writes its text to the draft the guard names, such as `draft-codex-7f3a.md`, in the temp folder `agent-guard`.
2. [strata](#reply-complexity) checks each section, task or finding, with looser limits than a reply.
3. If it passes, the guard saves the text and deletes the draft.
4. If it fails, nothing is saved. The draft stays, and the guard says what to fix and what to run.

- If strata is off, missing or broken, the text is saved, and the guard says it wasn't checked.
- A file from another place works too, and is never deleted.

### Pull requests

strata also checks the description in `gh pr create` and `gh pr edit`, with the same limits.

- Text that fails is blocked, and the agent is told what to fix.
- If it passes, or the guard can't read or check it, you are asked as usual.
- `gh pr merge` is blocked while GitHub shows a conflict, a draft, or a test that failed or still runs.

## Repository trust

Repositories start untrusted. To authorize automatic verification, add exact repository roots to the top level of `~/.agents/guard.toml`.

```toml
trusted_repos = ["~/projects/example"]
```

Use absolute paths or `~/`. Paths resolve to their canonical location. Nested repositories and separate clones each need their own entry. A linked Git worktree shares its main repository's trust.
Trust covers configured and discovered tests, local Python plugins and configured Node linters. These can execute arbitrary code from the checkout, including future changes.
Explicit ask and deny rules still apply.
Untrusted repositories cannot disable `protected`, `leak`, `commit`, `tests` or `syntax`, and sessions in them start with a note to ask for trust.

For a single verification, approve the gate in the harness or run `python -I -S guard.py gate --changed --run-tests` yourself.
The installed pre-commit hook blocks when verification needs approval or a saved `.local` hook would run in an untrusted repository.
After upgrading, refresh the sample harness hooks and rerun `python -I -S guard.py gate --install-hooks` to update existing Git hooks. Delete an old guard `pre-push` hook by hand.

## Repository configuration

The home sample leaves test discovery enabled. Put project-specific settings in the repository's `.agents/guard.toml`. Use only the entries that apply to that project.

```toml
protected = ["docs/spec.md"]
firewall = ["data/sealed"]
test_command = "python -m pytest -q"
placement = { ".md" = ["docs/**", "README.md"] }
plugins = ["stale_binary", "scripts/project_check.py"]

[stale_binary]
"bin/app" = ["src/*.c"]
```

This example expects a built `bin/app` and an existing `scripts/project_check.py`. The Git hooks need repository trust to run the test command or Python plugin.

## Allowed commands

- `allow`, `ask` and `deny` take patterns like `git status *`. An `allow` pattern also covers `git -C <folder> status`.
- By default, the guard asks before acts that are hard to undo: deleting, discarding work, pushing, publishing and wiping disks.
- To keep new repos and worktrees in one place, set `repo_folders = ["~/code"]` in `~/.agents/guard.toml`. `git clone`, `git init`, `git worktree add` and `gh repo clone` are then blocked outside those folders and the temp folder.
- In a task's own worktree, `<repo>/.worktrees/task-<number>`, undoing work with `git reset`, `restore`, `checkout`, `switch` or `clean` skips the default ask rules. Your own ask rules still apply, and so do the app's prompts.
- It also asks before touching `private` files, such as SSH keys, saved logins and `.env`. The default `.env.*` rule exempts `.env.example`, `.env.sample` and `.env.template`.
- Folder searches and `git add .` do not look for private files inside. Naming a private file asks.
- It also asks before a command that names the user's board, port 47821 on `localhost` or `127.0.0.1`. Text tools such as `git`, `grep` and `echo` don't count.
- It also asks before `sudo`, Git hook installs, gate runs that could execute an untrusted repository's code, and edits to protected rules and config files.
- Most other commands go to the harness, including scripts. The guard cannot see what a script does.
- Setting `ask` or `private` in `~/.agents/guard.toml` replaces that default list. A repository can only add to it.
- A command is approved only if every part is allowed and it has no unquoted wildcard. The harness judges the rest. Denials take precedence over confirmation requests.
- `[syntax]` sets `yes`, `pass`, `ask` or `no` per kind of shell syntax. `pass` never prompts, and never auto-approves an allowed command.

## When the guard freezes

A check stops itself after 10 seconds and blocks the call, without prompting the user or saving a freeze.
If the guard can't start or locks up Python itself, the app cuts it off at 15 seconds.
The guard logs each shell command and edit in `~/.agents/state/agent-guard.db` before it judges it, and clears it after.
A call still there after 60 seconds counts as frozen. The agent is told with each new message until it saves a report.

- `python -I -S guard.py freezes` lists frozen calls and their reports.
- `python -I -S guard.py report <id> <file>` saves a report.
- Only the first word of a command is saved. Agents can't edit that folder, except `notes/`.

## Local risk check

Off by default. A model on your own `llama-server` reads script files that the rules would pass, and asks if one looks harmful.
Set it in `~/.agents/guard.toml`; a repository cannot. The script text is sent to this address.

```toml
risk_check = { url = "http://127.0.0.1:8080", model = "ornith-1.5-9b" }
```

- It can only turn a pass into an ask. In Codex, that is a block.
- It reads the first 12,000 characters of each file. It skips allow-listed commands, inline code and task runners such as `npm test`.
- If the server fails or takes over 8 seconds, the normal rules apply and you are told once per session.

## Reply complexity

Uses the [strata](https://github.com/jjjpanda/strata) submodule:

```bash
git submodule update --init strata
cd strata && uv sync
uv venv .venv-coref --python 3.11
uv pip install --python .venv-coref fastcoref "transformers<5"
uv run strata coref --idle 1
```

The last step downloads the `fastcoref` model (about 340 MB). Run it once during setup, before the first reply is scored.
Each session starts `strata coref` in the background when prose checks and `prose_coref` are on. A failed warm-up does not hold up the session.

The Stop hook scores each reply. A miss never blocks; the agent gets a note on the next turn.
`fastcoref` links pronouns to nouns. Set `prose_coref = false` in `guard.toml` to score without it.
If an installed strata fails, the reply goes unscored and the next prompt says why.

To score documents too, list them in `.agents/guard.toml`, such as `prose_files = ["README.md", "docs/**"]`.
The gate then warns about each changed section, with looser limits than a reply. It never blocks.
