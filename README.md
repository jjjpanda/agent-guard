# agent-guard

Guardrails for Claude Code and Antigravity. Python 3.11+, stdlib only.

## Principles

- **Code is the documentation.** No new comments, docstrings, or debug/TODO leftovers on edited lines; keep touched functions and new files small.
- **No "done" without proof.** After editing a repo, the agent cannot stop until linters and tests pass.
- **Human owns the boundaries.** Rules and guard configs require manual approval; firewalled paths stay off-limits; personal data never enters the repo.
- **Fail closed.** Broken hooks or shell-write bypasses ask instead of allowing.
- **Say less.** Before replying, cut anything that confuses or overwhelms.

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
