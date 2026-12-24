---
name: checkpoint
description: Write a checkpoint block (CP n) to the project's RESUME file so the session can be compacted or restarted without losing state. Use at every milestone, when the context ceiling reminder appears, before any wait that may last 45 minutes or more, before /compact, and at the end of the work.
---

Append ONE new block to the end of `@@RESUME@@` (never rewrite or edit older blocks), in one tool call, as the last tool call of the turn. Only the main session writes this file; `worker`, `tester` and the other agents report to the main session, which records their results.

```
## CP<n> (<YYYY-MM-DD HH:MM>) <one-line state> -- safe to /compact
- ITEMS: one line per item: <item>: DONE | BUILT | WRITTEN | OPEN | BLOCKED,
  <branch> <commit> + <artifact> md5 <8 hex>, or "not yet"
- RUNNING: background jobs, monitors and agents with their id or PID, or "none"
- UNVERIFIED: anything written but not run, or not confirmed by the owner
- RULINGS: new owner rulings since the last CP, quoted in the owner's words
- OPEN QUESTIONS: what waits on the owner
- NEXT: the single next step, and what must be true before it starts
```

Rules:
- `<n>` is the previous CP number plus one. Keep the block under 25 lines; point to files instead of pasting content.
- Small progress inside the same task may be one amendment line under the last block (`- CP<n>a <date time> <what changed>`); once that block passes about 40 lines, write a new block instead.
- A "fixed", "built" or "written" claim names the commit and the md5 of the artifact, or says "not yet". Record only what was actually run; an unrun test is listed under UNVERIFIED. A result an agent reported and the main session did not check is UNVERIFIED too.
- Use absolute dates and times; never "today", "tonight" or "yesterday".
- An owner ruling that is meant to last also goes to `docs/STANDING.md` in the same turn.
- Write the block BEFORE any wait that may last 45 minutes or more (an owner decision, a long run, the end of the queue): the prompt cache goes cold while the session idles, and a compaction or restart may come at any minute.
- From the soft line up (`./hx status` names the zone), end every turn that used tools with an amendment line or a new block as the last tool call. The Stop hook blocks the stop once while work is newer than the RESUME, and `/compact` is refused until the record is current.
- Before the block, run `./hx status` and report its verdict. The RESUME block is the last write; when compacting, it is the last write before `./hx compact`, and `./hx compact` is the last tool call.
- Finish with exactly: "checkpointed CP<n>, checkpoint current, safe to /compact". When the checkpoint is for a compaction, run `./hx compact` after the block as the last tool call and start no new work in that turn: the session compacts itself when the turn ends. Never ask the user to compact. Outside tmux, `./hx compact` cannot type `/compact`, and the closing line only tells the user it is safe to type `/compact`.

A file under /tmp or the session scratchpad that the next step needs: name its full path in the block. The harness keeps a copy in `.claude/harness/state/rescue/` and restores it after a reboot; the job that ran there does not survive, so say how to rerun it.
