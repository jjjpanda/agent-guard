# Setup for each app

Start with [Setup](README.md#setup) in the README. Then follow the part for your app.

## Claude Code

Merge [hooks.sample.json](hooks.sample.json) into `~/.claude/settings.json`.

## Antigravity

Copy [hooks.antigravity.sample.json](hooks.antigravity.sample.json) into a plugin `hooks.json`.

With its sandbox on, allow `write_file` on two folders:

- `~/.agents/state`
- `agent-guard` in your temp folder

Use full paths. On Linux and macOS with no temp variable set, use `/tmp/agent-guard-<user>`.

## Codex

Merge [hooks.codex.sample.json](hooks.codex.sample.json) into `~/.codex/hooks.json`.

Its sandbox must write both folders. Add them to the `filesystem` table of your permission profile:

- `'~/.agents/state' = "write"`
- `'~/AppData/Local/Temp/agent-guard' = "write"` (Windows)

## opencode (v2)

Add a plugin in `~/.config/opencode/plugins/`:

```js
import { Plugin } from "@opencode/plugin";
import { plugin } from "file:///path/to/agent-guard/opencode.js";
export default Plugin.define(plugin);
```

In `opencode.json`, set `edit` and `shell` permissions to `ask`, so the plugin can judge each call.
Then deny `edit` for the Plan and Explore agents, to keep them read-only.
Set `AGENT_GUARD_PYTHON` if `python` is not on `PATH`.

## Reply checks

Optional. Replies are scored by [strata](https://github.com/jjjpanda/strata):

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
