# agent-guard

A small guard for your coding agents:

- Claude Code
- Codex
- opencode
- Antigravity

Each one gets the same rules.
The guard sits in the path of each tool call.
It lets safe work pass, and stops to ask you when a step could do harm.
You set the rules once, and they hold in every chat.

## What this is

It runs as a hook in each app, to check what the agent does.

- **Commands:** safe ones run. Risky ones, like `rm` or `git push`, ask first.
- **Pushing:** in a trusted repo, a push needs tests and a review. You approve it.
- **Replies:** it asks the agent to keep them short and clear.

The guard goes first. Then the app's own checks judge the rest.

It is for common mistakes, not every trick:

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
Old behavior need not be kept unless asked.

6. Code is the documentation.

No new comments, docstrings or debug leftovers on edited lines.
Keep functions and files small, and other text rare.
`gate` checks this before a push and in Git hooks, not mid-edit.

7. No "done" without proof.

In a trusted repo, an agent pushes only after linters and tests pass.
It can stop at any time.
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

You need Python 3.11+. On Windows, put the full Python path in hook commands.
Otherwise, `cmd` may run a `python.exe` found in the opened repo.

1. Clone this repo.
2. Add the hooks to your app, as below.
3. Copy [guard.sample.toml](guard.sample.toml) to `~/.agents/guard.toml`.
4. Install the check tools: `uv tool install pygments lizard ruff`.
5. Add the Git hooks: `python -I -S guard.py gate --install-hooks`.

The Git hooks are global. They require a GitHub noreply email and block agent credit lines.
To opt a repo out, set `disable = ["commit"]`. After an upgrade, repeat steps 2 and 5.

### Claude Code

Merge [hooks.sample.json](hooks.sample.json) into `~/.claude/settings.json`.

### Antigravity

Copy [hooks.antigravity.sample.json](hooks.antigravity.sample.json) into a plugin `hooks.json`.

With its sandbox on, allow `write_file` on two folders:

- `~/.agents/state`
- `agent-guard` in your temp folder

Use full paths. On Linux and macOS with no temp variable set, use `/tmp/agent-guard-<user>`.

### Codex

Merge [hooks.codex.sample.json](hooks.codex.sample.json) into `~/.codex/hooks.json`.
In Codex, an ask becomes a block.

Its sandbox must write both folders. Add them to the `filesystem` table of your permission profile:

- `'~/.agents/state' = "write"`
- `'~/AppData/Local/Temp/agent-guard' = "write"` (Windows)

### opencode (v2)

Add a plugin in `~/.config/opencode/plugins/`:

```js
import { Plugin } from "@opencode/plugin";
import { plugin } from "file:///path/to/agent-guard/opencode.js";
export default Plugin.define(plugin);
```

In `opencode.json`, set `edit` and `shell` permissions to `ask`, so the plugin can judge each call.
Then deny `edit` for the Plan and Explore agents, to keep them read-only.
Set `AGENT_GUARD_PYTHON` if `python` is not on `PATH`.

### Reply checks

This step is optional. Replies are scored by [strata](https://github.com/jjjpanda/strata):

```bash
git submodule update --init strata
cd strata && uv sync
```

For pronoun linking, also install `fastcoref` (about 340 MB):

```bash
uv venv .venv-coref --python 3.11
uv pip install --python .venv-coref fastcoref "transformers<5"
uv run strata coref --idle 1
```

Or set `prose_coref = false` to score without it.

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

## More

Agents can also share goals, leave messages and report broken tools.
The guard tells each agent what to run next. To see all commands:

```bash
python -I -S guard.py --help
```
