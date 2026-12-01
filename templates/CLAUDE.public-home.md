# Harness clone

This folder is a public clone of the harness skill. `CLAUDE.md`, `.claude/`, `hx` and `docs/inbox/` are this clone's own files: git ignores them through `.git/info/exclude`, so they are never committed.

## Checks
- `python3 templates/harness/tests/test_guards.py`, `test_route.py`, `test_route_run.py`, `test_harness_bug.py`, `test_graph.py`, `test_digest.py`
- `python3 tests/console/test_backend.py`, `python3 tests/console/test_install.py`
- `./hx verify` in a project after `./hx update`.

## Rules
- Fix harness bugs here, in `templates/`, never in a project's installed `.claude/harness/` copy.
- Commit each fix on branch `local`. The branch tracks `origin/main`; do not commit on `main`.
- Never edit `VERSION` in `install.py`: the release owner raises it. A local commit shows as `<version>+local.<sha>`.
- Projects forward harness bugs here with `./hx harness-bug`: tickets in `docs/inbox/`.
  - `./hx harness-bug list` shows the open tickets.
  - Fix each in `templates/`, commit it on `local`, then `./hx harness-bug close <id> --note "..."`.
  - Close refuses while tracked changes are uncommitted: commit first.
- Never run bare `./hx console`: it opens a second window. Use `./hx console --check`.
- Commit only when asked. No new dependencies without asking.
