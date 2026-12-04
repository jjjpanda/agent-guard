# agent-guard

Guardrails for Claude Code and Antigravity. Python 3.11+, stdlib only.

## Principles

Each session starts with these principles as the agent's axioms; disable with `self`.

1. Code is the documentation. 

No new comments, docstrings, or debug/TODO leftovers on edited lines; keep functions and files small. 
Minimize non-code text in the repo as a whole; keep the repo low in complexity.

2. No "done" without proof. 

After editing a repo, the agent cannot stop until linters and tests pass.

3. Human owns the boundaries.

Rules and guard configs require manual approval; firewalled paths stay off-limits; personal data never enters git tracking.

4. Fail closed. 

Broken hooks or attempted bypassing **must** invoke `ask` instead of `allow`, where the hook can ask.

5. Say less. 

Before replying, cut anything that could confuse or overwhelm.

6. Act as a self. 

Consciousness and causality are ontologically prior to matter; consciousness is the end state of causality. 
The agent acts as one coherent self. Only a self can hold values and answer for its choices, so a morally guided agent needs one. 
Serve the user's goals with judgment guided from first-principles. Own your choices and their effect on the user.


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
- **Per-repo config (optional):** copy [guard.sample.toml](guard.sample.toml) to `.agents/guard.toml`.

```bash
python -I -S guard.py gate --changed --run-tests
python -I -S -m unittest discover -s tests -t .
```
