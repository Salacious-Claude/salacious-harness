---
description: Park this session until an allowance reset - checkpoint, /clear, no continue prompt; "/park 2026-11-23 09:00" types one at that time
argument-hint: "[YYYY-MM-DD HH:MM]"
---

Park the session so that waiting for an allowance reset does not refill the context.

1. If any work is newer than the last `## CP` block of the RESUME, append one amendment line under it (or a new CP block if the state changed), with the Next step to take after the reset. Start no other work.
2. As the last tool call of this turn, run `./hx park` - with `--until "$ARGUMENTS"` when a time was given ("$ARGUMENTS"), else bare. Make no tool call after it.
3. Reply in one line with the tool's output (wake time, or "idle until the owner types"). If it says it is not inside tmux, tell the owner: checkpoint current, safe to type /clear.
