# Working on agent-guard

Read "What this is" in [README.md](README.md) first. Judge every change against it.

## Before adding a rule

Add it only if every answer is yes:

- Would the user regret this act?
- Does it happen in normal work?
- Can a few lines catch it?
- Does it leave safe commands alone?

If the guard would catch more than before, ask the user first.

## Reviewing

Start with the whole: does this change make the guard clearer, smaller or more useful for everyday work? Then look at the code.

- Worth reporting: crashes, safe commands that get stopped, plainly risky commands that get approved, wrong docs, and code that could go.
- Not worth reporting: unusual ways to write a risky command. The harness judges those.
- Prefer fixes that delete code. If a fix needs another fix, remove the first one.
- Finding nothing is a good result. Stop when only rare cases are left.
