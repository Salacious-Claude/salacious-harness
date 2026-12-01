# Codex delegation

Claude Code stays the orchestrator. `./hx codex` is the lane `./hx route` uses to run Codex models through the official
Codex CLI, paid by the owner's ChatGPT subscription. No OpenAI API request is made by this lane.

## Setup (once per machine)
- CLI: `@openai/codex`, looked for in `.tools/codex` of the project, then `~/.local/share/claude-harness/codex` (`npm install --prefix ~/.local/share/claude-harness/codex @openai/codex`, shared by all projects), then on `PATH`. Installing it is the owner's decision.
- Login (owner, interactive): `./hx codex login --device-auth` (or without the flag for the browser flow). The login is
  stored by Codex in `~/.codex`; this project never reads that folder.
- Check: `./hx codex status` must show `"login": "chatgpt"`.

## What keeps it on the subscription
- Every Codex call gets an environment without `OPENAI_*`, `CODEX_*` (except `CODEX_HOME`) and any variable whose name
  holds KEY, TOKEN, SECRET, PASSWORD or CREDENTIAL. An `OPENAI_API_KEY` of your own is left as it is.
- Every call passes `forced_login_method="chatgpt"`; a run starts only when `codex login status` reports a ChatGPT login.
- The model is `codex.model` in `.claude/harness/config.json` (default `gpt-6.2-sol`). When the account cannot use it the task becomes BLOCKED with the CLI's message; no other
  model is chosen.

## When Codex runs
Slice routing, Codex included, is decided by `./hx route` alone (`.claude/harness/ROUTING.md`); no session queues Codex work by hand.

## Modes
| Mode | Where Codex works | Result |
|---|---|---|
| `review` | live repository, read-only sandbox | findings with file:line |
| `plan` | live repository, read-only sandbox | ordered steps with files, checks, risks, open questions; no code |
| `debug` | read-only; `--write` gives it a worktree | cause, evidence, fix |
| `implement` | own git worktree, a copy of the main tree as it is on disk, in `.claude/harness/state/codex/wt/ID`, sandbox `workspace-write` | `changes.patch` for review |

`--web` on `add` gives the model its live web search tool (research: sources, licences, prices); shell commands stay without network, and the task header tells it to search with generic terms only.

`--add-dir DIR` (relative to the repository root, or absolute) gives the task read and write access to a directory outside the snapshot, such as git-ignored downloaded sources; in an `implement` worktree it is linked in at the same relative path, so the brief's paths work, and the link is kept out of `changes.patch`. Every write task (implement, debug --write) also gets `codex.link_dirs` from `.claude/harness/config.json` the same way (project-relative, default `[".tools"]`, a missing one skipped), so project tools in ignored dirs such as `.tools/godot` run in the worktree. A nested git repository (its own `.git`, not a submodule, such as a git-ignored framework checkout) is absent from the outer snapshot: for a write task, each nested repo that `--files` names (or `codex.nested_repos` lists, `"all"` for every one) gets its own snapshot worktree at the same path, and its diff goes into `changes.patch` with the dir as path prefix, so `./hx codex diff/apply` cover it. A `--files` path inside a nested repo whose snapshot worktree cannot be set up fails the job at start instead of losing the edit.

Worktree facts: it starts from a snapshot of the main tree taken when the task first runs: committed files, uncommitted
changes and untracked files that are not ignored. No commit is needed first, and the snapshot touches neither the index,
the working tree nor the branch. Ignored files (build outputs) are not in it and LFS files are pointers, so runtime checks
happen in the main tree after `apply`. A git-ignored file or small dir that the task text names by path (a brief under
`.superpowers/`) is copied into the worktree at `run`, up to 5 MB in all, and kept out of `changes.patch`; `add` prints a
note naming them. Inline anything larger into the task file. A job that changed nothing and whose answer starts
"Blocked" ends BLOCKED (exit 1), not WAITING_FOR_REVIEW. The patch is relative to the snapshot: it applies cleanly as long as the main tree
did not change the same lines meanwhile, so work on other files while a task runs. `--rust` gives cargo a shared target folder
`.claude/harness/state/codex/target` and offline mode. Two write tasks with overlapping `--files` do not run at the same time.
`--add-dir` paths outside the repository do not count as overlapping writes.
Nothing is committed, merged or pushed by the tool; `apply` is a plain `git apply` after `--check`.

## Queue and states
State is `.claude/harness/state/codex/queue.json` (machine-local, not committed), per task `jobs/ID/` with `task.md`, `events.jsonl`,
`last.md`, `changes.patch`. Fields: id, priority 1-5, title, files, acceptance, scope S/M/L, state.
READY -> RUNNING -> WAITING_FOR_REVIEW -> COMPLETED; FAILED (crash, timeout, interrupted; `resume` continues the
session), BLOCKED (login, model, or parked by hand), LIMIT_REACHED.

## Allowance
Exit code 3 means a subscription limit. Exit code 4 means a spend pause: keep the task, do not retry, and tell the owner.
`codex exec` does not report the remaining allowance, so there is no percentage here. `status` shows what this tool
started in the last 5 hours and 7 days, and the last limit message. After a limit message nothing is launched until the
time Codex named ("try again in 2 hours" or "try again at 11:23 AM", local time; 30 minutes when it named none); the
task keeps its session and `run ID` continues it. When that time is more than `codex.long_wait_min` (60) minutes away
and a task waits on Codex, `run`, `notice` and the prompt and Stop hooks print "LONG CODEX WAIT": the session finishes
the step in progress, checkpoints and runs `./hx compact --codex-wait` (next step needs Codex) or `./hx compact`
(other work is next) instead of waiting in a large context (the Stop hook blocks
once per limit; not below `codex.long_wait_min_tokens`, 40k). `./hx codex longwait` prints the line when it applies. After `./hx compact
--codex-wait`, while the limit is active and a task waits on it, the continue prompt is held until the reset (+60 s), and
dropped if the owner or a background task woke the session meanwhile; `./hx status` shows it. Runs happen only
inside an active Claude session; there is no background job that spends allowance on its own.

## Known limits
- The read-only sandbox stops writes and network use by commands, but Codex can read files outside the repository. The
  task header forbids opening credential files; that is an instruction, not a barrier.
- Codex sends the files it reads to OpenAI under the ChatGPT account; do not cite private files in a task unless the owner allows it.
- **DNS under WSL:** WSL's built-in resolver made about two of three of Codex's lookups fail ("error sending request for url"). The wrapper therefore starts Codex through `bwrap` with its own `resolv.conf` (same user, same files; only the DNS server differs). Default server `1.1.1.1`; `HARNESS_CODEX_DNS=<ip[,ip]>` changes it, `HARNESS_CODEX_DNS=off` disables it. Codex's host lookups then go to that server.
