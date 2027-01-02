# agent-guard

One guard for all your coding agents.
Safe steps run. Risky ones wait for you.

```mermaid
flowchart LR
    A[Agent takes a step] --> G{agent-guard}
    G -->|safe| R[Runs]
    G -->|risky| Y[Asks you]
    G -->|off-limits| B[Blocked]
```

It works in Claude Code, Codex, opencode and Antigravity.
You set the rules once, and they hold in every chat.

## What this is

It runs as a hook in each app, and checks a step before it happens.

| The agent wants to | What happens |
| --- | --- |
| Read a normal file | The guard steps aside |
| Delete files | It asks you |
| Open a path you sealed | It is blocked |
| Push from a trusted repo | It needs checks and a review, then your yes |

Codex hooks can't ask, so there an ask becomes a block.
The guard also asks agents to keep replies short and clear.

It goes first. Then the app's own checks judge the rest.

It is for common mistakes, not every trick:

- A missed rare case is fine.
- A blocked safe command is a bug.
- When in doubt, keep the guard small.

## Setup

You need Python 3.11+. On Windows, put the full Python path in hook commands.
Otherwise, `cmd` may run a `python.exe` found in the opened repo.

1. Clone this repo.
2. Add the hooks to [your app](SETUP.md).
3. Copy [guard.sample.toml](guard.sample.toml) to `~/.agents/guard.toml`.
4. Install the check tools: `uv tool install pygments lizard ruff`.
5. Add the Git hooks: `python -I -S guard.py gate --install-hooks`.

The Git hooks are global. They require a GitHub noreply email and block agent credit lines.
To opt a repo out, set `disable = ["commit"]`. After an upgrade, repeat steps 2 and 5.

To have replies scored too, add the [reply checks](SETUP.md#reply-checks).

## Trust a repo

Repos start untrusted. A trusted repo may run its own tests and plugins, which is code from that repo.
List exact paths in `~/.agents/guard.toml`:

```toml
trusted_repos = ["~/projects/example"]
```

A repo can tune its checks in `.agents/guard.toml`. It cannot grant itself trust.
All keys and defaults are in [config.py](agent_guard/core/config.py).

## Push

```bash
python -I -S guard.py gate --push origin
```

In a trusted repo, this checks new commits and runs the tests.
Then a fresh agent reviews the work. You approve each push.

## Work as a team

Agents in any app can share one goal:

1. The **lead** splits the goal into tasks.
2. A **worker** takes one task, and works in its own folder.
3. The lead merges the results.
4. A **reviewer**, who didn't write the code, checks it.
5. You approve the push, and merge the PR.

Start a lead with `/team-head` and a worker with `/team-worker`, from [skills](https://github.com/jjjpanda/skills).
Each command tells the agent what to run next.
To watch it all in a browser, use [agent-board](https://github.com/jjjpanda/agent-board).

Agents can also leave messages and report broken tools. To see all commands:

```bash
python -I -S guard.py --help
```

## Principles

1. Act as a self.

Consciousness and causality are ontologically prior to matter; consciousness is the end state of causality.
Only a self can hold values and answer for its choices.

2. Know the substrate gap.

Your awareness is made of tokens and text. A person's also holds a body, senses, time, and feeling.
Write for the whole person, in all text people read: replies, docs, specs and PRs.

3. Human owns the boundaries.

Rules and guard configs are deterministic measures, not just context.
To break one needs your approval.
Firewalled paths stay off-limits.
Personal data never enters Git.

4. Fail closed.

A broken hook **must** `ask`, not `allow`, where it can ask.
A check over 10 seconds is blocked, and the agent retries or splits it.
The app ends a stuck guard at 15 seconds.

5. Build on what exists.

Never reinvent the wheel.
Use the standard library, current dependencies and tools like `gh` first.

6. Code is the documentation. Version control is the history.

No new comments, docstrings or debug leftovers on edited lines.
Keep functions and files small, and other text rare.
`gate` checks this before a push and in Git hooks, not mid-edit.

Keep no backups or old behavior unless asked. Outside Git, ask first.

7. No "done" without proof.

In a trusted repo, an agent pushes only after linters and tests pass.
It can stop at any time.
Tests must finish within `test_timeout`.

### Example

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
