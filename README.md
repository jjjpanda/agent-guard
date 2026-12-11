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
- **Codex:** merge [hooks.codex.sample.json](hooks.codex.sample.json) into `~/.codex/hooks.json`. Codex cannot ask, so asks become denies.
- **opencode (v2):** copy [opencode.sample.js](opencode.sample.js) into `~/.config/opencode/plugins/` (uses `@opencode/plugin` / `Plugin.define`) and set its guard path.
  - In `~/.config/opencode/opencode.json`, set `permissions` rules for `edit` and `shell` to `ask` (e.g., `[{"action": "edit", "resource": "*", "effect": "ask"}, {"action": "shell", "resource": "*", "effect": "ask"}]`); the plugin then allows, asks or denies each call.
- **Config:** copy [guard.sample.toml](guard.sample.toml) to `~/.agents/guard.toml`.
  - A repo's `.agents/guard.toml` can override it, but cannot unseal paths or run scripts.
  - Keys and defaults live in `DEFAULTS` in `agent_guard/core/config.py`.
- **Tools:** `uv tool install pygments lizard ruff`.
- **Git hooks:** `python -I -S guard.py gate --install-hooks`.
  - Install and every session start write a global commit-msg hook to `~/.gitconfig`.
  - It blocks commits in every repo unless author and committer use a GitHub noreply email, and blocks agent attribution lines.
  - Opt a repo out with `disable = ["commit"]`.

## Allowed commands

- `allow`, `ask` and `deny` take patterns like `git status *`.
- A command skips the prompt only if every part is allowed.
- Scripts prompt; unlisted commands go to the harness.
- `[syntax]` sets `yes`, `ask` or `no` per kind of shell syntax.

## Reply complexity

Uses the [strata](https://github.com/jjjpanda/strata) submodule:

```bash
git submodule update --init strata
cd strata && uv sync
```

The Stop hook scores each reply and blocks after repeated misses.
