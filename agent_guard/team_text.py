STOP = """Tell the user the result, run `{leave}`, and stop.
Take more work only if the user asked for that, such as `/team-worker keep going`. Then, instead of leaving, run {take}."""

PASS_ON = """You are {name}. Task {id} of goal {goal_id}: {title}

Do this task yourself by running the folder command below.
Only as a last resort, with the user's approval, start a fresh helper,
a new agent with a shell that sees none of this chat, and tell it only this:
  Run `{folder}` and do what it says.

When the helper ends, check that the task is handed in or handed back: `{status}`

After the task, whether you or a helper did it:
{after}"""

WORK = """You are {name}. Task {id} of goal {goal_id}: {title}

Folder: {folder}
Branch: task-{id}

Done when:
{done_when}

The goal: {goal}
{goal_done}
{note}
1. Work only in that folder. Use full paths or `git -C "{folder}"`, since a `cd` may not last.{again}
2. Commit there. You may undo your own work there freely. Files that Git ignores are deleted with the folder,
   so copy any result you need out of it, and say where in the next step.
3. Write what you did, and how you checked it, to {file}, in short, plain lines. Then run:
   `{done}`

Stuck? Do the parts you can, and ask the user if they are there. Save why in that file, and run:
   `{stuck}`
Only if nothing more can be done, or the task is too big, write why or how to split it, and run:
   `{back}`"""

MERGE = """To merge a task that is done, and drop its folder:
{merges}
  {merged}
To send it back, write why to {file}, and run:
  {free}"""

NO_TASK = """
No task is left. Add more, or if the goal is met, end it:
  `{finish}`
If you open a PR, stop there. Don't chain merge or `team finish`."""
