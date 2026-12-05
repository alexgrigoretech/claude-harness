---
name: title
description: Set or clear the terminal tab name for this session. Use when the user says "title", "/title", "name this tab", "rename the tab", or "set the tab title".
---

# Title

Find the "Progress row" line added to the context on `UserPromptSubmit`. Use the interpreter, `turn_progress.py` path, and session ID printed there. If the line is missing, say in one line that the progress feature is off on this machine and stop.

Run `<interpreter> <turn_progress.py path> title --session <id> --name '<name>'` through the Bash tool, using the `--session` value from the progress row. Put the name in single quotes so the shell expands nothing in it, and write an embedded single quote as `'\''`. If it starts with a hyphen, attach it to the name option with an equals sign. With no name given, pass `--name ""` to restore the folder name. Report the line the command prints.

The title also shows the progress percent when available, an hourglass while background work runs, and a check mark when the turn ends. Set `terminal_title: false` in the machine JSON to turn off tab title updates.
