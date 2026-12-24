---
description: Park this session until the owner unparks - checkpoint, /clear, no continue prompt ever; "/park 2026-11-23 09:00" only notes that time
argument-hint: "[YYYY-MM-DD HH:MM | all]"
---

Park the session so that waiting for an allowance reset does not refill the context.

1. If any work is newer than the last `## CP` block of the RESUME, append one amendment line under it (or a new CP block if the state changed), with the Next step to take after the reset. Start no other work.
2. As the last tool call of this turn, run `./hx park --owner` - with `--until "$ARGUMENTS"` added when a time was given ("$ARGUMENTS"). Make no tool call after it. `--owner` marks the owner's park: the harness never lifts it, not at that time and not for a harness bug; only the owner's `/unpark` or go ends it.
   The argument `all` is not a time: for `all`, run `./hx park --owner` without `--until` for this session, because the prompt hook has already handled the other sessions.
3. Reply in one line with the tool's output (wake time, or "idle until the owner types"). If it says it is not inside tmux, tell the owner: checkpoint current, safe to type /clear.
