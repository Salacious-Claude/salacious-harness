---
name: codex
description: Show the Codex CLI (ChatGPT subscription) login, queue and usage status, and handle a Codex result that `./hx route` produced. Codex work is never queued by hand; slice routing, Codex included, is decided by `./hx route` alone. Use when the user says "Codex" or asks for Codex status.
---

Guide: `.claude/harness/CODEX.md` (setup, modes, limits). Routing: `.claude/harness/ROUTING.md`. Tool: `./hx codex ...`.

0. `/codex off` or `/codex on` (the owner's words): run `./hx provider off codex` or `./hx provider on codex`, reply in one line with its output, and stop. The switch is machine-wide: while Codex is off, `./hx route` skips Sol, Luna and Astra with no Fallback ask (the owner turning it off is the approval) and `./hx codex add|run|resume` refuses. Claude can never be turned off.
1. `./hx codex status`. Login must be `chatgpt`. `none`: ask the owner to run `! ./hx codex login --device-auth`; carry on meanwhile (the router picks another model). An active limit: leave the queue alone and carry on.
2. Codex work is never added by hand. A slice goes through `./hx route run "<slice contract>" --test "CMD"`; the router decides when Codex (Sol, Luna, Astra) runs.
3. A task still in the queue (`./hx codex list`): `./hx codex show ID`. The answer is a claim, not proof. Review: check each finding against the code before acting on it. Implement: `./hx codex diff ID --stat`, read the patch file, `./hx codex apply ID --check`, `apply ID`, then run the project checks yourself in the main tree.
4. `./hx codex close ID` when handled (`--failed` when the result was unusable).

Exit code 3 = subscription limit: the task is kept as LIMIT_REACHED, nothing else is launched until the time shown; never switch to an API key, another account or another model. BLOCKED with a model message: report it to the owner, do not substitute.
