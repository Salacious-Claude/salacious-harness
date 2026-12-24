# Changelog

All notable changes to Salacious Harness. Versions are the `VERSION` in `install.py`; a project picks up a
new version with `./hx update`. Before the first public release the harness was developed privately, so the
entries below are grouped by day and area rather than listed one version at a time.

## 1.0.505
Changes since 1.0.254.

### Machine-wide queues and guards
- `./hx cpu run` and `./hx gpu run` queues ordered by declared run time; pausable GPU jobs; `./hx gpu off|on`
  and the `/gpu` command; GPU hang watchdog that reports the sign that tripped.
- Disk guard with claims for bulk writes, enforced CPU pre-flight for heavy commands, crash recovery.
- Allowance stop, quota forecast (`./hx quota`), provider switches including the free lane.

### Routing
- Slices: richer brief and premise checks, fault triage that separates environment faults from model faults,
  diagnostics command, steering notes, per-run event log, quota-aware judge choice.
- Worker worktrees get the git-ignored files, libraries and Git LFS content their tests need.
- Web reads through `./hx route web`.

### Sessions
- `/park`, `/unpark`, `/archive`, stall nudge, idle and self compaction, restart recovery of `/tmp` work.
- Ticket log (`./hx ticket`), announcements, `./hx rename`, `./hx statusline`, Colab jobs (`./hx colab`).
- Model pins that follow newer releases.

### Mission Control console
- Redesigned header, rail, footer and panes; session status at a glance; queue, tickets, proposer and office
  views; session view over the transcript; import an existing folder as a project.
- Much lower idle GPU use; optional holiday scene.

## 1.0.254
- Install needs no project: `python3 install.py` with no options inside a clone sets up the clone (local
  branch, `CLAUDE.md`) and installs the harness into it; then `./hx console` and **New project** make the
  first project. `--project-dir` still adds the harness to an existing project.
- A clone's `git status` stays clean after setup: `.gitignore`, `docs/RESUME.md` and `__pycache__/` are
  excluded locally.

## 1.0.253 - first public release

### Public release preparation
- The shipped tree is scrubbed for the public release: private project names, machine paths and personal
  details are removed from code, templates, tests and docs.
- Tests that read a private-name list now load it from the release guard at run time and skip when the
  guard is not installed, so no such list ships.
- `tests/console/test_install.py` runs in the public tree (no `.gitignore`, `PUBLIC_RELEASE` marker present).
- The three baseline test failures are fixed; `./hx verify` skips the `config.json` check in a source tree
  that has no installed config, and stays strict in an installed copy.

### 1.0.248 - 1.0.252: token use
- Judge fail-fast, size tiers for slices, warm worktrees, and the whole test command and frame in the brief.
- Judge handoff; cut-off logs and ceremony defects no longer block a slice.
- Weekly waste line in the status output (counts only harness-bug filing work).
- A fallback from the default worker model to another model raises the owner's Fallback question.

### 1.0.230 - 1.0.247: routing
- Route learning: run results are collected and remembered across runs.
- Refusal holds: a refused slice waits for the owner instead of being discarded silently.
- Console Route view: error banner, model picker, one-shot model picks.
- Judge citations, provider liveness checks, park guard fixes, graph fixes.

### 1.0.213 - 1.0.229 (2026-11-25 to 2026-11-29): public installs
- Claude-only default per project for public installs; a Claude judge when no other lab is switched on.
- Shipped code is path-free.
- A public clone gets a `local` branch and a home session (`CLAUDE.md`) on setup.
- Release watch, cache-read cap, and a size estimate before each slice.
- Console: the first prompt of a new session is sent past the fresh-session hint.

### 1.0.192 - 1.0.212: routing safety and cost caps
- Hard per-run Claude token cap for route workers and the planner, shared across parallel runs.
- Manual provider switch: `/codex off`, `/gemini off`.
- `./hx route run` refuses nested-repository or git-ignored targets before any model call.
- A test command that exits 126 or 127 stops the slice as a brief defect.
- Judge nits never fail a slice; the merge note lists each slice's goal and changed files.
- Stream EOF errors are rerun with backoff.
- Owner freeze: the tool guard refuses work outside the harness repository while frozen.

### 1.0.109 - 1.0.191 (2026-11-23 to 2026-11-24): console Proposer and scouts
- Code scout and Doc scout propose changes; the Proposer pane reviews, applies and merges them, with bulk
  actions, a stale-proposal guard and a retry for a failed apply.
- Review pane for image, audio and text assets.
- Console: New session, trust step, Close/Delete project, web permission dialog.
- `./hx route run` works in a repository with no commits and brief-checks every slice before any worker.
- `./hx verify` checks local imports.

### 1.0.42 - 1.0.108 (2026-11-20 to 2026-11-22): routing, console, guards
- Planner agent and multi-model slice routing (`./hx route`), with owner-approved fallbacks.
- `./hx graph` knowledge graph, `./hx harness-bug` inbox, Branches pane.
- Permission pop-up, tool guards, `/typo`, agent tier rule.
- Idle watchdog and idle compaction floor; worker failure fallback.
- Console usage meters for Claude, Codex and Gemini; project switch in one frame.
- Jarvis voice: local model warm-up and CPU mode.

### 1.0.27 - 1.0.41 (2026-11-18 to 2026-11-19): spend guard and console
- Spend guard for Claude, subagents and Codex; only the owner releases it.
- Mission Control console (Tauri window with a WSL backend), Core tab, update screen.
- Update detector for Claude Code, Codex CLI and Gemini CLI; `/update` restarts Claude Code in place.
- `/rename` moves the project folder; `/park` and `./hx park` wait for an allowance reset.
- Jarvis voice first version.

### 1.0.5 - 1.0.26 (2026-11-17 to 2026-11-18): first versions
- `setup-harness` skill, installer and templates; `./hx update` with a session-start pull.
- Codex delegation on uncommitted files.
- Self-compaction (`./hx compact`) with a continue prompt, idle-compaction flag, and waits for drafts and
  Codex limit resets.
- `/cookies`.
