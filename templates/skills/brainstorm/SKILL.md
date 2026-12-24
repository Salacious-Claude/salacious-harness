---
name: brainstorm
description: Use before building a new feature or a behaviour change whose why or how is still open - turns the idea into an approved design, then hands it to the harness planner, one ./hx route run or a direct edit. Not for bug fixes, harness-bug tickets, a slice already planned, or a trivial one-file change with a known location (just do that).
---

Harness version of `superpowers:brainstorming`: use this one, not that one. Same method (the why before the build,
approaches, a design, an approval gate), routed the harness way.

## HARD GATE
No code, no slice, no planner call, no worker until the owner has approved the design (or the one-line statement for
a trivial change). Approval of a design never releases a spend guard, a Fallback ask or a refusal hold: those keep
their own owner steps.

## 1. What do you actually know?
Before asking anything, look: the files the request names, CLAUDE.md, `docs/STANDING.md`, the last checkpoint, one
scoped MemPalace query if the topic may have come up before. Then sort the request:
- why and how are clear and it is small: state it in one line, ask for a go, skip the rest.
- something is open: the first message either echoes the request back in your words, asks ONE open question,
  or (if you know enough) gives the short design straight away.

## 2. Questions
- One question per message. Get the owner describing (what happens today, what should happen, who uses it) before
  you offer options.
- Open "why" or "what for" questions: plain text, no options.
- A choice between named options: an AskUserQuestion, header `Approach`, the recommended option first with
  "(Recommended)". Approaches get a message of their own: 2-3 options, the trade-off of each, your pick and why.
- Play the understanding back in a few lines before writing the design.

## 3. Size the work, pick the route
| Size | Doc | After approval |
|---|---|---|
| trivial (one file, known location) | none: a one-line statement | the conductor edits it |
| one slice | short doc (intent, change, check) | one `./hx route run "<slice contract>" --test "CMD"` |
| project (several slices or an architecture choice) | full doc + builder check | `planner` with the doc path; its plan feeds the slices |

Do not give a small change a multi-message interview.

## 4. The design doc
Path: `docs/specs/YYYY-MM-DD-<topic>-design.md` (a project's own folder preference wins). Sections as the work needs:
Intent, Goals, Non-goals, Anti-goals (failure even if it "works"), Findings (why each change, with file:line),
Approaches (each with the pick and the reasons), the change itself, Install and checks, Left to the builder,
Owner decisions. Plain short sentences. Not committed until the owner asks.

## 5. Builder check (project size only)
The `planner` agent is the builder check. Spawn it with the doc path. Sort its `ASK:` lines (in `non_goals`) into:
1. answered already or minor: answer from the doc, no message;
2. the conductor's call: decide, mark it in the doc as yours;
3. the owner's: one message with all of them.
No `ASK:` lines: its plan is the plan. If owner answers change the doc, call the planner once more on the new doc.
Never spawn `general-purpose` for this: the agent_tier guard refuses it.

## 6. Spikes (to learn whether something works)
- No repo code needed: build it in the session scratchpad; delete that dir when the spike is done.
- On repo code: `./hx route run "Research spike, not to be applied: <what to try>" --test "CMD"`, never `--apply`;
  the run's worktree is the throwaway. Read the result and the diff; nothing lands. The conductor never writes a
  throwaway into the main tree.

## 7. Visuals
Text sketches (boxes, tables) in the message. For a real mockup, offer an artifact page once, in a message of its own.

## 8. Approval
Show the doc path and ask for approval. On approval, in the same turn:
- owner decisions meant to last go to `docs/STANDING.md`;
- a checkpoint line names the doc;
- one MemPalace `decisions` drawer, if the server is connected.
Then follow the route from step 3.

## Red flags
| Thought | Reality |
|---|---|
| "It is obvious, I will just build it" | Obvious to you. One-line statement, get the go. |
| "I will ask everything at once" | One question per message. |
| "I will invoke writing-plans" | The harness plans with `planner`; write the doc, hand it the path. |
| "A quick spike in the tree" | Scratchpad or a `research` route run, never the main tree. |
| "They approved, so the guard is fine" | Approval of a design releases nothing. |
| "Small change, full doc anyway" | Size first; trivial gets one line. |
