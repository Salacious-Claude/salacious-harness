<!-- harness:begin (managed by the setup-harness skill; edit above or below this block, not inside) -->
## Agent tree (cost control)

The main session is the conductor (Opus, medium): it assigns, merges, verifies and escalates; it does not invent architecture and implements only a trivial one-file change itself. Routing spec: `.claude/harness/ROUTING.md`. Delegate on demand; do not spawn every role for every task.

| Agent | Model | Use for |
|---|---|---|
| `planner` | Fable, medium | once per task that needs more than one slice or an architecture choice; read-only, returns a JSON plan (invariants, non-goals, slices with owned files and acceptance checks) |
| `./hx route run "<slice contract>" --test "CMD"` | router picks per the attempt table in `.claude/harness/ROUTING.md` | every implementation slice: runs in a worktree, runs the test, a judge from another lab reviews; add `--apply` only after reading the diff, or apply it yourself then `./hx route applied RUN_ID` |
| `./hx route scout "<query>" PATTERN` | git grep, then free Flash-Lite, Haiku, Luna | finding files or symbols when the location is unknown |
| `explorer` | Haiku | a search the scout could not answer; every read-only audit, review or research job (a prompt or config audit, a doc review), with the report written to a scratchpad file the brief names |
| `worker` | Opus, medium | a scoped edit when `./hx route run` cannot run it (a test that needs ignored directories, a provider outage). Uncommitted work is never the reason: the route worktree is a snapshot of the tree on disk, uncommitted and new files included |
| `tester` | Haiku | running the project checks and reporting |
- The models above are the defaults. The live model, effort and fallback chain of each role (main, planner, explorer, worker, tester) are shown by `./hx models`; change them only with `./hx models set` and `./hx models fallback on|off`, which write the agent files and `.claude/settings.local.json`.
- A trivial one-file change with a known location: do it directly. Anything larger: planner once (when it needs a plan), then one `./hx route run` per slice, with the slice contract verbatim. The conductor writes the brief and checks the result; it does not write the slice.
- A read-only job that changes no repository file (audit, review, research): spawn `explorer` with no model override. Do not spawn `general-purpose`, `worker` or an `opus`/`fable` model for it: the agent_tier guard refuses those, and its escape lines are for builds that `./hx route run` cannot run.
- There is no escalation agent. A slice that fails three attempts is split into two smaller slices with disjoint files, or the planner is recalled because the plan is wrong.
- Split independent work across parallel `worker`s only when the pieces do not touch the same files.
- The orchestrator inspects results and reviews worker diffs itself before reporting anything as verified.
- Stop each finished subagent once its report is handled.

## Working rules
- Project checks: @@CHECKS@@.
- Do not install dependencies or change architectural decisions without asking. Commit only when asked.
- Never report a test or integration as working unless it was run in this state of the repo.
- Every "fixed", "built" or "written" claim, in a reply or in the RESUME, names the commit and the md5 of the artifact, or says "not yet". An agent's report is a claim until the main session has checked it.
- Generated files are never hand-edited; change their source and rebuild.
- A bug or gap in the harness itself (`./hx`, the guards, hooks, routing, the console) is never fixed here, not in `.claude/harness/` and not with a local workaround: file it with `./hx harness-bug "<title>" --detail "<what, how to reproduce>"` at once, the moment it is found, even when a workaround lets the task go on (a reworded plan line is a workaround, not a fix); then checkpoint and end the turn. Bugs are the highest priority: never defer one to "later" unless something truly blocks its fix. Do no task work while the WAITING FOR HARNESS FIX note shows; when the fix is released a prompt arrives: `./hx update`, `./hx verify`, `./hx harness-bug status --clear`, then carry on.
- An owner instruction that is meant to last is written to `docs/STANDING.md` in the same turn it is given. Its "Always" section applies to every task.

## Token rules
- Every tool result stays in context until the next compaction, so cap output at the source: `| tail`, `| grep`, `head -c`.
- Never read generated or bulk files whole (build output, lock files, large JSON, transcripts). Query them with `grep`, `jq` or a short `python3 -c`.
- Output or a file over about 20 KB that must be understood, not just searched (a long log, test output, a big source file): ask `./hx digest <file|-> "<question>"` first (free Flash-Lite, answer with line numbers, then read only those lines). Exit 2 (limit, secret, too big, not set up) means read it in parts with `grep`/`tail`; never a paid model in its place. Content sent on the free-tier key may be used by Google: never digest secrets or private design files.
- Images are expensive: open one only when it has to be judged.
- Batch independent tool calls in one turn; do not re-read a file that is already in context or re-run a check whose result is still valid.
- Agent briefs name the files and the acceptance check and ask for a report of 10 lines or fewer. Agents return paths, line numbers and verdicts, never file dumps or full logs.
- Replies to the user: findings and decisions only; no restating of unchanged state.

## Context ceiling and checkpoints
Ceiling: @@CEILING_PCT@@% of the window (@@CEILING_K@@k of @@WINDOW_K@@k tokens), as a target with judgement, not a wall. Hooks in `.claude/settings.json` call `.claude/harness/ctx_guard.py`, which reports the zone:
- near (from @@SOFT_K@@k): start no new task. Finish the one in progress; if between tasks, checkpoint and compact early.
- over (from @@CEILING_K@@k): finish the task in progress only if it is nearly done, then checkpoint. Start nothing new.
- hard cap (from @@HARD_K@@k): checkpoint at the next safe point whatever is in progress.
- Before starting a task, estimate its size; if it clearly will not fit under the ceiling, checkpoint and compact first.

- Checkpoint = append a `## CP<n>` block to `@@RESUME@@` (`/checkpoint`), as the last tool call of the turn. Do it at each milestone and when the ceiling reminder appears, then run `./hx compact` as the last tool call: the session compacts itself when the turn ends (it types `/compact` into its own tmux pane, then a continue prompt once the compaction is done, so the work goes on from the checkpoint's Next step). Do not ask the user to compact. Outside tmux, say "checkpoint current, safe to /compact".
- The RESUME is append-only: older blocks are never edited; small progress is one amendment line under the last block. Dates and times are absolute. Only the main session writes it; agents report to the main session.
- Checkpoint before any wait that may last 45 minutes or more (an owner decision, a long run, the end of the queue). From the near zone up, every turn that used tools ends with an amendment line or a new block as its last tool call; the Stop hook blocks the stop once until it is there.
- After a checkpoint written for a compaction, run `./hx compact` and end the turn; start no new work in that turn.
- Waiting for an allowance reset (the owner says to wait for the reset, or the week's allowance is too close to do anything): checkpoint, then run `./hx park [--until "YYYY-MM-DD HH:MM"]` as the last tool call (the owner's `/park [time]` does both), never `./hx compact`. It types `/clear` (no summary is paid for, the new context holds only the last CP block) and sends no continue prompt; with `--until` a continue prompt is typed at the reset. While the PARKED note shows, do no work and answer the owner in one line; when the owner says to go on now (or types `/unpark`), run `./hx unpark` first. A HARNESS BUG nudge lifts the park itself (bugs come first) and says how to park again after the close.
- A manual `/compact` (and `./hx compact`) is refused while work is newer than the last checkpoint; an automatic or idle compaction makes the guard append a record line itself. Claude Code also compacts an idle window by itself at about 54 idle minutes when it is at least `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` (100k, the owner's value; the installer sets it in `.claude/settings.json`; never change it without the owner's say). The harness idle watchdog covers every size: at each turn end the Stop hook starts it, and after 50 idle minutes (`idle_watch_min` in config, `idle_watch: false` turns it off) it types `/compact` with no continue prompt; the guard writes the record line. `./hx status` shows both.
- After a compaction or restart the last CP block is injected; read only it and the one file the next step needs.
- `./hx status` prints the current context size and verdict.
- Compact instructions: the summary does not restate this file or `docs/STANDING.md`. It holds, in 1,200 words or fewer: the owner's messages since the last compaction (verbatim where they set a rule), the task in progress with files and line numbers, what was run and its result, running background tasks with ids, and the next step.

## Spend guard
The spend guard trips on token rates, job/result limits, or allowance thresholds; it pauses Claude, subagents and Codex and alerts the owner. Only the owner releases it by typing `! ./hx spend resume`; the model never runs that command. Use `./hx spend status` to inspect it and `./hx spend calibrate` to suggest thresholds.

## Harness commands
`./hx status` (context, idle-compaction flag, agents, Codex), `./hx compact` (self-compaction, last tool call of a turn), `./hx provider off|on codex|gemini` (`/codex off`, `/gemini off`: the owner's machine-wide switch; an off provider is skipped by `./hx route` with no Fallback ask; Claude is always on), `./hx park [--until "YYYY-MM-DD HH:MM"]` / `./hx unpark` (wait for an allowance reset with an empty context), `./hx verify` (self-test), `./hx update` (pull the harness repository and re-install when it is newer; also runs at session start), `./hx updates` (Claude Code, Codex CLI and Gemini CLI versions, no tokens: Codex and Gemini update at session start while idle, a newer Claude Code restarts and resumes the session after 5 idle minutes (configurable with `idle_restart_min`; `idle_restart: false` disables it), or at the next self-compaction; `--apply` updates now), `./hx start` (tmux session with Claude Code and one live feed tab per agent role), `./hx tabs` / `./hx panes` (the feeds, inside tmux; they read transcripts only and cost no tokens), `./hx codex ...` (delegation queue), `./hx explore "<question>"` (read-only repository question for Gemini Flash on the free-tier key in `.env`; exit 2 or 3 means use the Claude `explorer` agent), `./hx digest <file|-> "<question>"` (a big file or piped output to Flash-Lite on the free-tier key, short answer with line numbers; exit 2 means read it in parts), `./hx models` (per-role model, effort and fallback chain; `set <role> --model M --effort E --fallback A,B`, `fallback on|off <role|all>`), `./hx mode <model> [--for 5h | --until 18:00]` / `./hx mode normal` (run the main session on another model while the usual model's allowance is short; new sessions start on it, a running one switches with `/model`; while it is on, no agent is spawned on a model above it), `./hx harness-bug "<title>" --detail "..."` (forward a harness bug to the harness repo and wait for the fix; `status [--clear]`), `./hx graph [--check]` (build or refresh the graphify knowledge graph `graphify-out/graph.json` for the console, code only, no tokens; it also runs at session start when the graph is missing or older than the last commit), `./hx rename NEW_NAME` (move the project folder and rename the project; dry run first, then `--apply`, `--undo`). `/rename NEW_NAME` in Claude Code also offers the folder rename: the session shows the dry run and asks; on a yes it runs `./hx rename NEW_NAME --apply --when-claude-exits` as its last tool call and ends the turn, and a helper exits, moves the folder and resumes the session in the same tmux pane. Settings: `.claude/harness/config.json`.
<!-- harness:end -->
