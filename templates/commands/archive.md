---
description: Park this session like /park and move it to the console's archived list - checkpoint, /clear, no continue prompt ever
argument-hint: "[YYYY-MM-DD HH:MM]"
---

Archive the session: the same owner park as `/park`, and its tmux session moves to the archived list in the console rail.

1. If any work is newer than the last `## CP` block of the RESUME, append one amendment line under it (or a new CP block if the state changed), with the Next step to take when it is picked up again. Start no other work.
2. As the last tool call of this turn, run `./hx archive` - with `--until "$ARGUMENTS"` added when a time was given ("$ARGUMENTS"). Make no tool call after it. It is an owner park (`--owner`): the harness never lifts it, only the owner's `/unpark` or go ends it. `/unpark` does not move the session back; the owner drags it back in the console.
3. Reply in one line with the tool's output. If it says it is not inside tmux, tell the owner: checkpoint current, safe to type /clear.
