# Multi-model routing spec

Owner paste, 2026-11-20 (second version, sent as "Update"; it replaces the first, which had Astra as the only OpenAI model).
The text below is verbatim. Owner decisions on top of it ("yes to all, headless, start stage 1"): the main session is the
Opus conductor and Fable is the planner only; the unsticker is deleted; when Anthropic is exhausted a headless driver
carries the loop on, not a manual handover.
Build stages: 1 `route.py` (routing core, dry-run fixture, `tests/test_route.py`), 2 provider runners and the headless
driver, 3 wire-in (agents, `CLAUDE.md`, setup-harness templates).

---

You are implementing a multi-model harness. Do not redesign the roles, the chains, or the attempt table. Map this onto the existing runtime. If a primitive is missing (model client, effort, provider health, shell test runner), add the smallest piece that provides it. No vector store, no new framework, no second orchestrator.

Show the file map and the agents you will replace, then implement. Do not widen the design.

## Why these bindings are fixed

Fable 5.2 plans. It leads long-horizon work (agents 75 vs Opus 64, FrontierSWE 69.9 vs 62.3, Remote Labor 41.3 vs 21.3). Opus 5.5 conducts. Coding is a tie, Opus is half the price, and Opus holds a huge repo better (ProgramBench 91.2 vs 85.6). Neon is the Gemini coding model and it is available. Haiku does not judge correctness.

OpenAI is three models, not one. gpt-6.2-sol is the resident model: on FrontierCode it is within about half a point of Astra at about a fifth of the cost. gpt-6-luna is the cheap model ($0.10 / $0.50) and is the only OpenAI model used for routing, search, and log triage. gpt-6.2-astra is the flagship and is allowed in exactly two places: the planner fallback, and long_job attempt 3. Do not invent Terra. A second quality failure switches lab. A quota miss is not a quality failure. Search uses tools first, then the free Gemini bucket, and never paid Neon.

## Labs and models

Three paid providers, plus one free bucket that is not the paid Gemini provider.
Billing (owner 2026-11-23): the Gemini API key serves only gemini_free (Flash and Flash-Lite daily free quota). Every other
Gemini model (Hydrogen, Neon, Carbon) goes through the Gemini CLI (`agy`) on the owner's Pro plan: a subscription, never
free. Only gemini_free is called free in reports and replies.

- anthropic: claude-fable-5-2, claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5
- openai: gpt-6.2-astra, gpt-6.2-sol, gpt-6-luna
- gemini: gemini-4-hydrogen (fast), gemini-4-neon (coding). Neon is available. Do not feature-flag it.
- gemini_free: gemini-3.5-flash-lite only. Separate key, separate health flag.

Manual switch (owner 2026-11-24): `./hx provider off|on codex|gemini` (`/codex off`, `/gemini off`) turns openai or
gemini (agy) off in every project; `./hx provider status` shows it. An off provider is skipped like an exhausted one
but with no Fallback ask: the owner turning it off is the approval. `gemini off` leaves the free lane on; it has its
own switch (owner 2026-12-03): `./hx provider off gemini_free` skips gemini_free in every route step (router, scout,
web_read fall to Haiku/Luna; brief check, fault, self-check are skipped with a note) and makes `./hx digest` and
`./hx explore` exit 2. anthropic can never be turned off.

Optional flag, default false: HAS_CARBON. If true, gemini-4-carbon replaces Neon only in seats marked CARBON_SEAT.

Effort is low, medium, or high. Luna is always low. Sol is medium or high. Astra is high except the frontier judge, which is medium.

## Provider health

Each of anthropic, openai, gemini, and gemini_free is up or exhausted.

Mark a provider exhausted on: account quota, billing, insufficient_quota, or repeated 429s that are account quota rather than a short rate blip. One short rate limit retries the same model once after a backoff. It does not switch lab.

Providers reset early (owner). A paid provider's quota mark (anthropic, openai, gemini) is probed again 30 minutes after it was set, whatever reset time it named: the next call is the probe, and a quota error marks it again. A Codex queue limit recorded 30 minutes ago or more no longer blocks a launch. `./hx route reset <anthropic|openai|gemini|all>` clears a mark at once (for openai also the Codex queue limit). The free lane keeps its exact midnight reset.

Two model buckets are not the provider:
- Fable over 15% of session tokens marks fable unavailable, not anthropic exhausted. Opus and Sonnet stay up.
- Astra is unavailable when its own weekly or session bucket is empty. That does not exhaust openai. Sol and Luna stay up.
Nothing may upgrade a Sol or Luna call into Astra because Astra still has room. Astra is only called from the two seats named above.

Invoking an agent walks its chain and calls the first model whose provider is not exhausted and whose model bucket is available. Record every substitution. A quota skip does not advance the quality-attempt counter.

If the planner's Astra seat is hit and Astra is unavailable but openai is up, use gpt-6.2-sol high for that seat only, then continue the chain. Record it as an Astra downgrade, not a lab switch.

gemini_free limits, enforce locally, one Google project, one key. Extra keys in that project do not add quota. Do not create more projects to raise the cap.
- 10 requests per minute
- 500 requests per day
- 250k input tokens per minute
- reset at midnight America/Los_Angeles
A 429 or daily cap marks gemini_free exhausted until reset. It must not mark paid gemini exhausted.

If anthropic, openai, and gemini are all exhausted, stop with a quota report. Do not spin. gemini_free being up is not enough to keep planning or editing.

If only one paid provider is up, run degraded on it. Planner, conductor, scouts, and workers may share that lab. The judge may not. Mark the review unverified and continue when tests passed. Never fake a judge pass from the author's lab.

## Chain rule

Store each non-worker agent as id, chain[3] of {provider, model, effort}, can_edit, can_spawn.

Workers use the attempt table. The cell names the preferred model. If that provider is exhausted, or that model bucket is unavailable, walk the other two paid labs without consuming an attempt:

- preferred anthropic → openai, then gemini
- preferred openai → anthropic, then gemini
- preferred gemini → anthropic, then openai

Stand-ins. Never stand in with Astra unless the preferred model was already Astra.
- Gemini, effort low or a search/triage role → hydrogen low. Else Neon at the preferred effort. CARBON_SEAT uses carbon high when HAS_CARBON, else neon high.
- Anthropic, low or search or triage → haiku low. Medium conductor or review → opus medium. High implementation → opus high. The planner has no Anthropic stand-in. If fable is unavailable, the planner leaves anthropic.
- OpenAI, low or search or triage or router → luna low. Implementation, conductor, map, ordinary judge, ordinary worker → sol at the preferred effort. Planner seat and long_job attempt 3 → astra high, and if Astra is unavailable, sol high.

gemini_free is never a stand-in for a paid agent. Paid agents never write into the free bucket. Luna never edits, never judges, and never plans.

## Privacy on the free bucket

gemini_free may receive search excerpts only. Never send it a file matching a secret pattern (.env, key, token, credential, pem, secret) or a path the user has marked private. Those calls start at Haiku. Do not send it a whole repo, a diff, a test log, or a plan. Free-tier prompts may be used to improve Google's products. Paid calls must not go through this key.

## Colab

For model training or a long, heavy GPU job, offer Colab in place of local VRAM. A local GPU job runs only through `./hx gpu run`.
Run `./hx colab request` with the job script,
then ask the owner with an AskUserQuestion header 'Colab' and include the job ID, GPU and cap in the question.
Never start, allow, resume or pay yourself. A `COLAB TRIPPED` note means stop Colab work and wait for the owner.
Colab uses the owner's plan units and is not free.

## Agents

### Router
can_edit false. can_spawn false. Sees the user request plus a cached 30-line repo fingerprint. No repo crawl.
- haiku, low
- hydrogen, low
- luna, low
JSON only:
{"lane":"trivial|scoped|hard|frontier","tag":"edit|refactor|ui|debug|research|long_job","needs_plan":bool,"why":"one sentence"}
needs_plan is false only for trivial. Bad JSON: walk the chain once more, then default lane=hard, tag=edit, needs_plan=true.

### Planner
can_edit false. No code and no file writes. May call Scout-search and at most one Scout-map. Called once when needs_plan is true, then idle.
- fable, medium
- astra, high
- neon, high    CARBON_SEAT: carbon high if HAS_CARBON
If astra is unavailable and openai is up, the second seat is sol high for this call only.
JSON only:
{"invariants":[string],"non_goals":[string],"slices":[{"id":"s1","goal":string,"tag":"edit|refactor|ui|debug|research","files_owned":[string],"acceptance":[string],"depends_on":[slice_id]}]}
A slice names at most 5 tests, each by exact function name; more tests go in a separate tests-only slice that owns a new test file and depends_on the code slice.
Reject if two slices share a file, any acceptance list is empty, or there are more than 8 slices. Reject if a slice names more than 5 tests. A rejection is a quality failure: retry once on the same live model, then once at high on the next live entry. Then stop and show the user the plan.
Trivial lane skips the planner. The conductor writes a one-slice contract.

### Conductor
Resident owner after the plan exists. Assigns, merges, escalates. Does not invent architecture. If the plan is wrong, recall the planner. Implements only a trivial one-file change, with no workers, on its own chain.
- opus, medium
- sol, medium
- neon, high
At most 4 workers, and only on slices whose deps are done and whose files_owned do not overlap. Every spawn receives the slice contract verbatim.

### Scout-search
can_edit false.
1. Run ripgrep, glob, and list with no model. Read at most 40 lines around a hit.
2. If the excerpts are under 80 lines and directly answer the query, return them. No model call.
3. Otherwise call a model. Chain:
   - gemini-3.5-flash-lite, low, provider gemini_free
   - haiku, low
   - luna, low
Return paths, symbols, and excerpts. No opinions. If it opines, discard and re-ask "excerpts only" once on that same model.
This is the only agent that may call gemini_free.

### Scout-map
can_edit false. Only when the planner or conductor asks. At most 400 words: components, data flow, owning files, risks. No implementation. Does not use gemini_free.
- sonnet, medium
- neon, high
- sol, medium

### Test triage
The harness runs the test command in the shell. No model simulates a test run. This agent only classifies the log. Does not use gemini_free.
- haiku, low
- hydrogen, low
- luna, low
Input: exit code plus the whole test output; over FRAME_MAX_CHARS (60000 chars) its first 15000 and last 45000 chars verbatim with one middle marker line `[... N lines / M chars omitted from the middle ...]` that says only how many lines and characters were left out, with no error, fail or warn counts (owner 2026-11-30, 1.0.250 audit item 9) (route.py judge_frame, no model call; RES-36, owner 2026-11-30). A passing run skips the model: its frame, the judge's test_frame, is `exit 0` then that same text. The frame's second line is `command: <test command>` (RES-36; owner 2026-11-30, 1.0.250 audit item 13: the whole command reaches Sol, no 4000-char cut; TEST_CMD_FRAME_CHARS 1,000,000 chars is only a safety limit, past it one plain marker `[... N more chars of the command omitted ...]`; newlines shown as \n); the slice's `tests` record in report.json keeps the whole command and its `exit` code, and the route_log attempt event carries `test_cmd` and `test_exit`. The saved `.test-N.log` keeps the whole output.
{"status":"pass|fail|flaky","frame":"first useful lines"}
status pass with a non-zero exit is invalid. Treat it as fail.

### Workers
One slice each. May edit only files_owned. A write outside that set fails the attempt. Max 4 concurrent. Never parallelize the same file. Luna is never a worker.

Spawn payload, every time:
- the slice contract, invariants, non_goals
- on a quality retry: the previous diff summary, test frame, and judge defects, plus `previous.diff_file` {path, sha1, files, bytes}: the saved diff of that attempt, by path, never pasted (owner 2026-11-29)
- no file text is pasted: the worker reads the owned files fresh from disk with its own tools
- on a retry after a judge rejection (RES-36, owner 2026-11-30): `previous.rejection` {judge, attempt, defects [{where, defect, to_pass}] (at most 6, each field cut to 400 chars), avoid, diff_excerpt (file, hunk and changed lines of the rejected diff, no context, at most 4000 chars)} and `rejection_rule`. The same record (diff excerpt cut to 2000 chars) is kept in `tried.jsonl`, and a later run's `tried` list carries the newest one whole, so a new `./hx route run` of the slice starts from the judge's reasons, not blind.
- warm worktrees (RES-36, `route.warm_worktrees`, default true): a retry of a slice runs in the previous attempt's tree, renamed to the new attempt number (each attempt keeps its own `.diff` and test log), with `warm_tree` {files, reset_outside_owned} in the payload. Before reuse the tree is reset to exactly what the harness diff showed (what the tests wrote after it is removed: tracked files restored, untracked non-ignored files deleted; ignored build output stays) and every file outside files_owned goes back to HEAD. The diff is always taken against the run head, so attempt N's diff holds the whole change. A fresh tree is used instead when the last worker call there did not answer (stall, timeout, crash; a cut stream still carries over as before), when a slice was accepted since, or on any git error. An accepted slice's tree is removed at once; every tree is removed at run end, on SIGINT/SIGTERM and at exit; a SIGKILL leaves it for the next run's sweep (dead pid, or a run older than `route.worktree_sweep_hours`, default 12), which never touches anything outside the tree directory, then `git worktree prune`.
- `checklist` (RES-36 token fix 1): the worker's `checklist` is the `acceptance item -> file:line` list (one entry per acceptance item and per contract-named test, with `where` as `file:line`; no new output field). The worker prompt asks for literal values and names, every error path the contract names, tests that assert the named result directly. The smallest-change line (`route_run.NEON_SMALLEST`: no refactor, rename, reformatting, extra helper, test or feature) goes to the Neon worker only; no other model receives it (owner 2026-11-30, 1.0.250).
- `missing_test` gate (owner 2026-12-01): runs with no model call after tests and before self-check and judge (whether self-check is on or off). If a contract-named `test_*` function is neither defined in an added diff line nor already present in the worktree, the gate fails the attempt with a refusal record (`defect`, `where`, `to_pass`, `by=gate`) and moves to the next attempt.
- `size_note`/`size_rule` (RES-36 token fix 2): a slice whose first cell is not Claude and whose no-LLM raw estimate is at least `SIZE_NOTE_RAW` (400k) is flagged in the result and the summary (consider a split by file); the worker is told to read ranges and keep replies short (the smallest-change line is Neon-only, above). A flag, never a cap.
- `notes_file` (owner 2026-11-29): the slice's notes file `runs/<run>/cache/<slice>/notes.md`, outside every worktree, kept across turns and attempts of the run, removed at run end. The writer reads it first and adds short notes (file:line ranges read, findings, what was tried). The tree guard (Claude), the bwrap jail (agy) and `sandbox_workspace_write.writable_roots` (Codex) let the writer write it; it is never in the diff. Measured on 9 Claude subagent transcripts (181 turns): Read results are about 6.8% of input, repeat reads of one path about 4.9%, so the notes file trims at most about 5%; the cost is turns times per-turn context. Each Claude call records `turns` (num_turns) in report.json calls, to measure the real split.
- on quality attempt 2 or 3: "State a different hypothesis in one paragraph before editing. Do not repeat the previous patch."
Do not add that sentence for a quota substitution. The model did not fail. It was unreachable.

Preferred model by quality attempt (owner 2026-11-20: Neon replaces Opus in the worker cells):

| tag or lane | attempt 1 | attempt 2 | attempt 3 |
|---|---|---|---|
| edit, or lane trivial or scoped | opus medium (high for a large task) | neon high | sol high |
| refactor, or lane hard | neon high or sol high, whichever has the lower weekly allowance use (no Gemini or Codex reading: neon) | the other one | fable medium |
| ui, or bulk mechanical | neon high | sol high | opus high |
| debug | neon high, CARBON_SEAT carbon high if HAS_CARBON | sol high | opus high |
| research | neon medium | sol medium | fable medium |
| long_job | fable medium | fable high, but split the slice first | astra high |

Edit row (owner 2026-11-30, RES-36, final tiering): the first writer is picked by the expected diff size before the attempt (route.py `estimate_diff_lines`, no model call: goal length, files_owned, `line N` references, small-edit and big-change words, owned files that do not exist yet; a plan size sketch `expected_diff_lines` or an earlier attempt's real size gives high confidence, and the larger value wins). Tiers (`SONNET_MAX_LINES` 30, `OPUS_HIGH_MIN_LINES` 100): under 30 lines Sonnet high (29 Sonnet, 30 Opus); 30 to 100 Opus 5.5 (`claude-opus-5-5`) medium (100 medium, 101 high); over 100 Opus high. An unknown or low-confidence estimate is the 30-100 tier, never Sonnet. The first writer gets one attempt at a slice: after any failure of it (judge rejection, tests, unverified, empty diff, write outside files_owned, worker error, Claude cap stop) the next attempt is Neon, and that move is a fallback (owner 2026-11-30, 1.0.250): with the fallback gate closed the slice stops as `needs_fallback_approval` (reason `opus_once`, exit 5) until the owner clicks Approve on the Fallback ask or types allow-fallback; with the gate open the substitution `opus_once` notes "Fallback approved by the owner". Neither Opus nor Sonnet is a candidate or stand-in for that slice again; then Sol. A slice Sonnet or Opus failed in an earlier run (`tried.jsonl`, `sonnet_failed.json`) starts on Neon, then Sol. An earlier run's row is the same slice when the goal text, or its first line match, or (a rewritten brief) the slice id and the set of `files_owned` match within 24 hours, so a rewritten brief keeps its `opus_once` hold (bug 20261202-065503). A run that stopped on `brief_defect` does not count: its stop writes a `brief_defect` marker row to `tried.jsonl` and drops that run's `sonnet_failed.json` rows, so a rerun with the fixed brief starts on the first writer with no `opus_once` hold (bug 20261202-062559). Before any worker, the brief check also refuses (no model call) a `module.name` reference whose module is an existing file no slice of the plan owns and whose text has no `name` (`route_run.missing_symbols`). Our caps are not the writer's failure (bug 20261202-063816): the first no-edit stop of Opus or Sonnet, and the first stop at the turn cap (`WORKER_MAX_TURNS` 25) that left a diff, each get one retry on the same model (the turn-cap retry is not tested or judged and continues the diff in the warm tree); their `tried.jsonl` rows carry `cap_stop` and a later run's `opus_once` skips them. A second stop counts. With slices of the run still to run, a slice's worker calls may use only an equal share of the Claude cap left when it began (`slices_left`; its first call always runs), so its retries cannot starve a sibling; a share stop is a `budget_stop` of that slice and the next slice still runs. Every slice logs `estimate_lines`, `estimate_confidence`, `estimate_basis`, `size_tier`, `routed_row`, `routed_model`/`routed_effort` (edit row), `attempt_lines` [{attempt, model, actual_lines}] and `actual_lines` (added + deleted lines of the harness diff, headers not counted) in report.json, and the attempt events in route_log.jsonl carry the estimate and actual_lines. `./hx route estimates [RUNS_DIR]` (read-only) prints estimate vs first-attempt actual, mean absolute error, within-2x, the Sonnet gate's precision and recall, the tier confusion and the bias; old reports without the fields are skipped. The cost of Opus medium as a writer is not measured yet.

Token pause (owner 2026-11-30, RES-36 item 15): an attempt whose worker tokens (cap units: cache reads at 0.1) reach `route.attempt_token_pause` (default ATTEMPT_TOKEN_PAUSE 300000; env HX_ATTEMPT_TOKEN_PAUSE wins; 0 is off) pauses the run instead of going on; at `route.attempt_token_warn` (0.8) of it a `route: WARN token use` line and a route_log `token_pause` kind warn are written. A Claude worker is watched in its stream: at the limit its process group is frozen (SIGSTOP) while the owner decides, and on approve it continues (SIGCONT) as the same process, so its conversation, files and worktree are intact; the frozen time counts toward neither the call timeout nor the idle watchdog. Codex and agy report tokens only when the call ends, so they pause at that turn boundary, after the worker call and before the test and the judge. The pause writes `runs/<run>/pause.json` (status paused: slice, attempt, phase, model, effort, tokens, threshold, elapsed, files and diff lines so far, previous defects, diff file and test frame, size tier and estimate, worktree, pid) and the report status `paused`, prints the prompt, and waits in the same process for `./hx route approve RUN [--threshold N]` or `./hx route decline RUN` (pause-decision.json); no answer within `route.pause_wait_hours` (6) is a decline. Approve: the run goes on; the slice's limit is N, or the tokens so far plus one more pause allowance. Decline: the slice ends `declined` (tried.jsonl records it), no later slice runs, the run status is `declined` (exit 10), and the worktrees are removed at run end as for any other stop; the attempt's diff stays in the run dir. CLAUDE_CAP stays the hard per-run Claude ceiling. The run's Claude cap (`route.claude_cap`, CLAUDE_CAP 300000) counts this run's Claude worker and planner tokens plus `others`, the Claude tokens of other route runs of the project that run at the same time (`claude_runs.json`). Without the pause, reaching it ends the run as `budget_stop` (exit 8; an in-call stop keeps its diff, never tested, judged or applied). With the pause on, the cap asks the owner the same way (bug 20261202-064431: the cap equals the default pause, so it stopped the run first): before a Claude call, or in the call with the worker frozen; approve raises the run cap (`--threshold N`: the new cap; else one more pause allowance), decline ends the run as `budget_stop`.

long_job attempt 2 does not run until the conductor has split the slice. If fable is over cap or anthropic is exhausted, long_job attempt 1 starts on sol high, then neon high. Attempt 3 stays astra high, or sol high if Astra is unavailable.

needs_split (any row): after two failed attempts in a row that each wrote more than 150 lines and more than 3 times the slice's size estimate, the run stops (one big failed attempt is often nearly done and is retried with its failure) with a `needs_split` refusal so the conductor splits the slice (disjoint files) or narrows files_owned. It fires only on a medium or high confidence estimate (a plan size field, an earlier attempt's real size, a long specific goal); a low-confidence heuristic never stops the run, which then gets its normal three attempts. Each owned file that does not exist yet counts 200 lines in the estimate.

Token estimate (estimate_over_cap): a no-LLM estimator runs before a slice. If its weighted estimate (cache reads count 0.1) passes the remaining Claude cap, and OpenAI is on and up, the attempt table starts on Sol with no Fallback prompt and no needs_fallback_approval; attempts 2 and 3 are the row's non-Claude cells, padded with Sol. The route is logged with the estimate and the reason estimate_over_cap. If OpenAI is off or down the table runs as written. Every other fallback still needs the owner's click.

Gemini week line (owner 2026-12-01): when Gemini's weekly allowance use exceeds the spend guard's weekly line (`spend.week_percent`, 90%), Neon writes are paused with Neon cells dropped from the row and the remaining row cells run in table order padded with Sol — a table choice with no Fallback prompt and no global latch (`tripped.json`).

Worker return:
{"slice_id":string,"hypothesis":string,"files_changed":[string],"notes":string}
The harness computes the diff. Do not trust the model's file list over the real diff.

### Judge
Runs after the author finishes, when tests passed or when there is no test command. Never edits, never spawns, never reruns the task. Does not use gemini_free or Luna.
Input is only the slice contract, the unified diff, and the test frame. When the attempt's diff was saved (runs/<id>/<id>-sN-K.diff), the payload carries `diff_file` {path, sha1, files, bytes} instead of the diff text (owner 2026-11-29): the judge runs in its own directory `state/route/judge/<sha16>/` that holds only `change.diff`, a copy checked against sha1, with read tools only (Claude Read,Grep,Glob; agy read-only settings; Codex read-only). A hash mismatch or copy error sends the diff inline, as before. The free fault gate keeps the diff inline (its evidence check needs the text).
{"verdict":"pass|fail","defects":[string]}
A fail fails the slice even if tests are green. Every defect quotes its contract line (`quote`); a missing quote or a quote not in the contract marks the defect judge-wrong (moved to nits, never fails the attempt), and all judge-wrong defects give `unverified`.
The author's paid lab is banned. Sol and Astra are the same lab. gemini_free is not a lab. Paid gemini is.

Default:
- author anthropic → sol medium, then neon high
- author openai → opus medium, then neon high
- author gemini → opus medium, then sol medium

If the slice tag is refactor or the lane is frontier, and the author is anthropic, the first judge is astra medium instead of sol medium. If Astra is unavailable, use sol medium. The second seat stays neon high.

If both foreign paid labs are exhausted, set review to unverified. Do not call the author's lab. A pass from the author's lab does not count. A failed judge call is unverified, not a pass. Last resort (bug 20261216-091941, owner: "allow fabel as the last resort judge when the other two are down, but the owner has to explicity approve the fallback"): when every judge in the chain is unavailable, Fable medium (route.py `LAST_RESORT_JUDGE`) judges only while the owner's Fallback approval is open (AskUserQuestion header 'Fallback' or the owner's allow-fallback; never the model). The report then shows `review pass (same-lab: fable)` and a `judge: fable as last resort, owner-approved` line: never a cross-lab pass. Without approval the review stays unverified and the report shows `JUDGE FALLBACK HELD`; ask the owner, and the next judge call after approval uses Fable.

## Failure protocol

Quality attempts are 1, then 2, then 3, from the table. Each quality retry gets the contract, the diff (by path: previous.diff_file), the test frame, and the judge defects.

Judge handoff (owner 2026-11-30, fix 3, 1.0.249; replaces the 1.0.248 fail-fast and `route.judge_retries`): a judge rejection never stops a slice while the table has an attempt left. The next attempt goes to the next cell of the table (the next model in the chain) with the judge's defects, where, to_pass and a diff excerpt in `previous.rejection`; the ledger records a `judge_handoff` substitution and the slice row counts `judge_rejects`. The size tier picks the first attempt only. A judge `brief` line (rubric B below) is the exception: another model cannot fix a brief, so the slice stops as `brief_defect`. With the Fallback gate closed (no owner approval) every attempt stays on cell 1, so on rows other than edit the handoff retries the same model with the reasons.

Defects that never block (owner 2026-11-30, fixes 10 and 11; judge prompt and `route.nonblocking_defect`): a cut-off, elided, truncated or incomplete test log is never a fail reason (exit 0 means passed; no result line means judge the diff alone), and a ceremony line (how the worker reports or replies: report in N lines, name functions with line numbers) is never checked against the diff. The prompt says both; the engine also moves such a defect to the nits, and a fail with only such defects is a pass. A defect that faults a negative test (rejection, refusal, bad request) for sending a missing, malformed or hand-made envelope, payload or token is never blocking either: such a test sends it on purpose (bug 20261202-070751). An attempt stopped by our no-edit or turn cap and retried on the same model is charged to the run Claude cap only, not to the slice's share; files the worker reads that the contract did not name raise its no-edit limit (one turn per 350 lines, under WORKER_MAX_TURNS - 3). Only an edit of a file inside the worktree counts as an edit for the no-edit stop: a Write or Edit of the worker's cache `notes.md` does not (bug 20261202-074747), and a denied write names its tool and path in the log.

### Sol on Sonnet audit (fix 1)

Source: every report.json under `*/.claude/harness/state/route/runs` since 2026-11-23 (test copies left out). Sol judged 136 Sonnet attempts: 105 failed (77%), 31 passed. Fails by diff size: 150+ lines 81 (75 of them name a goal or contract defect), 30-149 lines 16, under 30 lines 2, unknown 6. Clear non-code fails: 6 of 105 (6%): ceremony 4, cut-off log 1, impossible brief 1 (keyword search, not hand-graded; the 25% estimate was not reproduced). Sol also counted hardening the contract does not name as goal defects (a non-breaking-space split, a BaseException escape, a 300-char key collision, a comment split over two lines). Two rubric tweaks in the judge prompt follow:

- Rubric A: every defect quotes its contract line (`quote`); a quote not in the contract marks the defect judge-wrong (moved to nits, never fails the attempt), and all judge-wrong gives `unverified`. An input, error class or case the contract does not name is a nit, not a defect.
- Rubric B: a contract line no diff can meet as written goes under `"brief":[string]`, not under defects; the judge judges the rest. A brief line stops the slice as `brief_defect` (the conductor fixes the brief and reruns on the same model). A brief line must quote a contract line verbatim in double quotes, and must not be a conflict the judge resolved itself (it names the line that governs); otherwise it is only a nit and the slice goes on with the real defects (1.0.292, bug 20261202-075514).
- A `files_owned` entry ending in `/` owns every path under it (1.0.294, bug 20261202-122615-HausSight).

Self-check (RES-36 token fix 1, `route.self_check`, default true since owner 2026-12-01): runs after the tests and the no-model `missing_test` gate, and before the paid judge. The free lane (flash_lite) checks the whole diff (up to 120000 characters; `cut` marks a longer one) against every goal and acceptance line. It is also given `names_not_in_diff`: backticked test names from the contract that occur in no diff line, each reported unmet unless the contract says the name already exists. It is also given `absent_after_change`: code-like targets of the contract's removal clauses (`contract_gate.removal_targets`: 'remove X', 'X is removed', 'no X remains', 'nothing references X', and the literal alternatives of a negative acceptance grep `! grep -nE 'a|b' f`) that `git grep` finds in none of the slice's files after the change; an unmet line that names only such targets is dropped, since the removal is already true (bug 20261202-035140). It is also given `not_in_slice_files`: subjects of 'every/each/all/any X' clauses (`contract_gate.quantified_targets`: URL-like paths such as `/artifacts/file`, hyphenated words such as `path-traversal`, matched loosely as `path[-_ ]?traversal`, and code-like tokens) that are in none of the slice files after the change and in no removed diff line; an unmet line naming only such subjects is dropped, since the clause is vacuously met (a sibling sub-slice's file has them; bug 20261202-042645). These `git grep` probes write no `test-N.log`. An unmet line fails the attempt with `self-check:` defects and no judge call (no Sonnet ban), and the owner is notified (refusal `by=self_check`); a down lane skips it with a note. The attempt record's `self_check` is `off`, `pass`, `fail` or `skipped: <note>`. When the paid judge runs after self-check, every defect quotes its contract line; a quote not in the contract marks the defect judge-wrong, and all judge-wrong gives `unverified`.

No-edit stop (owner 2026-12-01, `route.no_edit_turns`, default 12, 0 = off): a Claude worker that has made no file edit after that many turns is stopped; the attempt is NO_CHANGE with the note `stopped after N turns with no edit`, and the next attempt row runs. The first such stop of Opus or Sonnet in a slice is not a failure (no `opus_once`, no Sonnet ban): the next attempt reruns the same model once with no no-edit limit and a note to edit early; a second stop counts as a failure (bug 20261202-042645). `WORKER_MAX_TURNS` stays 25.

Partial diff (owner 2026-12-01): when the Claude token cap stops a worker during its call, the diff it left is saved as the attempt diff and named in the run summary (`PARTIAL DIFF KEPT: <path> ...`). It is never tested, judged or applied: review it, then `git apply <path>` or discard it.

After attempt 3 fails, do not start attempt 4. The conductor either splits the slice into two smaller slices with disjoint files and sends each to attempt 1, or recalls the planner because the plan is wrong.

Three failed quality attempts on a slice that cannot be split end the task. Report the plan, the models, the substitutions, and the defects. Do not continue silently.

Same-lab higher effort is only the long_job row, and only after a split. A second quality failure of a Claude author moves to Sol, not to Astra, except long_job attempt 3. Never "Fable medium failed twice, call Fable high" except that row. Never "Sol failed, call Astra" except the planner seat and long_job attempt 3.

Quota substitutions do not increment the attempt.

## Loop

1. Router, walking its chain.
2. If needs_plan: scout as requested, planner once, validate the plan.
3. Conductor starts ready slices, up to 4, files disjoint.
4. Shell runs tests. Triage walks its chain.
5. Judge walks the foreign chain.
6. Tests pass and judge passes → slice done. Judge unverified and tests pass → done, flagged unverified. A judge rejection hands the slice to the next quality attempt with the reasons (judge_handoff); a judge brief line stops it as brief_defect. Else next quality attempt.
7. When all slices are done, the conductor writes a short merge note on its chain. It does not call Fable or Astra to re-review.
8. Session report: model per call, quota substitutions, tokens per provider, Astra calls, Luna calls, gemini_free requests used today, Fable share, attempts, judge verdicts.

## Replace the old schema

- Main, resident Fable medium → Planner (Fable medium, once) plus Conductor (Opus medium, resident).
- Worker, always Opus → the attempt table. Sol is the OpenAI implementer. Astra is only long_job attempt 3.
- Explorer, Haiku for everything → Scout-search (tools, then free Flash-Lite, then Haiku, then Luna) and Scout-map (Sonnet, Neon, Sol).
- Tester, Haiku judges → shell, plus the triage chain, plus a foreign judge. The judge is Sol, or Astra only for a frontier or refactor slice authored by Claude.
- Unstuck, Fable high after two Main failures → delete it. The attempt table is the only escalation.

## Done when

- A trivial request never calls Fable or Astra.
- A trivial or scoped edit starts on the size tier's first writer (Edit row above): Sonnet high under 30 expected lines, Opus medium for 30 to 100 lines or an unknown or low-confidence estimate, Opus high over 100; then Neon, and its OpenAI attempt is Sol, not Astra. Sonnet writes only as that small-tier first writer (or an owner pick), with one attempt.
- UI and bulk work start on Neon. Their OpenAI attempt is Sol.
- Router, scout-search, and triage never call Sol or Astra. Their OpenAI model is Luna.
- web_read (`./hx route web`): Firecrawl Local fetches the page (`scrape --public-only`) or Firecrawl Cloud searches (`--search`; Cloud is search-only, never a cloud fetch). Free Flash-Lite reads it, then Haiku. The page is untrusted data. Only the question and the source are secret-scanned. Exit 4 = fetch or search blocked.
- Luna never edits, judges, or plans.
- Astra is called only as the planner fallback and as long_job attempt 3, plus the frontier judge when Claude wrote a refactor or frontier slice.
- Astra unavailable does not exhaust openai, and Sol still runs.
- A search under 80 clear lines makes no model call.
- A model search call hits gemini_free first, and never Neon.
- A secret-looking path never hits gemini_free.
- Exhausting gemini_free does not exhaust paid gemini.
- A quota error walks the other labs and does not increment the attempt.
- No paid agent chain misses a paid lab, except the judge, whose chain excludes the author's lab on purpose.
- A quality retry after a Claude failure calls Sol, not a higher Claude effort, except long_job after a split.
  - (History: since RES-36, no table cell names Sonnet, but the edit row's small size tier makes Sonnet high the first writer under 30 expected lines; when it fails, the first-writer rule in the Edit row section sends the slice to Neon, not Opus, so the Opus hand-off below covers only old runs; `sonnet_failed.json` is still written and read so a slice Sonnet failed starts on Neon.) Owner 2026-11-29 overrides this for Sonnet: "Sonnet gets one attempt at a slice. If that attempt fails review, do not retry Sonnet — hand the slice to Opus 5.5 as the writer." A Sonnet failure (review, tests, unverified, empty diff, write outside files_owned) bans Sonnet for the slice, in later runs too (`state/route/sonnet_failed.json`); Opus high writes next, also with the fallback gate closed, with no Fallback prompt. A provider error does not ban Sonnet.
  - Cross-run memory (owner 2026-11-29, built in 1.0.239): every failed attempt (review fail, test fail, unverified, empty diff, write outside files_owned, worker error) appends one line to `state/route/tried.jsonl`: run, slice, attempt, writer, one-line approach, judge, one-line reason, and the diff path (never the diff text). It is keyed like `sonnet_failed.json` (full goal text or first line). A later run of the same slice gets the newest 6 lines of earlier runs in the worker payload as `tried`, with `tried_rule`: do not repeat these approaches. Attempts of the same run are carried by `previous` instead. The file keeps the newest 1000 lines. The planner and brief check do not read it yet.
- Two workers never share a file.
- A write outside files_owned fails the attempt.
- Fable over 15% starts that call at its fallback.
- With anthropic exhausted, a scoped slice still runs, on Sol then Neon.
- With only one paid provider up, the slice can finish unverified. It cannot self-judge.
- A dry-run fixture, no network, walks one scoped slice, one Neon ui slice, one quota skip, one Astra-unavailable downgrade to Sol, one free-bucket skip, and one failed slice through the table using a fake client.

Implement against the current code. Do not widen the design.

## Refusal notice

Owner rule 2026-11-29 (docs/STANDING.md): before anything is refused or rejected (a judge or reviewer fail, a brief_defect, a guard refusal, or the conductor discarding an attempt), the owner is notified first with a firm, specific reason: the exact defect, the file and line or test it concerns, and what would make it pass. No vague reasons. A judge fail whose defects name no file:line or test and no fix needed is not a valid fail.

Mechanism (owner choice 2026-11-30, built in 1.0.238):
- Every refusal is one record `{kind, slice, attempt, defect, where, to_pass}` in `runs/<run>/refusals.jsonl` and a live `route: REFUSAL ...` line: judge fail, `missing_test` gate fail (`by=gate`), test fail (where = the test command and first failing frame), write outside files_owned, brief_defect, a failed slice.
- The judge answers each defect as `{"defect", "where", "to_pass", "quote"}`; `where` must be a file:line or a test, and `quote` quotes its contract line. A fail with a missing `defect`/`where`/`to_pass` field gets one re-ask on the same judge; still vague, the attempt is unverified ("judge vague") and never counts as a fail. A missing `quote` or a quote not in the contract marks the defect judge-wrong (moved to nits, never fails the attempt), and if all defects are judge-wrong the verdict is `unverified` (never a fail).
- A per-attempt fail is a notice only. A final refusal (a slice that failed all attempts, a brief_defect, an intake guard refusal) holds the run: status `refusal_hold`, exit 9, with the REFUSAL lines in the summary. The conductor relays them verbatim and waits for the owner before any split, discard or replan.
- The conductor discards an attempt only with `./hx route discard <run> --defect "..." --where FILE:LINE|test --to-pass "..."`; it refuses a missing or vague field.

## Run log and partial reports

The append-only `.claude/harness/state/route/route_log.jsonl` records `run_start`, `attempt`, `run_end` and `applied` events (1.0.240) and is used to count attempts per brief. `report.json` is written atomically after every attempt as a partial report with status `running`, so cut-off runs still leave a record. After applying a `final.patch` by hand, run `./hx route applied RUN_ID` to record the `applied` event.

`./hx route learn collect [--glob PATTERN] [--out FILE]` (1.0.241) merges every project's `route_log.jsonl` and `tried.jsonl`, read-only, into one de-duplicated `outcomes.jsonl` for local training (docs/LEARNING.md). No LLM calls.

## Per-run pick

One-shot per-step overrides (1.0.242) live in `.claude/harness/state/route/next_pick.json` and apply to the next run only. The next `./hx route run` reads and deletes the file before any model call (even if that run fails or holds); an already-live run ignores it, and a pick older than 60 minutes is deleted unused and noted as `expired`. A pick is never a default and is never written to `config.json`, `ROUTING.md`, agent files, `sonnet_failed.json`, or `fallback_approval.json`.

- **Strict on-table rule**: a picked step is on-table only when its model matches the table model for that exact step and only the effort (`low`, `medium`, `high`) changes (`fable` for the planner, `WORKER_TABLE[row][attempt-1]` for a worker, and the first candidate of `judge_candidates(author lab)` for the judge). Every other model is off-table. Option lists come from the table only (never `gemini_free`/flash-lite); router, scout, triage, brief check, and fault steps cannot be picked.
- **Typed `fallback` for off-table**: any off-table step requires typing the exact phrase `fallback` in the same request (enforced on write and again when the run consumes the file; an off-table file without it is dropped whole and noted). That phrase approves only that pick for that one run and never calls `allow_fallback` or opens `fallback_ok` for other steps.
- **Estimator and `claude_cap` win**: when `estimate_over_cap` reroutes a slice, an Anthropic worker pick is dropped (`estimate_over_cap`). A pick never bypasses `claude_cap`, an off provider, the Fable cap, or quota; a blocked pick falls through to the unchanged table candidates with no Fallback ask.
- **Drop rules**: each dropped step is recorded as `pick_dropped` (and reported in `report.json` `picks`): `estimate_over_cap`, worker pick `row` not matching the slice's `row_for(tag, lane)` (a worker pick for attempt N applies only to literal attempt N across matching slices in that run), a Sonnet pick while the Sonnet ban is on, a judge pick whose provider matches the author's provider (cross-lab judge stays), or an off-table file missing typed `fallback`.
- **Owner-only and commands**: only the owner sets or clears a pick, in the console Route view (never the model; the PreToolUse guard denies `hx route pick set|clear`, `route_run.py pick set|clear`, and any Bash/Write/Edit that names `next_pick.json`). `./hx route pick options|show` stays allowed for read-only inspection.

## Check diagnostics, retry budget, events and steering

- **`--check CMD`**: `./hx route run "<slice contract>" --test "CMD" --check "CMD"` runs a diagnostics command (a linter or type checker) beside the test.
- **`route.check_cmd`**: config key with the same meaning as `--check`; the flag wins over the config key, and unset = off. The check runs through the same runner as `--test`: once per slice as a cached baseline before the first worker call, and after each attempt's diff before the test. The normalized new/fixed delta against the baseline is information for the judge under `diagnostics`, never a gate. A baseline exit of 126 or 127 (command not executable or not found) turns diagnostics off for the run with a note.
- **`route.retry_budget`**: config key, default 6 per model per run. A `rate` failure gets up to 3 reruns and a `transient` failure 2 reruns, both drawn from that budget. When the budget is spent, today's path applies; no code path picks another model.
- **`<run dir>/events.jsonl`**: one JSON object per line with `v`, `seq`, `ts`, `run`, `type`. Types: `start`, `attempt`, `steer`, `diag`, `test`, `judge`, `retry`, `error`, `done`. Metadata only (no prompts, diffs or file text); every string is cut to 500 chars. `route_log.jsonl` is unchanged.
- **Owner-only `./hx route steer RUN "text"`**: queues a steering note in `<run dir>/steer.jsonl`, at most 5 pending entries; a 6th is refused with exit 2. It is refused when the run dir is missing or `report.json` is final. A note is picked up at the start of the next worker attempt of a slice and stays in force for the rest of that slice. It never widens `files_owned` or removes a contract-named test. The queue is cleared by `./hx route discard` and at the end of the run. Agents may not run `./hx route steer` or write `steer.jsonl`.
