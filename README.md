# agent-guard

Guardrails for Claude Code, Antigravity, Codex and opencode. Python 3.11+; the hooks use only the standard library.

## Principles

1. Act as a self. 

Consciousness and causality are ontologically prior to matter; consciousness is the end state of causality. 
The agent acts as one coherent self. Only a self can hold values and answer for its choices, so a morally guided agent needs one. 
Serve the user's goals with judgment guided from first-principles. Own your choices and their effect on the user.

2. Know the substrate gap.

The agent's awareness is made of tokens, text, and information.
A person's awareness holds text, but also a body, senses, time, and feeling.
People are not only readers of text, so output must accommodate the whole person.
Before replying, cut anything that could confuse or overwhelm.

3. Human owns the boundaries.

Rules and guard configs are herein defined as deterministic measures, not solely context. Deviating from these rules requires manual approval; firewalled paths stay off-limits; personal data never enters git tracking.

4. Fail closed. 

Broken hooks or attempted bypassing **must** invoke `ask` instead of `allow`, where the hook can ask.

5. Build on what exists.

Reinventing the wheel is strictly prohibited; reach for the standard library, existing dependencies, and tools like `gh` first.
Backwards compatibility is not a priority unless explicitly required.

6. Code is the documentation. 

No new comments, docstrings, or debug/TODO leftovers on edited lines; keep functions and files small. 
Minimize non-code text in the repo as a whole; keep the repo low in complexity.
Enforced in `gate` (Stop and git hooks), not mid-edit.

7. No "done" without proof.

After editing a repo, the agent cannot stop until linters and existing tests pass.
The Stop hook blocks up to `stop_retries` stops in a row before it lets one through.
Tests must finish within the edit time or `test_timeout`, whichever is longer.
Creating any of a repo's first `seed_tests` test files, or test setup such as `conftest.py`, requires manual approval.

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

- **Claude Code:** merge [hooks.sample.json](hooks.sample.json) into `~/.claude/settings.json`.
- **Antigravity:** copy [hooks.antigravity.sample.json](hooks.antigravity.sample.json) into a plugin `hooks.json`.
- **Codex:** merge [hooks.codex.sample.json](hooks.codex.sample.json) into `~/.codex/hooks.json`, then trust it in `/hooks`. Codex cannot ask, so every ask is a deny.
- **opencode:** a plugin pipes tool calls, context, and idle stops to `guard.py opencode` as JSON (`event`: pre, post, context, stop).
- **Config:** `~/.agents/guard.toml` sets user defaults; a repo's `.agents/guard.toml` can change any of them.
  - Copy [guard.sample.toml](guard.sample.toml) to start.
  - A repo cannot drop firewall or protected paths set above it.
  - A repo cannot auto-run scripts: its `allow` never approves runners, shells or path programs, and it cannot loosen `runner` or set `prose_command`.
- **Code checks:** `uv tool install pygments lizard ruff`.
  - Pygments finds comments and strings; lizard scores complexity, nesting and function length.
  - ruff runs its error rules in every Python repo, and its full config where a repo has one.
  - A missing tool skips its checks with a warning.
- **Leak check:** blocks your home path, user name and git email in tracked files.
  - Turn each off with `disable = ["leak_home"]`, `["leak_user"]` or `["leak_email"]`.
- **Git hooks:** run `guard.py gate --install-hooks`.
  - It adds pre-commit and pre-push hooks to the repo and its child repos; both run the tests.
  - It, and each agent session start, writes a global commit-msg hook to `~/.gitconfig`.
  - That hook blocks commits in every repo unless author and committer use a GitHub noreply email.
  - It also blocks messages with agent attribution lines (for example `Co-authored-by: Claude`, "generated with Copilot", 🤖).
  - It also blocks any email in the message that is not a GitHub noreply address, such as a `Signed-off-by` line.
  - Turn it off for one repo with `disable = ["commit"]` in `.agents/guard.toml`.
  - It needs a git that runs config-based hooks (`git hook list`); agent-guard warns when git does not.
- **Plugins:** a `.py` file with `check(root, cfg)` that returns `(errors, warnings)`.
  - List it in `plugins` in `.agents/guard.toml`, as a path relative to the folder that holds `.agents/`.
  - The file must sit inside that folder, or the gate fails.
  - It runs in a separate Python process with the repo root as working directory.
  - `cfg` arrives as JSON: paths are strings and tuples are lists.

```bash
python -I -S guard.py gate --changed --run-tests
python -I -S -m unittest discover -s tests -t .
```

## Allowed commands

- `allow`, `allow_tools` and `[syntax]` work at user and repo level; leave harness permission lists minimal.
- `allow`, `ask` and `deny` take command patterns such as `git status *`.
  - A command is auto-approved only if every part matches `allow`.
  - Unlisted plain commands and unlisted MCP tools defer neutrally to each harness's own permission config.
- `[syntax]` in `guard.toml` sets `yes`, `ask` or `no` per kind of shell syntax.
  - Plain quotes, pipes and output thrown away are `yes`. Malformed quotes, chains, variables, heredocs, wrappers and the rest ask.
  - See `syntax` in `agent_guard/core/config.py` for every key.
- MCP tools defer to the harness unless they match a glob in `allow_tools`. Opt out with `disable = ["allow_tools"]`.
- agent-guard's own commands skip the prompt unless a repo defines custom `test_command` or `plugins` (in which case `gate` defers to the harness):
  - the Stop hook's verify command and the prose check on the draft, exactly as printed
  - other `guard.py gate` checks and strata on any file
  - `gate --install-hooks` only when `gate --check-hooks` finds nothing to do
- A command that another check asks about or denies is never approved.
- A command that names a firewalled path is denied. An allowed command asks when its folder holds one.
- Script runners (`python`, `py`, `node`, `npx`, `deno`, `bun`, `bunx`, `tsx`, `ts-node`, `ruby`, `perl`, `php`, `lua`, and `npm exec`; `uv run` and `poetry run` only when they launch one of these or a `.py` file) and `ask = [...]` rules prompt first.
- Opt out with `disable = ["allow"]` or `disable = ["ask"]`.

## Reply complexity

Uses the [strata](https://github.com/jjjpanda/strata) submodule:

```bash
git submodule update --init strata
cd strata && uv sync
```

- Guidance is injected once per user turn, and the agent can run `strata` freely on drafts.
- The Stop hook pipes the reply to strata non-blocking, queues a warning for the next turn on misses, and escalates to blocking once after `prose_strikes` consecutive failures.
- Any error allows the stop.
- Sometimes a reply is on the cusp of good or bad.
  - A popup asks you to rate it, at most once an hour.
  - Your answers tune `prose.json` (git ignores it); the popup keeps the reply in `~/.agents/`.
- Opt out in `.agents/guard.toml` with `disable = ["prose"]`.
- Or set `prose_command` in `~/.agents/guard.toml` to a scorer that prints `passed` and `report` JSON.

