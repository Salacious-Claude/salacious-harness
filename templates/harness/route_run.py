#!/usr/bin/env python3
"""Multi-model routing, stage 2: the provider runners (claude -p, codex exec, agy -p; gemini -p for the free bucket) behind the client
interface of route.py, worktree jobs with a harness-computed diff, the shell test runner, the health file and
the headless driver. Spec: .claude/harness/ROUTING.md. Tests: python3 route_run.py --self-test

  ./hx route run "<request>" [--test "CMD"] [--root DIR] [--apply]   router, planner, slices, tests, judge, merge note
  ./hx route run "<request>" --plan FILE --slice ID [...]          one slice of an existing plan: no router, no planner
  ./hx route run "<request>" --plan FILE [...]                     every slice of an existing plan, in order: no router, no planner
  ./hx route status                                     providers, limits, free-bucket use, last run
  ./hx route applied RUN_ID                             record a manually applied final.patch in report.json and route_log.jsonl
  ./hx route pick options [--row ROW] | show | set | clear  inspect or set a one-shot next-run model pick
  ./hx route scout "<query>" PATTERN                    Scout-search: git grep first, a model only when needed
  ./hx route estimates [RUNS_DIR]                       read-only: expected vs actual diff lines per slice (size tiers)
  ./hx route approve RUN [--threshold N] | decline RUN  answer a run paused at the per-attempt token pause

Limits of this stage: slices run one after another (the spec allows 4 at once); a slice that fails three
attempts or needs a split is reported, not split; the Gemini CLI takes no effort setting; a worktree holds no
ignored directories, so a test command that needs them fails there."""
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback

import route
import route_opinion
from route import FREE, PAID, ProviderError

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
A, O, G = PAID
MODELS_DOWN_TTL = 6 * 3600     # an empty model bucket names no reset: try it again after this long
READ_TOOLS, EDIT_TOOLS = 'Read,Grep,Glob', 'Read,Grep,Glob,Edit,Write'
# Run 1 of 2026-11-20 spent 237k to 410k tokens per worker attempt on retries that could never land: a writer
# gets a turn cap, and the tree guard ends the call at its first denied write.
WORKER_MAX_TURNS = 25
TREE_GUARD = r'''
import json, os, sys
root = os.path.realpath(sys.argv[1])
roots = [os.path.realpath(a) for a in sys.argv[1:]]
try:
    p = json.load(sys.stdin)
    i = p.get('tool_input') or {}
    path = i.get('file_path') or i.get('notebook_path') or ''
    real = os.path.realpath(os.path.join(p.get('cwd') or root, path))
    ok = bool(path) and any(real == r or real.startswith(r + os.sep) for r in roots)
except Exception:
    ok = False
if not ok:
    print(json.dumps({'continue': False, 'stopReason': 'write outside the worktree ' + root,
                      'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                      'permissionDecisionReason': 'write outside the worktree ' + root}}))
'''


def tree_guard(root, *extra):
    """Shell command of the PreToolUse hook that keeps a bypass-mode writer inside root (and the extra
    directories: the slice's notes dir, owner 2026-11-29)."""
    import shlex
    return 'python3 -I -c %s %s' % (shlex.quote(TREE_GUARD), ' '.join(
        shlex.quote(os.path.realpath(d)) for d in (root,) + tuple(extra)))
AGY_PROMPT_MAX = 120000        # bytes; Linux refuses one argument over 131072 bytes (MAX_ARG_STRLEN)
AGY_READ_SETTINGS = json.dumps({'permissions': {'allow': [
    'command(%s)' % c for c in ('grep', 'rg', 'ls', 'cat', 'head', 'wc')]}})


def agy_jail(bwrap, cwd, home=None, extra=()):
    """bwrap argv that keeps an agy writer's writes in cwd: / read-only, its own /tmp, agy's state dirs and the
    network kept (it calls its API). Measured on agy 1.5.13: login, shell, git status work; a write outside fails.
    Empty when bwrap is missing: the caller keeps the read-only allow list."""
    if not bwrap:
        return []
    home = home or os.path.expanduser('~')
    argv = [bwrap, '--ro-bind', '/', '/', '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp']
    for d in [cwd] + list(extra) + [os.path.join(home, d) for d in ('.gemini', '.cache/antigravity', '.config/antigravity')]:
        if os.path.isdir(d):
            argv += ['--bind', d, d]
    return argv + ['--share-net', '--die-with-parent', '--chdir', cwd]


def agy_denied(cid, home=None):
    """The commands agy refused in conversation cid. Its JSON answer names only the tool ("Bash"); its transcript
    has the error text (measured on agy 1.5.13: "user denied permission to run command:\n<command>")."""
    path = os.path.join(home or os.path.expanduser('~'), '.gemini', 'antigravity-cli', 'brain', str(cid or ''),
                        '.system_generated', 'logs', 'transcript.jsonl')
    if not cid or not os.path.isfile(path):
        return []
    found = []
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                if 'denied permission' not in line:
                    continue
                try:
                    err = str(json.loads(line).get('error') or '')
                except ValueError:
                    continue
                cmd = err.partition('run command:\n')[2].split('\n')[0].strip()
                if cmd and cmd not in found:
                    found.append(cmd[:160])
    except OSError:
        return []
    return found


def agy_stall(cwd, since, now=None, home=None):
    """'' or what agy's own transcript says about a call in cwd that went silent: conversation id, step count,
    last step and how long it has been silent. Bug 1.0.127: a neon worker gave no output
    for 600 s and the report could not say why; agy writes nothing to stdout or stderr before its JSON answer, and
    its transcript showed the last step (an agy system reminder) at 03:31:19, then no model reply."""
    brain = os.path.join(home or os.path.expanduser('~'), '.gemini', 'antigravity-cli', 'brain')
    best = None
    try:
        names = os.listdir(brain)
    except OSError:
        return ''
    for cid in names:
        path = os.path.join(brain, cid, '.system_generated', 'logs', 'transcript.jsonl')
        try:
            mtime = os.stat(path).st_mtime
            if mtime < since - 5:
                continue
            with open(path, encoding='utf-8', errors='replace') as f:
                text = f.read()
        except OSError:
            continue
        if cwd in text and (best is None or mtime > best[0]):
            best = (mtime, cid, text)
    if not best:
        return 'agy wrote no transcript for this call since %s (it never reached the model)' % time.strftime(
            '%H:%M:%S', time.localtime(since))
    mtime, cid, text = best
    steps = []
    for line in text.splitlines():
        try:
            steps.append(json.loads(line))
        except ValueError:
            continue
    last = steps[-1] if steps else {}
    # bug 1.0.129: step 22 was a 52603-token model reply (a whole-file rewrite) that agy
    # logged as status ERROR "stream reading error: unexpected EOF", then agy hung; the report showed 0 tokens
    tokens_in = sum((s.get('input_tokens') or 0) + (s.get('cache_read_tokens') or 0) for s in steps)
    tokens_out = sum(s.get('output_tokens') or 0 for s in steps)
    # a bug (1.0.203): a MODEL GENERIC step with status ERROR is a tool result (read_file of
    # a missing file): agy hands it to the model, which goes on (113 of 126 on disk did). Never a provider failure.
    tool_errs = [s for s in steps if s.get('status') == 'ERROR' and _agy_tool_step(s)]
    failed = [s for s in steps if (s.get('status') == 'ERROR' or s.get('type') == 'ERROR_MESSAGE')
              and not _agy_tool_step(s)]
    text ='agy conversation %s: %d steps, last step %s %s %s at %s, silent %d s after it' % (
        cid, len(steps), last.get('step_index', '?'), last.get('source', '?'), last.get('type', '?'),
        time.strftime('%H:%M:%S', time.localtime(mtime)), (now or time.time()) - mtime)
    if failed:
        bad = failed[-1]
        text += ('; step %s %s failed: %s (%s output tokens): a provider stream error, not a slow model' % (
            bad.get('step_index', '?'), bad.get('type', '?'), str(bad.get('error') or '?')[:200],
            bad.get('output_tokens') or 0))
    else:
        text += ' (no model reply: a provider-side hang, not a slow model)'
    provider_text = text     # what STREAM_RE may judge: a tool error saying 'unexpected EOF' is no provider error
    pos = {id(s): n for n, s in enumerate(steps)}    # by identity: two equal steps must not share a position
    if tool_errs and (not failed or pos[id(tool_errs[-1])] > pos[id(failed[-1])]):
        bad = tool_errs[-1]
        call = _agy_tool_call(steps, pos[id(bad)], cwd)
        text += '; step %s tool error: %s%s (the worker saw it; not a provider error)' % (
            bad.get('step_index', '?'), str(bad.get('error') or '?')[:200], ' in ' + call if call else '')
    stall = Stall(text, tokens_in, tokens_out)
    stall.provider_text = provider_text
    # bug 1.0.171: step 18 was SYSTEM ERROR_MESSAGE 'API error'; agy wrote nothing more
    # and the route waited the whole 600 s idle window. A failed last step ends the call (see agy_dead).
    # bug 1.0.172: step 17 ERROR_MESSAGE, then steps 18-20 SYSTEM SYSTEM_MESSAGE and
    # silence; the last-step test missed it. Dead too when only SYSTEM steps follow the failed one.
    after = steps[pos[id(failed[-1])] + 1:] if failed else []
    stall.dead = bool(failed) and all(s.get('source') == 'SYSTEM' or s.get('type') == 'SYSTEM_MESSAGE'
                                      for s in after)
    stall.silent = (now or time.time()) - mtime
    stall.mtime = mtime
    return stall


def _agy_tool_step(step):
    return step.get('source') == 'MODEL' and step.get('type') == 'GENERIC'


def _agy_tool_call(steps, i, cwd):
    """'' or 'read_file docs/x.md': the tool call the GENERIC step steps[i] answers. agy logs one GENERIC step per
    call of the PLANNER_RESPONSE before it, in call order."""
    plan = next((j for j in range(i - 1, -1, -1) if steps[j].get('type') == 'PLANNER_RESPONSE'), None)
    if plan is None:
        return ''
    k = sum(1 for s in steps[plan + 1:i + 1] if _agy_tool_step(s)) - 1
    calls = steps[plan].get('tool_calls')
    if not isinstance(calls, list) or not 0 <= k < len(calls) or not isinstance(calls[k], dict):
        return ''
    args = calls[k].get('args') if isinstance(calls[k].get('args'), dict) else {}
    what = next((args[a] for a in ('Path', 'AbsolutePath', 'TargetFile', 'CommandLine') if args.get(a)), '')
    try:
        what = json.loads(what) if isinstance(what, str) else what
    except ValueError:
        pass
    what = str(what or '')
    if cwd and what.startswith(cwd.rstrip('/') + '/'):
        what = what[len(cwd.rstrip('/')) + 1:]
    return ('%s %s' % (calls[k].get('name') or '?', what[:200])).strip()


class Stall(str):
    """agy_stall's text, with the tokens the transcript counted (agy printed no JSON, so nothing else has them)."""

    def __new__(cls, text, tokens_in=0, tokens_out=0):
        self = str.__new__(cls, text)
        self.tokens_in, self.tokens_out = tokens_in, tokens_out
        self.dead, self.silent, self.mtime = False, 0, 0
        return self


AGY_DEAD_GRACE = 30     # seconds a failed last agy step may sit before the call is stopped (agy may still retry)


def agy_progress(cwd, since, home=None):
    """0 or the time agy last wrote a step of the call in cwd. Bug 1.0.246 (oni): a neon worker read
    and planned for 10 min (50 steps, the last 58 s before the stop) without writing a file; the idle watch saw no
    output and no file change and stopped it as silent. A new transcript step is progress too."""
    return getattr(agy_stall(cwd, since, home=home), 'mtime', 0)


def agy_dead(cwd, since, grace=AGY_DEAD_GRACE, home=None, now=None):
    """'' or why an agy call in cwd is dead: its transcript's last step failed (ERROR_MESSAGE or status ERROR)
    and nothing followed it for `grace` seconds."""
    stall = agy_stall(cwd, since, now=now, home=home)
    return str(stall) if getattr(stall, 'dead', False) and stall.silent >= grace else ''


# a dropped model stream: agy logs it in its transcript and then hangs; one rerun on the same model, never a fallback
STREAM_RE = re.compile(r'stream reading error|unexpected EOF', re.I)
# The CLIs' own login failures only: a task about a login page or a credentials table is not one.
AUTH_RE = re.compile(r'not logged in|unauthori[sz]ed|unauthenticated|not authenticated|\b401\b|login required|'
                     r'token (is |has )?expired|please (log|sign) ?in|no credentials|'
                     r'(invalid|missing) api key|no api key (found|provided|set)|api key (is )?(not|in)valid')
SECRET_ENV = re.compile(r'KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL', re.I)
GIT_ID = {'GIT_AUTHOR_NAME': 'harness', 'GIT_AUTHOR_EMAIL': 'harness@localhost',
          'GIT_COMMITTER_NAME': 'harness', 'GIT_COMMITTER_EMAIL': 'harness@localhost', 'GIT_LFS_SKIP_SMUDGE': '1'}

JSON_ONLY = 'Answer with one JSON object and nothing else: '
INSTRUCTIONS = {
    'router': 'You route a request. You see the request and a repository fingerprint; you cannot read the '
              'repository. needs_plan is false only for lane trivial. ' + JSON_ONLY +
              '{"lane":"trivial|scoped|hard|frontier","tag":"edit|refactor|ui|debug|research|long_job",'
              '"needs_plan":bool,"why":"one sentence"}',
    'planner': 'You plan. No code and no file writes. No two slices share a file, every slice has acceptance '
               'checks, at most 8 slices. A test and the code it tests go in the same slice: each slice\'s acceptance '
               'must pass with its own files plus those of the slices it depends on. Every goal names the exact files, ids, '
               'selectors and functions to keep, move, add or remove, where each one goes, and what must not change; '
               'paths are relative to the repository root, and no line names an absolute path or one outside the '
               'repository (no temp directory such as /tmp: a check that needs scratch files makes them inside the test, '
               'for example with Python tempfile); every acceptance line is a command or a check a test can run. '
               'Each slice\'s files_owned lists every file the slice creates or edits, including each file its own invariants, '
               'acceptance or the request name as changed by it. An instruction about the worker\'s reply or report '
               '(report in N lines, list the changed functions with line numbers, return paths) is not a goal or an '
               'acceptance line: leave it out of the slices. If "rejected" is present, fix those errors. ' + JSON_ONLY +
               '{"invariants":[string],"non_goals":[string],"slices":[{"id":"s1","goal":string,'
               '"tag":"edit|refactor|ui|debug|research","files_owned":[string],"acceptance":[string],'
               '"depends_on":[slice_id]}]}',
    'scout_search': 'You are given a query and excerpts found in a repository. Return the paths, symbols and '
                    'excerpts that answer the query. No opinions and no advice.',
    'scout_map': 'Map the part of this repository the question is about in 400 words or fewer: components, '
                 'data flow, owning files, risks. Read only. No implementation.',
    'triage': 'You classify a test log; you do not run anything. Input: the exit code and the test output (the '
              'whole output, or its head and tail with the middle marked as omitted). '
              'status pass with a non-zero exit code is invalid. ' + JSON_ONLY +
              '{"status":"pass|fail|flaky","frame":"first useful lines"}',
    'judge': 'You review one slice. Your input is only the slice contract, the unified diff and the test frame, '
             'whose first line is the exit code of the slice test the harness ran (exit 0: it passed) and whose '
             'second line, "command: ...", is that test command; the test output follows. '
             'When "diff_file" is present, the diff is not pasted here: read the file diff_file.path in the current '
             'directory with your own tools (it is the whole unified diff; sha1 and files are given) before you '
             'judge; never judge a diff you have not read. '
             'When "cited_files" is present, those repository files the contract names (a spec, a doc, a module it builds on) and the repository '
             'modules the diff imports are in the '
             'current directory at their repository paths, as they were before the diff: read the ones the contract '
             'says to follow and check the diff against them. '
             'A frame that starts with "test deferred" means the run test runs after the last slice: judge the '
             'diff against the contract alone and never fail it for a missing or unrun test. '
             'Check every goal and acceptance line against the diff; fail a write outside files_owned, a removed '
             'thing the contract keeps, or a missing part. Each defect names the contract line and the file and hunk. '
             'Do not fail on style or on lines the contract does not ask for. '
             'A defect blocks: a goal or acceptance line the diff does not meet, a write outside files_owned, a '
             'removed kept thing or a bug that breaks what the contract asks for. Everything else is a nit and never '
             'fails the slice: an edge case or hardening the contract does not name, naming, a signature or design '
             'choice the contract does not pin, a pattern that matches the existing code. Put nits under "nits"; '
             'verdict fail needs at least one defect. Each defect is an object: "defect" (what is wrong), "where" '
             '(the file:line or the test it concerns) and "to_pass" (what change would make it pass); a fail '
             'without all three is not a valid fail (owner rule). '
             'A line that tells the worker how to report or reply (report in N lines, name the changed functions '
             'with line numbers, return paths) is not checked against the diff: a diff cannot meet it, so never '
             'fail a slice on it; at most it is a nit (owner 2026-11-30, fix 11). '
             'A test log that is cut off, elided, truncated or incomplete is never a fail reason (owner 2026-11-30, '
             'fix 10): exit 0 in the frame means the test passed; when the frame has no result line, judge the diff '
             'alone. '
             'Each defect quotes the contract words it breaks; an input, error class or case the contract does not '
             'name is a nit, not a defect. '
             'A contract line no diff can meet as written (it contradicts another line, the repository or itself) '
             'goes under "brief" as one string each, not under "defects"; judge the rest of the contract as usual. '
             'You do not edit and you do not rerun the task. ' + JSON_ONLY +
             '{"verdict":"pass|fail","defects":[{"defect":string,"where":string,"to_pass":string}],"nits":[string],'
             '"brief":[string]}',
    'brief_check': 'You check a slice brief before a worker starts; you do not write code. Input: the slice contract '
                   '(goal, files_owned, acceptance), the plan invariants and non_goals, the first lines of each '
                   'owned file ("files"; a missing file is new) and "run_only": files the brief names that exist in '
                   'the repository but are not owned. The worker can edit only files_owned, works in a full checkout '
                   'of the repository, and the harness runs the slice test. Running, reading or importing a file is '
                   'not editing it: an acceptance line that runs an existing command or script outside files_owned is '
                   'fine. Report a problem only when it stops a careful worker from meeting the brief: an acceptance '
                   'line that can only pass by editing a file outside files_owned; a goal or '
                   'acceptance line that contradicts an invariant, a non_goal or another line; a symbol, file or '
                   'behaviour the brief says exists that the owned text shows is absent or different (a file marked '
                   '"truncated" shows only its start: never report something absent from it, only a contradiction '
                   'in the lines shown); a keep, move or '
                   'remove that names no exact target (file, id, selector or function) or no destination; an '
                   'acceptance line no test can check. Each problem names the brief line and the fix. No style advice, no wording '
                   'notes, no guesses about files you were not shown. ' + JSON_ONLY +
                   '{"ok":bool,"problems":[string]}',
    # RES-36 token fix 1: the optional free pre-judge check (route.self_check, default off)
    'self_check': 'You check one slice diff before the review; you do not edit. Input: the slice contract (goal, '
                  'files_owned, acceptance) and the unified diff ("cut": true means it was cut). For each goal clause '
                  'and acceptance line, decide whether the diff clearly meets it. Report a line as unmet only when '
                  'the diff shows it is missing or contradicted: a value, name or message not as the contract states '
                  'it, an error path the contract names that is not handled, a test the contract asks for that does '
                  'not assert the named result, or a missing part. Never report style, naming the contract does not '
                  'pin, or anything in a part of the diff that was cut. Each unmet entry names the contract line and '
                  'the file and hunk. ' + JSON_ONLY + '{"ok":bool,"unmet":[string]}',
    'fault': 'A judge failed one slice attempt. Decide whether the brief or the model is at fault; you do not edit. '
             'Input: the slice contract, the judge defects, the diff (may be cut) and the test frame, whose first line '
             'is the exit code. brief: no correct change inside files_owned can meet the contract (it needs another '
             'file, contradicts itself or the invariants, or asks for something the code cannot have), or the judge '
             'faults the change for following the contract exactly or for a report or reply instruction no diff can meet. model: the contract can be met and the change '
             'misses it (a bug, a missing part, a write the contract forbids). When unsure, answer model. A brief '
             'answer needs evidence: a line copied verbatim from the test frame or the diff that shows the fault; a '
             'claim about a library, an API or the environment that the frame does not show is a guess, so answer '
             'model. ' + JSON_ONLY +
             '{"fault":"brief|model","why":"one sentence naming the contract line",'
             '"evidence":"a line copied verbatim from the test frame or the diff"}',
    'worker': 'You implement one slice in the current directory. Edit only the files in contract.files_owned; '
              'a write outside that set fails the attempt. The harness runs the tests and computes the diff: do not run '
              'tests, builds, git or node yourself, and use paths relative to the current directory. '
              'When "notes_file" is present, it is your notes file for this slice (an absolute path outside the '
              'current directory, kept across your turns and this run\'s later attempts, never part of the diff, '
              'deleted when the run ends): read it first; add short notes there (file:line ranges you read, what you '
              'found, what you tried) so a later turn or attempt need not read the same text again; never copy '
              'whole files into it. '
              'Never read a file over 400 lines whole: find the place with grep -n, then read only line ranges '
              '(sed -n \'A,Bp\'), so each request stays small. '
              'Keep, move or remove exactly what the contract names, to the place it names, and change nothing else. '
              'Change an existing file with small targeted edits; never rewrite a whole existing file, and keep each '
              'reply and each edit small (a very long reply can be cut off by the provider). '
              'No file text is pasted in this prompt: read the owned files fresh from disk with your own tools. '
              'When "previous" is present, its diff_file is the path of the previous attempt\'s diff (read it when '
              'you need it; it is not applied here) and its defects say why that attempt failed. '
              'When "instruction" is present, follow it first. When "carried_over" is present, the current directory '
              'already holds the unfinished change of an earlier attempt of this slice that a provider error cut off: '
              'read those files first, keep what is right, finish the rest, and do not start over. '
              # RES-36 warm worktrees: the retry runs in the previous attempt's tree
              'When "warm_tree" is present, the current directory already holds the previous attempt\'s change '
              '(warm_tree.files): fix it in place where previous.defects or previous.rejection say, keep what they do '
              'not name, and do not start over or re-read files you do not need. '
              # RES-36 rejection forwarding
              'When "previous.rejection" is present, it is the judge\'s rejection of the previous attempt: each defect '
              'with where and to_pass, and a compact excerpt of the rejected diff; fix exactly those defects. '
              # RES-36 token fix 1: Sol rejected 105 of 136 Sonnet attempts from Nov 23; 232 of 255 defects cited an
              # unmet goal or acceptance line, 62 sat in a test file, 52 were an error path or edge case the line
              # named, 30 a value or name not taken literally. Failed diffs were larger (median 219 added lines vs 133).
              'The judge checks every goal and acceptance line literally and fails any line the diff does not meet. '
              'Before you end, go through each goal clause and acceptance line and confirm the diff meets it: use '
              'names, values, URLs, messages and formats exactly as the contract states them (no extra normalizing, '
              'stripping or defaults); handle every error path and edge case the contract names; when the contract '
              'asks for a test, make the test call the function or command the line names and assert that exact '
              'result directly (not only an aggregate or a later effect), and make it fail without your change. '
              'When "size_rule" is present, follow it. End with one JSON '
              'object: {"slice_id":string,"hypothesis":string,"files_changed":[string],'
              '"checklist":[{"line":string,"where":string}],"notes":string}',
    'conductor:contract': 'The request is a trivial one-file change. Write a one-slice contract for it. ' + JSON_ONLY +
                          '{"id":"s1","goal":string,"tag":"edit","files_owned":[string],"acceptance":[string],"depends_on":[]}',
    'conductor:implement': 'Implement this trivial one-file change in the current directory. Edit only the files in '
                           'contract.files_owned. The harness runs the tests and computes the diff.',
    'conductor:merge_note': 'All slices are done. Write a short merge note: what changed, by slice, and anything '
                            'left unverified. Each slice record names its author model, its judge model (judge; '
                            'null = no judge was reached) and its test run (tests: cmd and status). State them as '
                            'the record gives them. Do not review the code again. Each record also names its goal '
                            'and the files its patch changed (files): describe only those changes. Slice ids are '
                            'this run\'s own; the request may name other slices or earlier work (e.g. "made by '
                            's1"); those are not in this run: never credit them to a slice or report them.',
}


SYSTEM_PROMPT = ('You are one agent in an automated pipeline. The request on standard input names your ROLE, its rules '
                 'and the INPUT. Follow them exactly and answer in the format the ROLE asks for.')


# RES-36 warm worktrees: a route run's trees older than this many hours are swept at the next run start even when
# the pid in the name is alive (a reused pid); trees of a dead pid are swept at any age, as before
WARM_SWEEP_HOURS = 12
PAUSE_WAIT_S = 6 * 3600     # RES-36 item 15: a pause with no answer for this long is declined (route.pause_wait_hours)


class SpendPause(Exception):
    """The spend guard is tripped: nothing is launched until the owner releases it."""


def writes(payload):
    return payload.get('agent') == 'worker' or (payload.get('agent') == 'conductor' and payload.get('task') == 'implement')


def reads_diff(payload):
    """A judge given the diff by path (owner 2026-11-29): it gets read tools and a directory holding the diff."""
    return payload.get('agent') == 'judge' and isinstance(payload.get('diff_file'), dict)


# owner 2026-11-30 (1.0.248 check item 2): the smallest-change line is for the Neon worker only; no other model,
# Claude, Sol or any other Gemini model, receives it (in the worker prompt or the size rule)
NEON_SMALLEST = ('Make the smallest change that meets the lines: no refactor, rename, reformatting, extra helper, extra '
                 'test or feature the contract does not ask for.')


def prompt_for(payload, model_id=None):
    agent = payload['agent']
    key = '%s:%s' % (agent, payload['task']) if agent == 'conductor' else agent
    shown = {k: v for k, v in payload.items() if not str(k).startswith('claude_')}   # budget bookkeeping, not input
    text = INSTRUCTIONS[key]
    if agent == 'worker' and model_id == route.MODELS['neon'][1]:
        text = text.replace('When "size_rule" is present', NEON_SMALLEST + ' When "size_rule" is present', 1)
    return 'ROLE: %s\n%s\nINPUT (JSON):\n%s' % (agent, text, json.dumps(shown, default=str))


def retry_after(text):
    """Seconds until the limit resets when the text says "try again in 2 hours 5 minutes" or "try again at
    TIME" (a clock time or a date, as a weekly limit gives), else None. One parser for both tools."""
    return _codex().retry_after(text)


def classify(provider, model_id, text):
    """The ProviderError for a failed call. A model's own bucket (Astra) is not the provider's quota."""
    low, tail = text.lower(), re.sub(r'\s+', ' ', text).strip()[-500:]
    if 'per minute' not in low and re.search(
            r'insufficient_quota|billing|usage limit|limit reached|exhausted your|quota exceeded|daily quota|'
            r'weekly limit|out of (extra )?usage', low):
        if model_id == route.MODELS['astra'][1] and re.search(
                r'limit for [^.]*astra|astra[^.]*limit|for this model|switch to another model', low):
            return ProviderError('model_quota', tail)
        wait = retry_after(text)
        return ProviderError('quota', tail, until=time.time() + wait if wait else None)
    if re.search(r'\b429\b|rate.?limit|too many requests|resource_exhausted|per minute|overloaded|\b529\b', low):
        return ProviderError('quota' if provider == FREE else 'rate', tail)   # a 429 exhausts the free bucket
    if AUTH_RE.search(low):
        return ProviderError('quota', 'unavailable: ' + tail)
    return ProviderError('other', tail)


def _first_json(text):
    try:
        return json.loads(text[text.index('{'):])
    except ValueError:
        return {}


def _claude_stream(out):
    """Inspect Claude CLI output: return (result_or_obj, is_stream, last_error_event)."""
    result = None
    last_error = None
    is_stream = False
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        etype = obj.get('type')
        if etype == 'result':
            result = obj
        elif isinstance(etype, str):
            is_stream = True
            if etype == 'error':
                last_error = obj
    if result is not None:
        return result, is_stream, last_error
    if is_stream:
        return {}, True, last_error
    return _first_json(out), False, None


def _claude_json(out):
    return _claude_stream(out)[0]


def parse(provider, model_id, code, out, err):
    """{'text', 'tokens_in', 'tokens_cached', 'tokens_out'} from a CLI's output, or raises ProviderError.
    tokens_cached is the part of tokens_in read from the prompt cache (0 where the CLI does not report it)."""
    text, tin, tcached, tout, problem, skip_raw = '', 0, 0, 0, '', False
    if provider == A:
        data, is_stream, last_error = _claude_stream(out)
        skip_raw = is_stream
        usage = data.get('usage') or {}
        tin = sum(usage.get(k) or 0 for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
        tcached = usage.get('cache_read_input_tokens') or 0
        tout = usage.get('output_tokens') or 0
        if data.get('num_turns') == 0 and not tin and not tout:
            # no model turn ran (a hook blocked the prompt, a broken runner): not an answer and not the model's
            # fault, so it is never judged or counted as an attempt
            raise ProviderError('runner', 'claude -p ran no turn (0 tokens, exit %d): %s %s' % (
                code, str(data.get('result') or '')[:200], err.strip()[-300:]))
        if data.get('subtype') == 'error_max_turns':      # a failed attempt, not an unreachable provider
            text = 'stopped: turn cap reached. ' + str(data.get('result') or '')
        elif data.get('is_error'):
            problem = str(data.get('result') or '') or (json.dumps(data)[:600] if is_stream else '')
        else:
            text = str(data.get('result') or '')
        if not problem and not text.strip() and is_stream:
            if data:
                problem = json.dumps(data)[:600]
            elif last_error is not None:
                problem = json.dumps(last_error)[:600]
        if data.get('permission_denials'):
            text = 'stopped: a write was denied (%d). %s' % (len(data['permission_denials']), text)
    elif provider == O:
        for line in out.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            item = event.get('item') or {}
            if isinstance(item, dict) and item.get('type') == 'agent_message':
                text = item.get('text') or text
            usage = event.get('usage') if isinstance(event.get('usage'), dict) else {}
            tin += usage.get('input_tokens') or 0
            tcached += usage.get('cached_input_tokens') or 0       # a part of input_tokens
            tout += usage.get('output_tokens') or 0
            if 'error' in str(event.get('type', '')) or 'failed' in str(event.get('type', '')):
                problem += json.dumps(event)[:600] + '\n'
    elif provider == G:        # agy --output-format json
        data = _first_json(out)
        usage = data.get('usage') or {}
        tin = usage.get('input_tokens') or 0
        tout = (usage.get('output_tokens') or 0) + (usage.get('thinking_tokens') or 0)
        if data.get('status', 'SUCCESS') == 'SUCCESS':
            text = str(data.get('response') or '')
            if not text.strip() and data.get('denied_actions'):
                # agy ends the turn when a tool is denied: this model cannot do the task here, the next one may
                cmds = agy_denied(data.get('conversation_id'))
                raise ProviderError('denied', ('denied commands: %s' % '; '.join(cmds) if cmds else
                                               json.dumps(data.get('denied_actions')))[:300])
        else:
            problem = json.dumps(data)[:600]
    else:
        data = _first_json(out)
        text = str(data.get('response') or '')
        for stats in ((data.get('stats') or {}).get('models') or {}).values():
            tokens = stats.get('tokens') or {}
            tin += tokens.get('prompt') or 0
            tout += tokens.get('candidates') or 0
    if (code == 0 or text.startswith('stopped: ')) and not problem and text.strip():
        done = {'text': text, 'tokens_in': tin, 'tokens_cached': tcached, 'tokens_out': tout}
        if provider == A and isinstance(data.get('num_turns'), int):
            done['turns'] = data['num_turns']   # owner 2026-11-29: turns x context is the worker cost; measure it
        return done
    raise classify(provider, model_id, '\n'.join(x for x in (problem, err, '' if (text or skip_raw) else out) if x)
                   or 'exit %d without an answer' % code)


# ---- defaults for the injected pieces ----

class DeadStop(subprocess.TimeoutExpired):
    """The `dead` probe of _run_watched said the command has failed for good (agy logged a failed last step)."""

    def __init__(self, cmd, timeout, why):
        super().__init__(cmd, timeout)
        self.why = why


class IdleStop(subprocess.TimeoutExpired):
    """The command wrote nothing and changed no file in its tree for `idle` seconds."""


def _tree_mtime(top):
    newest = 0.0
    for base, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules', '__pycache__')]
        for name in files:
            try:
                newest = max(newest, os.lstat(os.path.join(base, name)).st_mtime)
            except OSError:
                pass
    return newest


_CLAUDE_USAGE_KEYS = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')
# Owner 2026-11-29 (STANDING "Always"): cache reads count one tenth toward route.claude_cap; the rest in full.
_CLAUDE_CAP_WEIGHTS = {'cache_read_input_tokens': 0.1}


def _claude_cap_tokens(usage):
    """Tokens of one Claude usage record as they count toward the cap: cache reads at 0.1, the rest in full."""
    return int(round(sum((usage.get(k) or 0) * _CLAUDE_CAP_WEIGHTS.get(k, 1) for k in _CLAUDE_USAGE_KEYS)))


def _claude_left(payload):
    left = payload.get('claude_left') if isinstance(payload, dict) else None
    return left if isinstance(left, (int, float)) and not isinstance(left, bool) else None


def _claude_cap(payload):
    cap = payload.get('claude_cap') if isinstance(payload, dict) else None
    return int(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap > 0 else None


def _claude_base(payload):
    base = payload.get('claude_base') if isinstance(payload, dict) else None
    return int(base) if isinstance(base, (int, float)) and not isinstance(base, bool) else None


def _claude_stream_enabled(payload):
    return _claude_left(payload) is not None or _claude_cap(payload) is not None


def _read_fd(f):
    """Read bytes written to `f` so far without moving the shared open-file offset."""
    fd = f.fileno()
    size = os.fstat(fd).st_size
    if not size:
        return ''
    chunks, pos = [], 0
    while pos < size:
        chunk = os.pread(fd, size - pos, pos)
        if not chunk:
            break
        chunks.append(chunk)
        pos += len(chunk)
    return b''.join(chunks).decode('utf-8', 'replace')


def _read_fd_from(f, offset):
    """Read raw bytes appended to `f` starting at `offset` without moving the shared open-file offset."""
    fd = f.fileno()
    size = os.fstat(fd).st_size
    if size <= offset:
        return b''
    chunks, pos = [], offset
    while pos < size:
        chunk = os.pread(fd, size - pos, pos)
        if not chunk:
            break
        chunks.append(chunk)
        pos += len(chunk)
    return b''.join(chunks)


def _claude_stream_accumulate(lines, by_id, anon=0):
    """Update `by_id` (max token total per `message.id`) and `anon` from stream-json lines."""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get('type') != 'assistant':
            continue
        msg = event.get('message')
        if not isinstance(msg, dict):
            continue
        usage = msg.get('usage')
        if not isinstance(usage, dict):
            continue
        tokens = _claude_cap_tokens(usage)
        mid = msg.get('id')
        if mid is None:
            anon += tokens
        elif mid not in by_id or tokens > by_id[mid]:
            by_id[mid] = tokens
    return anon


def _claude_stream_tokens(text):
    """Sum token usage across stream-json `assistant` events, keeping the max total per `message.id`."""
    by_id = {}
    anon = _claude_stream_accumulate(text.splitlines(), by_id, 0)
    return int(sum(by_id.values()) + anon)


def _make_claude_over(payload, model_id, clock=None):
    """Build an incremental stream-json budget watchdog callback `_over(fo)` for a Claude call."""
    left = _claude_left(payload)
    cap = _claude_cap(payload)
    pause_left = payload.get('claude_pause_left') if isinstance(payload, dict) else None
    pause_left = pause_left if isinstance(pause_left, int) and not isinstance(pause_left, bool) and pause_left > 0 \
        else None
    if cap is None and left is None and pause_left is None:
        return None
    base = _claude_base(payload)
    if cap is not None and base is None:
        base = 0
    shared_path = payload.get('claude_shared_path') if isinstance(payload, dict) else None
    run_id = payload.get('claude_run_id') if isinstance(payload, dict) else None
    agent = payload.get('agent', 'worker') if isinstance(payload, dict) else 'worker'
    state = {'offset': 0, 'pending': b'', 'by_id': {}, 'anon': 0, 'tokens': 0,
             'last_pub': None, 'last_pub_own': None, 'others': 0, 'pause_left': pause_left}
    pause_info = dict(payload.get('claude_pause_info') or {}) if isinstance(payload, dict) else {}

    def _over(fo, final=False):
        chunk = _read_fd_from(fo, state['offset'])
        if chunk:
            state['offset'] += len(chunk)
            buf = state['pending'] + chunk
            nl = buf.rfind(b'\n')
            if nl >= 0:
                complete, state['pending'] = buf[:nl + 1], buf[nl + 1:]
                state['anon'] = _claude_stream_accumulate(
                    complete.decode('utf-8', 'replace').splitlines(), state['by_id'], state['anon'])
            else:
                state['pending'] = buf
        if final and state['pending']:
            tail = state['pending']
            state['pending'] = b''
            state['anon'] = _claude_stream_accumulate(
                tail.decode('utf-8', 'replace').splitlines(), state['by_id'], state['anon'])
        stream_tokens = int(sum(state['by_id'].values()) + state['anon'])
        state['tokens'] = stream_tokens
        if cap is not None:
            own = base + stream_tokens
            others = state['others']
            if shared_path and run_id:
                now = clock() if clock is not None else time.monotonic()
                due = state['last_pub'] is None or (now - state['last_pub']) >= 2.0
                if due or (final and own != state['last_pub_own']):
                    others = route.claude_shared_used(shared_path, run_id, used=own)
                    state['others'] = others
                    state['last_pub'] = now
                    state['last_pub_own'] = own
            if own + others > cap:
                raise route.BudgetStop({'agent': agent, 'model': model_id, 'used': own, 'next': 0,
                                        'cap': cap, 'others': others, 'in_call': True,
                                        'claude_tokens': stream_tokens})
        elif left is not None and stream_tokens > left:
            raise route.BudgetStop({'agent': agent, 'model': model_id, 'used': stream_tokens, 'next': 0,
                                    'cap': left, 'in_call': True, 'claude_tokens': stream_tokens})
        # RES-36 item 15: at the per-attempt token pause the caller freezes the call and asks the owner
        if state['pause_left'] is not None and stream_tokens >= state['pause_left'] and not final:
            return {'pause': dict(pause_info, tokens=stream_tokens, model=model_id, claude_tokens=stream_tokens)}
        return None

    _over._accepts_final = True
    _over._state = state
    return _over


def _run_watched(cmd, stdin, timeout, idle, watch, poll=None, dead=None, over=None, progress=None, pause=None,
                 **kw):
    """run_group with a progress watchdog: output to temp files, stopped early when neither output nor
    the files under `watch` change for `idle` seconds (bug 1.0.95: a silent worker held 30 min). `progress`, when
    given, returns a value that changes while the worker works (agy's transcript time): a change counts too."""
    import tempfile
    import threading
    if poll is None:
        poll = max(0.05, min(30.0, (idle / 4.0) if idle else 0.5))
        if dead is not None:      # a dead worker is seen within about 20 s, not a quarter of the idle window
            poll = min(poll, 10.0)
        if over is not None:
            poll = min(poll, 0.5)
    elif dead is not None:
        poll = min(poll, 10.0)
    with tempfile.TemporaryFile('w+') as fo, tempfile.TemporaryFile('w+') as fe:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, stdout=fo,
                             stderr=fe, text=True, start_new_session=True, **kw)
        if stdin is not None:
            def feed():
                try:
                    p.stdin.write(stdin)
                    p.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
            threading.Thread(target=feed, daemon=True).start()

        def read(f):
            f.flush()
            f.seek(0)
            return f.read()
        start = last = time.time()
        seen = None
        try:
            while True:
                try:
                    p.wait(timeout=poll)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if over is not None:
                    asked = over(fo)
                    if pause is not None and isinstance(asked, dict) and asked.get('pause') is not None:
                        # RES-36 item 15: freeze the worker's process group while the owner decides; approve
                        # continues the same process (its context intact), decline raises PauseDeclined (killed below)
                        froze = time.time()
                        try:
                            os.killpg(p.pid, signal.SIGSTOP)
                        except (ProcessLookupError, PermissionError):
                            pass
                        new_left = pause(asked['pause'])
                        try:
                            os.killpg(p.pid, signal.SIGCONT)
                        except (ProcessLookupError, PermissionError):
                            pass
                        if hasattr(over, '_state'):
                            over._state['pause_left'] = new_left
                        held = time.time() - froze      # paused time counts toward neither timeout nor idle
                        start += held
                        last += held
                now = time.time()
                mark = (os.fstat(fo.fileno()).st_size, os.fstat(fe.fileno()).st_size,
                        _tree_mtime(watch) if watch else 0, progress() if progress is not None else 0)
                if mark != seen:
                    seen, last = mark, now if seen is not None else start
                elif dead is not None:
                    why = dead()
                    if why:
                        raise DeadStop(cmd, timeout, why)
                if now - start >= timeout:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                if idle and now - last >= idle:
                    raise IdleStop(cmd, idle)
            if over is not None:
                if getattr(over, '_accepts_final', False):
                    over(fo, final=True)
                else:
                    over(fo)
        except BaseException as stop:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            if isinstance(stop, subprocess.TimeoutExpired):
                stop.stdout, stop.stderr = read(fo), read(fe)
            elif isinstance(stop, (route.BudgetStop, route.PauseDeclined)) and isinstance(stop.info, dict):
                stop.info['claude_tokens'] = int(max(
                    stop.info.get('claude_tokens') or 0,
                    _claude_stream_tokens(read(fo)),
                ))
            raise
        return p.returncode, read(fo), read(fe)


def run_group(cmd, stdin, timeout, idle=None, watch=None, dead=None, over=None, progress=None, pause=None, **kw):
    """(exit code, stdout, stderr) of a command in its own process group. On a timeout or an interrupt the
    whole group is killed, so a child that keeps the pipes open cannot hold the caller."""
    if idle or over is not None:
        return _run_watched(cmd, stdin, timeout, idle, watch, dead=dead, over=over, progress=progress, pause=pause,
                            **kw)
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, start_new_session=True, **kw)
    try:
        out, err = p.communicate(stdin, timeout=timeout)
    except BaseException as stop:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            out, err = p.communicate(timeout=5)
            if isinstance(stop, subprocess.TimeoutExpired):     # what was written before the kill
                stop.stdout, stop.stderr = out, err
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        raise
    return p.returncode, out, err


def run_proc(cmd, stdin, env, cwd, timeout, idle=None, dead=None, over=None, progress=None, pause=None):
    try:
        return run_group(cmd, stdin, timeout, idle=idle, watch=cwd if idle else None, dead=dead, over=over,
                         progress=progress, pause=pause, env=env, cwd=cwd)
    except subprocess.TimeoutExpired as stop:
        if isinstance(stop, DeadStop):
            why = 'stopped early, the worker failed: ' + stop.why
        elif isinstance(stop, IdleStop):
            why = 'no output and no file change for %d s (timeout after %d s cap not reached)' % (idle, timeout)
            if progress is not None:
                why += '; no new agy step either'
        else:
            why = 'timeout after %d s' % timeout
        tail = re.sub(r'\s+', ' ', stop.stderr if isinstance(stop.stderr, str) else '').strip()[-400:]
        # bug 1.0.95 : the report kept no worker stderr, so a hang had no cause
        return 124, stop.stdout if isinstance(stop.stdout, str) else '', why + ('; stderr: ' + tail if tail else '')
    except OSError as err:
        return 127, '', str(err)


def _codex():
    import codex_delegate
    return codex_delegate


def default_which(name):
    if name == 'codex':
        exe = _codex().BIN
        return exe if os.path.exists(exe) else None
    return shutil.which(name) or next((p for p in [os.path.expanduser('~/.local/bin/' + name)] if os.path.exists(p)), None)


def default_codex_limit():
    try:
        limit = json.load(open(os.path.join(HERE, 'state', 'codex', 'queue.json'))).get('limit') or {}
    except (OSError, ValueError):
        return None
    return limit.get('until') if (limit.get('until') or 0) > time.time() else None


def codex_thread(out):
    """Thread id named in Codex's event stream, or None."""
    thread = None
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            thread = event.get('thread_id') or event.get('session_id') or thread
    return thread


def default_codex_spent(thread, since, tag):
    """Tokens a Codex thread spent after `since`, from its rollout file: a call that timed out or hit the
    limit has no usage event (the bug fixed in codex_delegate 1.0.25). The rollout is also shown to the spend
    guard under `tag`. {} when there is no thread or no file."""
    cd = _codex()
    path = cd.rollout_path(thread)
    if not path:
        return {}
    cd.spend_register(tag, path)
    return cd.rollout_usage(thread, since)


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# One key file for every project (owner 2026-11-20): read when the project's .env has no key.
USER_ENV = os.path.expanduser('~/.claude/harness.env')


def default_free_key(name='GEMINI_FREE_API_KEY', files=None):
    """NAME from the environment, the project's .env, then USER_ENV; None when absent. Never printed."""
    if os.environ.get(name):
        return os.environ[name]
    for path in files or (os.path.join(ROOT, '.env'), USER_ENV):
        try:
            for line in open(path):
                if line.strip().startswith(name + '='):
                    v = line.split('=', 1)[1].strip().strip('"\'')
                    if v:
                        return v
        except OSError:
            pass
    return None


def default_gemini_login():
    """agy's Google login exists (the file is never read)."""
    return os.path.exists(os.path.expanduser('~/.gemini/antigravity-cli/antigravity-oauth-token'))


def default_providers_off():
    """{route provider: why} for each provider the owner turned off by hand (./hx provider off codex|gemini)."""
    try:
        import providers
        return {p: providers.why(p) for p in providers.off_providers()}
    except Exception:   # a broken switch file turns nothing off  # noqa: BLE001
        return {}


def default_spend():
    try:
        import spend_guard
        return bool(spend_guard.tripped())
    except Exception:   # a broken guard must not take the driver down  # noqa: BLE001
        return False


def default_week_high():
    try:
        import spend_guard
        return bool(spend_guard.week_high())
    except Exception:   # a broken guard or usage cache: the attempt table as written  # noqa: BLE001
        return False


def brief_hash(text):
    """SHA-1 hex digest of whitespace-normalized, lowercased text (reusing route.sonnet_keys)."""
    return route.sonnet_keys({'goal': text or ''})[0]


def write_json_atomic(path, obj):
    """Write JSON to path + '.tmp' in the same dir, flush, then os.replace onto path."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w') as fh:
            json.dump(obj, fh, indent=1, default=str)
            fh.flush()
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class RouteLog:
    """Append-only JSONL event log for route runs (docs/LEARNING.md section 1)."""

    def __init__(self, path):
        self.path = path

    def event(self, name, run, **fields):
        if not self.path:
            return
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            rec = {'event': name, 'run': run, 'ts': time.time(), 'v': 1}
            for key, val in fields.items():
                if key not in ('event', 'run', 'ts', 'v'):
                    rec[key] = val
            line = json.dumps(rec, default=str) + '\n'
            with open(self.path, 'a') as fh:
                fh.write(line)
                fh.flush()
        except Exception:   # noqa: BLE001 - a log write error never raises or changes a run outcome
            pass


def attempts_for_brief(log_path, goal_text):
    """Count 'attempt' events across all runs whose brief_sha1 equals brief_hash(goal_text)."""
    if not log_path:
        return 0
    target = brief_hash(goal_text)
    count = 0
    try:
        with open(log_path, errors='replace') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get('event') == 'attempt' and rec.get('brief_sha1') == target:
                    count += 1
    except OSError:
        return 0
    return count


LEARN_USAGE = 'usage: ./hx route learn collect [--glob PATTERN] [--out FILE]'


def _learn_project(path):
    """Project name for a log file: basename of the directory containing `.claude` (four levels above the file's dir)."""
    d = os.path.dirname(os.path.abspath(path))
    cur = d
    while cur and cur != os.path.dirname(cur):
        if os.path.basename(cur) == '.claude':
            parent = os.path.basename(os.path.dirname(cur))
            if parent:
                return parent
            break
        cur = os.path.dirname(cur)
    cur = d
    for _ in range(4):
        cur = os.path.dirname(cur)
    return os.path.basename(cur) or os.path.basename(d)


def learn_sources(pattern=None):
    """Sorted list of (project, path) for existing files matching pattern plus sibling tried.jsonl for route_log.jsonl."""
    if pattern is None:
        pattern = os.path.join(os.path.expanduser('~'), '*', '.claude', 'harness', 'state', 'route', 'route_log.jsonl')
    found = set()
    for path in glob.glob(pattern):
        if not os.path.isfile(path):
            continue
        project = _learn_project(path)
        found.add((project, path))
        if os.path.basename(path) == 'route_log.jsonl':
            sibling = os.path.join(os.path.dirname(path), 'tried.jsonl')
            if os.path.isfile(sibling):
                found.add((project, sibling))
    return sorted(found)


def _learn_key(row):
    vals = []
    for field in ('run', 'event', 'slice', 'attempt'):
        val = row.get(field)
        vals.append(val if isinstance(val, (str, int, float, bool, type(None))) else json.dumps(val, sort_keys=True))
    return tuple(vals)


def _learn_ts(row):
    ts = row.get('ts')
    return ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0


def collect(sources, out_path):
    """Read-only merge of route_log.jsonl and tried.jsonl sources into out_path (append-only, de-duplicated)."""
    seen = set()
    try:
        with open(out_path, 'r', errors='replace') as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    seen.add(_learn_key(obj))
    except OSError:
        pass

    new_rows = []
    dup = 0
    bad = 0
    logs = 0
    projects = set()

    for project, path in sources:
        try:
            fh = open(path, 'r', errors='replace')
        except OSError:
            continue
        logs += 1
        projects.add(project)
        source_kind = 'tried' if os.path.basename(path) == 'tried.jsonl' else 'route_log'
        with fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if not isinstance(obj, dict):
                    bad += 1
                    continue
                row = dict(obj)
                if not row.get('project'):
                    row['project'] = project
                row['source'] = source_kind
                if source_kind == 'tried' and not row.get('event'):
                    row['event'] = 'tried'
                key = _learn_key(row)
                if key in seen:
                    dup += 1
                    continue
                seen.add(key)
                new_rows.append(row)

    new_rows.sort(key=_learn_ts)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, 'a') as fh:
        for row in new_rows:
            fh.write(json.dumps(row, default=str) + '\n')

    return {'new': len(new_rows), 'dup': dup, 'bad': bad, 'logs': logs, 'projects': len(projects), 'out': out_path}


def _default_learn_out():
    try:
        with open(os.path.join(HERE, 'config.json'), 'r', errors='replace') as fh:
            cfg = json.load(fh)
        if isinstance(cfg, dict):
            val = cfg.get('learn_out')
            if isinstance(val, str) and val.strip():
                return os.path.expanduser(val)
    except (OSError, ValueError):
        pass
    return os.path.join(os.path.expanduser('~'), '.claude', 'harness-learn', 'outcomes.jsonl')


def _parse_learn_collect(args):
    pattern = None
    out_path = None
    i = 0
    while i < len(args):
        flag = args[i]
        if flag in ('--glob', '--out'):
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1] in ('--glob', '--out'):
                return None
            if flag == '--glob':
                pattern = args[i + 1]
            else:
                out_path = args[i + 1]
            i += 2
        else:
            return None
    return (pattern, out_path)


class Runtime:
    """What route.Engine needs from the machine: client, shell and diff, plus the worktrees and the health file."""

    def __init__(self, root=ROOT, state=None, run=run_proc, which=default_which, codex_limit=default_codex_limit,
                 free_key=default_free_key, gemini_login=default_gemini_login, spend=default_spend, environ=None,
                 launch=None, timeouts=(600, 1800), private=(), codex_spent=default_codex_spent, fallback_ok=None,
                 idle=600, agy_stall=agy_stall, providers_off=default_providers_off, week_high=default_week_high,
                 claude_cap=route.CLAUDE_CAP, log_path=None, self_check=False,
                 warm_worktrees=True, sweep_hours=WARM_SWEEP_HOURS, attempt_pause=None,
                 attempt_warn=route.ATTEMPT_TOKEN_WARN, pause_wait=PAUSE_WAIT_S, pause_poll=2.0):
        self.root = os.path.realpath(root)
        # RES-36 item 15: per-attempt token pause (route.attempt_token_pause; None or 0: off), asked by pause.json
        self.attempt_pause, self.attempt_warn = attempt_pause, attempt_warn
        self.pause_wait, self.pause_poll = pause_wait, pause_poll
        self.pause_gate, self.pause_hook = None, None
        self.self_check = bool(self_check)      # RES-36 token fix 1: free pre-judge self-check (route.self_check)
        # RES-36 warm worktrees (route.warm_worktrees): a retry of a slice reuses its previous attempt tree
        self.warm = bool(warm_worktrees)
        self.sweep_hours = sweep_hours          # a tree of a run older than this is swept even if its pid is alive
        self.call_failed = {}                   # slice id -> error kind of its last worker call (None: it answered)
        self.claude_cap = claude_cap    # bug 1.0.208: Claude tokens per run (0 or None: no cap)
        self.week_high = week_high
        self.agy_stall = agy_stall
        self.idle = idle    # a worker with no output and no file change for this long is stopped (0: off)
        self.fallback_ok = fallback_ok      # None: the owner's approval file (./hx route allow-fallback)
        self.state = state or os.path.join(HERE, 'state', 'route')
        self.log_path = log_path if log_path is not None else os.path.join(self.state, 'route_log.jsonl')
        self.run, self.which, self.codex_limit, self.free_key = run, which, codex_limit, free_key
        self.gemini_login, self.spend, self.launch = gemini_login, spend, launch
        self.providers_off = providers_off
        self.codex_spent = codex_spent
        self.environ = dict(os.environ if environ is None else environ)
        self.timeouts, self.private = timeouts, list(private)
        self.run_id = time.strftime('%Y%m%d-%H%M%S') + '-%d' % os.getpid()
        self.worktree_dir = os.path.join(self.state, 'wt')
        if '.claude' in self.worktree_dir.split(os.sep):
            # Claude Code refuses a write under .claude/ even with acceptEdits: keep the trees in the user cache
            tag = hashlib.sha1(self.root.encode()).hexdigest()[:12]
            self.worktree_dir = os.path.join(os.path.expanduser('~'), '.cache', 'hx-route', tag, 'wt')
        self.health_path = os.path.join(self.state, 'health.json')
        self.empty = os.path.join(self.state, 'empty')
        self.evidence_dir, self.evidence = None, []      # set by drive: the diff and test output of every attempt
        self.health, self.unavailable, self.off = None, {}, {}
        self.base = self.head = None
        self.trees, self.current, self.count = {}, None, 0
        self.judged = {}        # slice id -> tree object of its last diff()
        self.carry = {}         # slice id -> binary diff of an attempt a provider stream error cut off
        os.makedirs(self.empty, exist_ok=True)

    # ---- git ----

    def git(self, *args, cwd=None, env=None):
        r = subprocess.run(['git', *args], cwd=cwd or self.root, capture_output=True, text=True,
                           env=dict(os.environ, **GIT_ID, **(env or {})))
        if r.returncode:
            raise RuntimeError('git %s: %s' % (' '.join(args[:2]), r.stderr.strip()[-300:]))
        return r.stdout

    def main_head(self):
        """The main tree's HEAD commit, or None in a repository with no commits yet."""
        r = subprocess.run(['git', 'rev-parse', '--verify', '-q', 'HEAD^{commit}'], cwd=self.root,
                           capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None

    def snapshot(self):
        """Commit holding the main tree as it is on disk, built through a scratch index: the real index, the
        working tree and the branch stay untouched."""
        index = os.path.join(self.state, 'snapshot.%s.index' % self.run_id)
        real = os.path.join(self.root, self.git('rev-parse', '--git-path', 'index').strip())
        try:
            if os.path.exists(real):
                shutil.copyfile(real, index)
            env = {'GIT_INDEX_FILE': index}
            self.git('add', '-A', env=env)
            tree = self.git('write-tree', env=env).strip()
            head = self.main_head()
            if head is None:    # a repository with no commits yet: the snapshot is a root commit
                return self.git('commit-tree', tree, '-m', 'route %s: snapshot of the working tree' % self.run_id).strip()
            if tree == self.git('rev-parse', 'HEAD^{tree}').strip():
                return head
            return self.git('commit-tree', tree, '-p', head, '-m', 'route %s: snapshot of the working tree' % self.run_id).strip()
        finally:
            if os.path.exists(index):
                os.remove(index)

    def worktree(self, sid):
        return self.trees.get(sid)

    def _fresh_tree(self, sid):
        """A new worktree for one attempt, at the snapshot plus every accepted slice."""
        if self.head is None:
            self.sweep()
            self.base = self.head = self.snapshot()
        old = self.trees.get(sid)
        if old and os.path.basename(old) + '.diff' not in self.evidence:
            self._save_tree(old, 'replaced by a new attempt tree before its diff was taken')
        self._drop(sid)
        self.count += 1
        path = os.path.join(self.worktree_dir, '%s-%s-%d' % (self.run_id, re.sub(r'[^A-Za-z0-9_.-]', '_', sid), self.count))
        os.makedirs(self.worktree_dir, exist_ok=True)
        self.git('worktree', 'add', '--detach', path, self.head)
        self.trees[sid] = self.current = path
        return path

    def _warm_tree(self, sid, owned):
        """RES-36 warm worktrees: (path, info) when the retry of slice sid can reuse its previous attempt tree, else
        None (then a fresh tree, as before). Reused only when route.warm_worktrees is on, the tree exists, its HEAD is
        still the run head (no slice was accepted since), diff() saw it, and the last worker call there answered (a
        stall, timeout or crash leaves a half-written tree: fresh tree; a cut stream: fresh tree plus carry-over).
        The tree is reset to exactly what diff() showed (what the tests wrote after it is dropped: tracked files
        restored, untracked non-ignored files removed), files outside files_owned go back to HEAD, and the tree is
        renamed to the next attempt number so each attempt keeps its own .diff and test log in the run dir. Any git
        error: None."""
        old = self.trees.get(sid)
        if not self.warm or not old or not os.path.isdir(old) or sid not in self.judged \
                or self.call_failed.get(sid, 'none') is not None or self.head is None:
            return None
        try:
            if self.git('rev-parse', 'HEAD', cwd=old).strip() != self.head:
                return None
            self.git('read-tree', '--reset', self.judged[sid], cwd=old)
            self.git('checkout-index', '-a', '-f', cwd=old)
            self.git('clean', '-fdq', cwd=old)
            files = [f for f in self.git('diff', '--cached', '--name-only', 'HEAD', cwd=old).splitlines() if f]
            stray = route.outside_owned(files, owned)
            for path in stray:
                if subprocess.run(['git', 'cat-file', '-e', 'HEAD:' + path], cwd=old, capture_output=True).returncode == 0:
                    self.git('checkout', 'HEAD', '--', path, cwd=old)
                else:
                    self.git('rm', '-q', '--cached', '-f', '--', path, cwd=old)
                    full = os.path.join(old, path)
                    if os.path.lexists(full) and os.path.realpath(full).startswith(os.path.realpath(old) + os.sep):
                        os.remove(full)
            files = [f for f in files if f not in stray]
            self.count += 1
            new = os.path.join(self.worktree_dir, '%s-%s-%d' % (
                self.run_id, re.sub(r'[^A-Za-z0-9_.-]', '_', sid), self.count))
            self.git('worktree', 'move', old, new)
        except Exception as exc:  # noqa: BLE001 - a tree that cannot be reset is replaced by a fresh one
            sys.stderr.write('route: warm tree of slice %s not reused (%s); fresh tree\n'
                             % (sid, ' '.join(str(exc).split())[:200]))
            return None
        self.trees[sid] = self.current = new
        sys.stderr.write('route: %s reuses the tree of the previous attempt: %d file(s) kept%s\n'
                         % (os.path.basename(new), len(files),
                            ', %d outside files_owned reset' % len(stray) if stray else ''))
        sys.stderr.flush()
        return new, {'files': files, 'reset_outside_owned': stray}

    def _drop(self, sid):
        path = self.trees.pop(sid, None)
        if path and os.path.exists(path):
            self.git('worktree', 'remove', '--force', path)
        if self.current == path:
            self.current = None

    def diff(self, item):
        """The real change of the slice's last attempt: the model's own file list is not used."""
        tree = self.trees[item['id']]
        self.git('add', '-A', cwd=tree)
        files = [f for f in self.git('diff', '--cached', '--name-only', 'HEAD', cwd=tree).splitlines() if f]
        text = self.git('diff', '--cached', 'HEAD', cwd=tree)
        name = os.path.basename(tree) + '.diff'
        self._keep(name, text)
        self.judged[item['id']] = self.git('write-tree', cwd=tree).strip()
        change = {'files': files, 'text': text}
        if self.evidence_dir:
            # owner 2026-11-29: judges and retry workers get the saved diff by path and hash, never pasted inline
            change.update(path=os.path.join(self.evidence_dir, name), tree=self.judged[item['id']],
                          sha1=hashlib.sha1(text.encode()).hexdigest())
        return change

    def _carry_into(self, sid, tree):
        """Bug 20261123-053207 (1.0.135): after a provider stream error the next attempt restarted from the
        clean base and rewrote the same files. Apply the cut-off attempt's diff to the new tree; the file list for the
        worker, or None when there is nothing to carry or it does not apply (then the tree stays clean)."""
        text = self.carry.pop(sid, None)
        if not text:
            return None
        patch = os.path.join(self.state, 'carry-%s.patch' % re.sub(r'[^A-Za-z0-9_.-]', '_', sid))
        try:
            open(patch, 'w').write(text)
            self.git('apply', '--index', '--whitespace=nowarn', patch, cwd=tree)
            files = [f for f in self.git('diff', '--cached', '--name-only', 'HEAD', cwd=tree).splitlines() if f]
        except Exception as exc:  # noqa: BLE001
            subprocess.run(['git', 'reset', '-q', '--hard', 'HEAD'], cwd=tree, capture_output=True)
            sys.stderr.write('route: carry-over of the cut-off attempt did not apply (%s); clean tree\n'
                             % ' '.join(str(exc).split())[:300])
            return None
        finally:
            if os.path.exists(patch):
                os.remove(patch)
        sys.stderr.write('route: %s continues the cut-off attempt: %d file(s) carried over\n'
                         % (os.path.basename(tree), len(files)))
        sys.stderr.flush()
        return files

    def _save_tree(self, tree, reason, carry_for=None):
        """Bug 1.0.131: a worker call that failed inside route.call (a stall, a stream error,
        a candidate the next one replaced) had its tree dropped by the next call with no diff and no reason until the
        run ended. Keep both in the run dir at once and say so on stderr. CARRY_FOR (a slice id): the attempt was cut
        off by the provider, so its change is kept for the next attempt of that slice to continue."""
        name = os.path.basename(tree)
        try:
            self.git('add', '-A', cwd=tree)
            text = self.git('diff', '--cached', 'HEAD', cwd=tree)
        except Exception as exc:     # the tree may be half made: the reason still counts  # noqa: BLE001
            text = ''
            reason = '%s (no diff: %s)' % (reason, exc)
        self._keep(name + '.diff', text)
        self._keep(name + '.reason', ' '.join(str(reason).split())[:2000] + '\n')
        if carry_for and text.strip():
            try:
                self.carry[carry_for] = self.git('diff', '--cached', '--binary', 'HEAD', cwd=tree)
            except Exception:  # noqa: BLE001   # no carry-over: the next attempt starts clean as before
                self.carry.pop(carry_for, None)
        if self.evidence_dir:
            changed = sum(line.startswith('diff --git') for line in text.splitlines())
            sys.stderr.write('route: attempt tree %s ended, %d file(s) changed: %s; diff and reason in %s\n'
                             % (name, changed, ' '.join(str(reason).split())[:300], self.evidence_dir))
            sys.stderr.flush()

    def _keep(self, name, text):
        if self.evidence_dir:
            open(os.path.join(self.evidence_dir, name), 'w').write(text)
            if name not in self.evidence:
                self.evidence.append(name)

    def accept(self, sid):
        """The slice is done: its tree becomes the base of every later slice."""
        tree = self.trees[sid]
        if sid not in self.judged:
            self.diff({'id': sid})
        # Exactly the tree that diff() showed to the files_owned check and to the judge: the test command ran
        # after it, and what the tests wrote stays out.
        parent = self.git('rev-parse', 'HEAD', cwd=tree).strip()
        if self.judged[sid] != self.git('rev-parse', 'HEAD^{tree}', cwd=tree).strip():
            parent = self.git('commit-tree', self.judged[sid], '-p', parent,
                              '-m', 'route %s: slice %s' % (self.run_id, sid)).strip()
        self.head = parent
        if self.warm:   # RES-36: the slice is accepted; its commit holds the change, the tree is no longer needed
            try:
                self._drop(sid)
            except RuntimeError:
                pass

    def final_patch(self):
        return self.git('diff', '--binary', self.base, self.head) if self.head and self.head != self.base else ''

    def apply(self, patch_path):
        if self.git('rev-parse', self.snapshot() + '^{tree}') != self.git('rev-parse', self.base + '^{tree}'):
            return False, 'the main tree changed during the run; the patch was not applied: ' + patch_path
        r = subprocess.run(['git', 'apply', '--whitespace=nowarn', patch_path], cwd=self.root, capture_output=True, text=True)
        return r.returncode == 0, r.stderr.strip()[-300:]

    def sweep(self):
        """Remove the worktrees of runs whose process is gone: a SIGKILL or a closed terminal skips cleanup().
        A tree is named <date>-<time>-<pid>-<slice>-<n>."""
        try:
            names = os.listdir(self.worktree_dir)
        except OSError:
            return
        root = os.path.realpath(self.worktree_dir)
        for name in names:
            found = re.match(r'(\d{8}-\d{6})-(\d+)-', name)
            if not found or name.startswith(self.run_id + '-'):
                continue
            # RES-36: a tree of a run older than sweep_hours is an orphan even when its pid number is alive again
            try:
                age_h = (time.time() - time.mktime(time.strptime(found.group(1), '%Y%m%d-%H%M%S'))) / 3600
            except ValueError:
                age_h = 0
            old = bool(self.sweep_hours) and age_h > self.sweep_hours
            if _alive(int(found.group(2))) and not old:
                continue
            path = os.path.join(self.worktree_dir, name)
            if not os.path.realpath(path).startswith(root + os.sep):    # never outside the worktree dir
                continue
            try:
                self.git('worktree', 'remove', '--force', path)
            except RuntimeError:
                shutil.rmtree(path, ignore_errors=True)
        subprocess.run(['git', 'worktree', 'prune'], cwd=self.root, capture_output=True)

    def cleanup(self):
        for sid in list(self.trees):
            try:
                self._drop(sid)
            except RuntimeError:
                pass
        subprocess.run(['git', 'worktree', 'prune'], cwd=self.root, capture_output=True)

    def shell(self, cmd):
        """The harness runs the test command itself, in the tree of the last attempt."""
        # pipefail: `build 2>&1 | tail -40` must fail when the build fails, not take tail's exit 0.
        bash = shutil.which('bash')
        argv, kw = ([bash, '-o', 'pipefail', '-c', cmd], {}) if bash else (cmd, {'shell': True})
        try:
            code, stdout, stderr = run_group(argv, None, self.timeouts[1], cwd=self.current or self.root, **kw)
        except subprocess.TimeoutExpired:
            return 124, 'test command timed out after %d s' % self.timeouts[1]
        r = subprocess.CompletedProcess(cmd, code, stdout, stderr)
        log = r.stdout + r.stderr
        self._keep('%s.test-%d.log' % (os.path.basename(self.current or 'root'), len(self.evidence)),
                   'exit %d: %s\n%s' % (r.returncode, cmd, log))     # RES-36: the whole output, no 200-line cut
        return r.returncode, log

    # ---- scout tools (no model) ----

    def search(self, pattern, max_files=10):
        """git grep over tracked and untracked files that are not ignored; 20 lines each side of the first hit."""
        r = subprocess.run(['git', 'grep', '-n', '-I', '--untracked', '-e', pattern], cwd=self.root, capture_output=True, text=True)
        first = {}
        for line in r.stdout.splitlines():
            path, number = line.split(':', 2)[:2]
            first.setdefault(path, int(number))
        out = []
        for path, number in list(first.items())[:max_files]:
            try:
                lines = open(os.path.join(self.root, path), errors='replace').read().splitlines()
            except OSError:
                continue
            start = max(0, number - 21)
            out.append({'path': path, 'line': start + 1, 'text': '\n'.join(lines[start:number + 20])})
        return out

    def fingerprint(self):
        """30 lines or fewer about the repository, cached per commit: the router sees this, never the tree."""
        cache = os.path.join(self.state, 'fingerprint.json')
        head = self.main_head() or 'no commits'
        try:
            saved = json.load(open(cache))
            if saved.get('head') == head:
                return saved['text']
        except (OSError, ValueError):
            pass
        files = self.git('ls-files').splitlines()
        tops, exts = {}, {}
        for path in files:
            top = path.split('/', 1)[0] + ('/' if '/' in path else '')
            tops[top] = tops.get(top, 0) + 1
            ext = os.path.splitext(path)[1] or '(none)'
            exts[ext] = exts.get(ext, 0) + 1
        rank = lambda d, n: sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:n]   # noqa: E731
        lines = ['repository %s: %d tracked files' % (os.path.basename(self.root), len(files)), 'top level (files):']
        lines += ['  %s %d' % kv for kv in rank(tops, 18)]
        lines += ['file types:'] + ['  %s %d' % kv for kv in rank(exts, 8)]
        text = '\n'.join(lines[:30])
        json.dump({'head': head, 'text': text}, open(cache, 'w'))
        return text

    # ---- health ----

    def engine(self, on_attempt=None, picks=None):
        now = time.time()
        try:
            saved = json.load(open(self.health_path))
        except (OSError, ValueError):
            saved = {}
        health = route.Health(has_carbon=bool(saved.get('has_carbon')))
        health.exhausted = {p: u for p, u in (saved.get('exhausted') or {}).items() if u is not None}
        # An empty model bucket names no reset: it is tried again MODELS_DOWN_TTL after its first mark. A file
        # from before models_marked has only the save time.
        marked = saved.get('models_marked') or {m: saved.get('saved') or 0 for m in saved.get('models_down') or []}
        health.models_marked = {m: t for m, t in marked.items() if now - t < MODELS_DOWN_TTL}
        health.models_down = set(health.models_marked)
        health.free_log = [tuple(e) for e in saved.get('free_log') or []]
        checks = {A: None if self.which('claude') else 'claude CLI not found',
                  O: None if self.which('codex') else 'codex CLI not found',
                  G: 'agy CLI not found' if not self.which('agy') else None if self.gemini_login() else
                     'no Google login for agy (run agy once and log in)',
                  FREE: 'gemini CLI not found' if not self.which('gemini') else
                        None if self.free_key() else 'no free-tier key'}
        self.unavailable = {p: why for p, why in checks.items() if why}
        for provider in self.unavailable:
            health.mark(provider)
        limit = self.codex_limit()
        if limit and O not in self.unavailable:
            health.mark(O, limit)
        self.health = health
        self.off = self.providers_off()
        os.makedirs(self.state, exist_ok=True)
        approval = os.path.join(self.state, 'fallback_approval.json')
        eng = route.Engine(self.client, health, shell=self.shell, diff=self.diff, private=self.private,
                           fallback_ok=self.fallback_ok or (lambda: fallback_approved(approval)), off=self.off,
                           codex_first=self.week_high, claude_cap=self.claude_cap,
                           claude_shared=os.path.join(self.state, 'claude_runs.json'),
                           sonnet_state=os.path.join(self.state, 'sonnet_failed.json'),
                           tried_state=os.path.join(self.state, 'tried.jsonl'),
                           estimate=self._slice_estimate() if self.claude_cap else None,
                           on_attempt=on_attempt, picks=picks,
                           self_check=self.self_check, pause_gate=self._pause_gate())
        eng.tried_run = getattr(self, 'run_id', None)   # tried.jsonl rows name the run dir id
        return eng

    def _pause_gate(self):
        if not self.attempt_pause:
            self.pause_gate = None
        else:
            self.pause_gate = route.PauseGate(self.attempt_pause, self.attempt_warn, ask=self.ask_pause,
                                              note=self._pause_note)
        return self.pause_gate

    def _pause_in_call(self, info):
        """The frozen Claude call's answer: its new token allowance, or PauseDeclined."""
        no = self.pause_gate.check(dict(info, phase=info.get('phase') or 'in the worker call',
                                        effort=info.get('effort')))
        if no is not None:
            raise route.PauseDeclined(no)
        return self.pause_gate.limit(info.get('slice'))

    def _pause_note(self, kind, info):
        sys.stderr.write('route: %s slice %s attempt %s: %s tokens of the %s token pause (%s)\n' % (
            'WARN token use,' if kind == 'warn' else 'token pause approved,', info.get('slice'), info.get('attempt'),
            info.get('tokens'), info.get('threshold'), info.get('phase')))
        sys.stderr.flush()
        if self.pause_hook:
            self.pause_hook(kind, info)

    def ask_pause(self, info):
        """Write runs/<run>/pause.json (status paused), print the prompt and wait for ./hx route approve|decline
        (pause-decision.json). No answer within pause_wait seconds is a decline. The process, its worktrees and
        everything in memory stay as they are while it waits."""
        run_dir = self.evidence_dir or os.path.join(self.state, 'runs', str(getattr(self, 'run_id', 'run')))
        os.makedirs(run_dir, exist_ok=True)
        path, answer = os.path.join(run_dir, 'pause.json'), os.path.join(run_dir, 'pause-decision.json')
        run_id = os.path.basename(run_dir)
        sid = info.get('slice')
        rec = dict(info, status='paused', run=run_id, asked_at=time.time(), pid=os.getpid(),
                   worktree=self.trees.get(sid), warm_worktrees=self.warm,
                   run_tokens=sum(int(c.get('tokens') or 0) for c in getattr(self, '_ledger_calls', lambda: [])()),
                   approve='./hx route approve %s [--threshold N]' % run_id, decline='./hx route decline %s' % run_id,
                   wait_s=self.pause_wait)
        write_json_atomic(path, rec)
        if os.path.exists(answer):
            os.remove(answer)
        sys.stderr.write(pause_prompt(rec))
        sys.stderr.flush()
        if self.pause_hook:
            self.pause_hook('paused', rec)
        t0 = time.monotonic()
        ans = None
        while time.monotonic() - t0 < self.pause_wait:
            try:
                with open(answer) as fh:
                    ans = json.load(fh)
                break
            except (OSError, ValueError):
                time.sleep(self.pause_poll)
        if not isinstance(ans, dict) or ans.get('decision') not in ('approve', 'decline'):
            ans = {'decision': 'decline', 'why': 'no answer within %d s' % self.pause_wait}
        try:
            os.remove(answer)
        except OSError:
            pass
        rec.update(status='approved' if ans['decision'] == 'approve' else 'declined', answered_at=time.time(),
                   answer=ans)
        write_json_atomic(path, rec)
        if self.pause_hook and ans['decision'] != 'approve':
            self.pause_hook('declined', rec)
        return ans

    def _slice_estimate(self):
        """No-LLM estimate callable for Engine: json.dumps size, owned file sizes and route.estimate_tokens only."""
        root = self.root

        def estimate(item):
            est = route.estimate_tokens(len(json.dumps(item, ensure_ascii=False)),
                                        slice_file_bytes(root, item.get('files_owned')), item.get('tag') or 'edit')
            est['new_files'] = slice_new_files(root, item.get('files_owned'))   # RES-36 size tiers
            return est
        return estimate

    def save_health(self):
        if self.health is None:
            return
        data = self.health.to_dict()
        data['exhausted'] = {p: u for p, u in data['exhausted'].items() if p not in self.unavailable}
        data.pop('tokens'), data.pop('fable_tokens')        # the Fable share is per session
        now = data['saved'] = time.time()
        os.makedirs(self.state, exist_ok=True)
        with open(self.health_path + '.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)        # another run may save at the same moment: merge, never overwrite
            try:
                disk = json.load(open(self.health_path))
            except (OSError, ValueError):
                disk = {}
            for provider, until in (disk.get('exhausted') or {}).items():
                if provider not in self.unavailable and until is not None and until > now:
                    data['exhausted'][provider] = max(until, data['exhausted'].get(provider) or 0)
            log = {tuple(e) for e in disk.get('free_log') or []} | {tuple(e) for e in data['free_log']}
            data['free_log'] = sorted(e for e in log if e[0] > now - 2 * 86400)
            for model, at in (disk.get('models_marked') or {}).items():
                if now - at < MODELS_DOWN_TTL:
                    data['models_marked'][model] = min(at, data['models_marked'].get(model, at))
            data['models_down'] = sorted(data['models_marked'])
            tmp = self.health_path + '.tmp'
            json.dump(data, open(tmp, 'w'))
            os.replace(tmp, self.health_path)

    # ---- one model call ----

    def command(self, provider, model_id, effort, payload, cwd):
        """(argv, environment) of one call. The prompt goes in on standard input, except for agy (see client)."""
        edit = writes(payload)
        # owner 2026-11-29: a writer may also write its slice's notes file, outside the worktree and the diff
        notes = [os.path.dirname(payload['notes_file'])] if edit and payload.get('notes_file') else []
        clean = {k: v for k, v in self.environ.items() if not SECRET_ENV.search(k)}
        if provider == A:
            # the subscription login only: no key, and no ANTHROPIC_* token, base URL or model override (the
            # login itself is in CLAUDE_CONFIG_DIR, which stays)
            env = {k: v for k, v in self.environ.items() if 'API_KEY' not in k and not k.startswith('ANTHROPIC_')}
            # measured: project CLAUDE.md plus the memory index cost about 9k tokens a call and the
            # default system prompt about 3k; the contract on standard input is the whole brief
            env['CLAUDE_CODE_DISABLE_CLAUDE_MDS'] = '1'
            tools = EDIT_TOOLS if edit else READ_TOOLS if payload['agent'] == 'scout_map' or reads_diff(payload) else ''
            # Claude Code refuses a write under .claude/ in acceptEdits, even with an allow rule (probed
            # 2026-11-20), so a harness slice could never be edited: a writer runs in bypass mode, held to its
            # worktree by a PreToolUse hook that denies an Edit or Write whose real path is outside it.
            settings = {'hooks': {'PreToolUse': [{'matcher': 'Edit|Write|MultiEdit|NotebookEdit', 'hooks': [
                {'type': 'command', 'command': tree_guard(cwd, *notes)}]}]}} if edit else {'disableAllHooks': True}
            # Bug 1.0.74: the worktree holds the project's tracked .claude/settings.json,
            # whose hooks call the ignored .claude/harness/ctx_guard.py; python3 on the missing file exits 2, a
            # UserPromptSubmit exit 2 blocks the prompt, and the call ends with 0 turns and 0 tokens. Project and
            # local settings are never loaded here: the hooks this call needs are in --settings.
            fmt = (['--output-format', 'stream-json', '--verbose']
                   if _claude_stream_enabled(payload) else ['--output-format', 'json'])
            cmd = [self.which('claude'), '-p', '--model', model_id, '--effort', effort, *fmt,
                   '--setting-sources', 'user',
                   '--no-session-persistence', '--strict-mcp-config', '--settings', json.dumps(settings),
                   '--system-prompt', SYSTEM_PROMPT, '--tools', tools]
            return cmd + (['--permission-mode', 'bypassPermissions', '--max-turns', str(WORKER_MAX_TURNS)]
                          if edit else []), env
        if provider == O:
            exe = self.which('codex')
            prefix = self.launch(exe) if self.launch else [exe]
            return [*prefix, 'exec', '-m', model_id, '-s', 'workspace-write' if edit else 'read-only', '-C', cwd,
                    '-c', 'forced_login_method="chatgpt"', '-c', 'model_reasoning_effort="%s"' % effort,
                    *(['-c', 'sandbox_workspace_write.writable_roots=%s' % json.dumps(notes)] if notes else []),
                    '--skip-git-repo-check', '--json', '-'], clean
        if provider == G:
            # owner 2026-11-20: the gemini CLI is deprecated, agy replaces it for the paid lane (its own Google
            # login, never a key). Measured on agy 1.5.13: standard input is not read, so the prompt is attached
            # to -p; a base model id plus --effort is accepted.
            # Plan mode denies every shell command and has no search tool, so an agent that reads the
            # repository gets read-only commands by an allow rule (session only, nothing is saved).
            tools = ['--settings', AGY_READ_SETTINGS] if edit or payload['agent'] == 'scout_map' or reads_diff(payload) else []
            jail = agy_jail(self.which('bwrap'), cwd, extra=notes) if edit else []
            if jail:
                # owner 2026-11-20: the read-only allow list denied python3, git and the test, and every denial
                # fell back to Opus. A writer runs every command, inside a bwrap jail: agy's own --sandbox
                # contains nothing (measured: it wrote outside cwd), so this is its tree guard.
                tools = ['--dangerously-skip-permissions']
            # the worker prompt already says the harness runs the tests; this says what the shell allows here
            shell = ('' if not edit else 'SHELL: any command runs here, but a write outside the current directory '
                     'fails.' if jail else 'SHELL: only grep, rg, ls, cat, head and wc run here; any other command is '
                     'refused and ends the attempt.')
            return [*jail, self.which('agy'), '--model', model_id, '--effort', effort, '--output-format', 'json',
                    '--mode', 'accept-edits' if edit else 'plan', *tools,
                    '--print-timeout', '%ds' % self.timeouts[1 if edit else 0], '-p=' + prompt_for(payload, model_id).replace(
                        '\nINPUT (JSON):\n', '\n%s\nINPUT (JSON):\n' % shell, 1)], clean
        # the free bucket: its own key and its own CLI home; paid calls never go through this key
        env = dict(clean, GEMINI_CLI_TRUST_WORKSPACE='true')
        home = os.path.join(self.state, 'gemini_free')
        settings = os.path.join(home, '.gemini', 'settings.json')
        if not os.path.exists(settings):
            os.makedirs(os.path.dirname(settings), exist_ok=True)
            json.dump({'security': {'auth': {'selectedType': 'gemini-api-key'}},
                       'privacy': {'usageStatisticsEnabled': False}}, open(settings, 'w'))
        env.update(GEMINI_API_KEY=self.free_key(), GEMINI_CLI_HOME=home)
        return [self.which('gemini'), '-m', model_id, '--approval-mode', 'auto_edit' if edit else 'plan', '-o', 'json',
                '-p', 'Answer the request given on standard input.'], env

    def client(self, provider, model_id, effort, payload):
        agent = payload['agent']
        if provider == FREE and agent not in route.FREE_AGENTS:
            raise ValueError('%s may not call the free bucket' % agent)
        if self.spend():
            raise SpendPause('spend guard tripped; the owner releases it with ./hx spend resume')
        self.save_health()
        if provider == O:
            limit = self.codex_limit()
            if limit:
                raise ProviderError('quota', 'Codex limit active', until=limit)
        edit = writes(payload)
        sid = payload['contract']['id'] if edit else None
        carry = self.carry.get(sid) if edit else None
        prompt = prompt_for(payload, model_id)
        if provider == G and len(prompt.encode()) > AGY_PROMPT_MAX:
            raise ProviderError('other', 'prompt too long for agy (%d bytes in one argument)' % len(prompt.encode()))
        if edit:
            warm = self._warm_tree(sid, payload['contract'].get('files_owned') or [])
            if warm:        # RES-36: the retry keeps the previous attempt's files; nothing to carry over
                cwd, info = warm
                self.carry.pop(sid, None)
                payload = dict(payload, warm_tree=info)
                prompt = prompt_for(payload, model_id)
                if provider == G and len(prompt.encode()) > AGY_PROMPT_MAX:
                    raise ProviderError('other', 'prompt too long for agy (%d bytes in one argument)' % len(prompt.encode()))
            else:
                cwd = self._fresh_tree(sid)
                carried = self._carry_into(sid, cwd) if carry else None
                if carried:     # the worker is told which files hold the change it continues
                    payload = dict(payload, carried_over=carried)
                    prompt = prompt_for(payload, model_id)
            self.call_failed[sid] = 'running'
        elif reads_diff(payload):    # owner 2026-11-29: the judge reads the saved diff itself, in its own dir
            cwd, payload = self._judge_dir(payload)
            prompt = prompt_for(payload, model_id)
        else:        # no tools and nothing to read: an empty directory, never the repository
            cwd = self.root if agent == 'scout_map' else self.empty
        try:
            answer = self._client_call(provider, model_id, effort, payload, cwd, edit, prompt)
        except ProviderError as err:
            if edit:
                self.call_failed[sid] = err.kind
                self._save_tree(cwd, 'worker %s %s failed: %s' % (provider, model_id, err),
                                carry_for=sid if err.kind == 'transient' else None)
            raise
        except BaseException:
            if edit:
                self.call_failed[sid] = 'error'
            raise
        if edit:
            self.call_failed[sid] = None
        return answer

    def _judge_dir(self, payload):
        """(cwd, payload) for a judge that reads the diff by path: a directory that holds only change.diff, a copy of
        the saved diff, and payload diff_file.path set to it. A copy error falls back to the diff inline (never no diff)."""
        ref = dict(payload['diff_file'])
        try:
            text = open(ref['path']).read()
            if hashlib.sha1(text.encode()).hexdigest() != ref.get('sha1'):
                raise ValueError('saved diff changed after it was judged')
            cwd = os.path.join(self.state, 'judge', re.sub(r'[^0-9a-f]', '', str(ref['sha1']))[:16] or 'x')
            os.makedirs(cwd, exist_ok=True)
            open(os.path.join(cwd, 'change.diff'), 'w').write(text)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write('route: judge diff by path failed (%s); diff sent inline\n' % ' '.join(str(exc).split())[:200])
            shown = {k: v for k, v in payload.items() if k != 'diff_file'}
            try:
                shown['diff'] = open(ref['path']).read()
            except Exception:  # noqa: BLE001
                shown['diff'] = ''
            return self.empty, shown
        ref['path'] = 'change.diff'
        out = dict(payload, diff_file=ref)
        cited = self._cite_files(payload.get('contract'), cwd, text)
        if cited:
            out['cited_files'] = cited
        return cwd, out

    # 1.0.245 (TNEG ticket 20261130-141847): the judge's directory held only change.diff, so a spec the contract
    # cites ("copy exactly from docs/SPEC.md") could not be opened and the slice was passed unchecked. Tracked
    # files the contract names are copied in at their repository paths, as they are on disk before the diff.
    # 1.0.247 (TNEG ticket 20261130-145741): "build on tneg_fmt.bits, .records and .layout" named modules, not files,
    # and those modules were uncommitted (applied from an earlier slice), so the judge still could not read them.
    # Now: files git does not ignore count (untracked too, as the route worktree sees them), dotted module names
    # resolve to a/b.py or a/b/__init__.py (".x" against the last package named), and modules the diff's own
    # Python import lines name are cited too.
    CITE_MAX_FILES, CITE_MAX_BYTES, CITE_TOTAL_BYTES = 12, 256 * 1024, 1024 * 1024
    _MOD = r'[A-Za-z_]\w*'

    @classmethod
    def _module_paths(cls, dotted):
        parts = dotted.split('.')
        return ['/'.join(parts) + '.py', '/'.join(parts) + '/__init__.py']

    @classmethod
    def _contract_modules(cls, text):
        """Dotted module names in the contract text, a leading-dot name joined to the last package named before it."""
        out, package = [], None
        for m in re.finditer(r'(?<![\w/.-])(\.?%s(?:\.%s)*)(?![\w/-])' % (cls._MOD, cls._MOD), text):
            name = m.group(1)
            if name.startswith('.'):
                if package and '.' not in name[1:]:
                    out.append(package + name)
                continue
            if '.' not in name or re.search(r'\.(py|md|txt|json|toml|ya?ml|cfg|ini|rs|js|ts|sh)$', name):
                continue
            out.append(name)
            package = name.rsplit('.', 1)[0]
        return out

    @classmethod
    def _diff_modules(cls, diff):
        """(dotted name, file dir) for each module an added Python import line in the diff names."""
        out, where = [], ''
        for line in (diff or '').splitlines():
            if line.startswith('+++ '):
                path = line[4:].strip()
                path = path[2:] if path.startswith('b/') else path
                where = os.path.dirname(path) if path.endswith('.py') else None
                continue
            if where is None or not line.startswith('+') or line.startswith('+++'):
                continue
            src = line[1:].strip()
            m = re.match(r'from\s+(\.*)(%s(?:\.%s)*)?\s+import\s+(.+)' % (cls._MOD, cls._MOD), src)
            if m:
                dots, mod, names = m.group(1), m.group(2), m.group(3)
                base = where
                for _ in range(max(len(dots) - 1, 0)):
                    base = os.path.dirname(base)
                prefix = (base.replace('/', '.') + '.') if dots and base else ''
                if mod:
                    out.append(prefix + mod)
                if dots or mod:   # "from pkg import mod" may name submodules
                    for n in re.findall(cls._MOD, names.split('#')[0].replace(' as ', ',  ')):
                        out.append(prefix + (mod + '.' if mod else '') + n)
                continue
            m = re.match(r'import\s+(.+)', src)
            if m:
                for part in m.group(1).split('#')[0].split(','):
                    name = part.strip().split(' ')[0]
                    if re.fullmatch(r'%s(?:\.%s)*' % (cls._MOD, cls._MOD), name):
                        out.append(name)
        return out

    def _cite_files(self, contract, cwd, diff=''):
        try:
            text = json.dumps(contract)
            names = {m.rstrip('.') for m in re.findall(r'[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]+', text)}
            names = sorted(n for n in names if '..' not in n.split('/') and not n.startswith('/'))
            modules = []
            flat = re.sub(r'\\[nrt"\\]', ' ', text)
            for dotted in self._contract_modules(flat) + self._diff_modules(diff):
                for path in self._module_paths(dotted.lstrip('.')):
                    if path not in names and path not in modules:
                        modules.append(path)
            if not names and not modules:
                return []
            known = set(self.git('ls-files', '-z', '--cached', '--others', '--exclude-standard', '--',
                                 *(names + modules)).split('\0')) - {''}
        except Exception:  # noqa: BLE001  - a citation copy never takes the judge down
            return []
        cited, total = [], 0
        for name in names + modules:
            if name not in known or name in cited or len(cited) >= self.CITE_MAX_FILES:
                continue
            src = os.path.join(self.root, name)
            try:
                if os.path.islink(src) or not os.path.isfile(src):
                    continue
                if not os.path.realpath(src).startswith(self.root + os.sep):
                    continue
                size = os.path.getsize(src)
                if size > self.CITE_MAX_BYTES or total + size > self.CITE_TOTAL_BYTES:
                    continue
                dst = os.path.join(cwd, name)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copyfile(src, dst)
            except OSError:
                continue
            total += size
            cited.append(name)
        return sorted(cited)

    def _client_call(self, provider, model_id, effort, payload, cwd, edit, prompt):
        cmd, env = self.command(provider, model_id, effort, payload, cwd)
        started = time.time()
        watch = {'idle': self.idle} if edit and self.idle and self.run is run_proc else {}
        if watch and provider == G:
            watch['dead'] = lambda: agy_dead(cwd, started)
            watch['progress'] = lambda: agy_progress(cwd, started)
        over = _make_claude_over(payload, model_id) if provider == A and self.run is run_proc else None
        if over is not None:
            watch['over'] = over
            if self.pause_gate is not None and payload.get('claude_pause_left'):
                watch['pause'] = self._pause_in_call
        code, out, err = self.run(cmd, '' if provider == G else prompt, env, cwd, self.timeouts[1 if edit else 0],
                                  **watch)
        stall, lost = '', (0, 0)
        if provider == G and code == 124:     # agy prints nothing until it answers: its transcript says why
            stall = self.agy_stall(cwd, started)
            err = (err or '') + '; ' + stall
            lost = (getattr(stall, 'tokens_in', 0), getattr(stall, 'tokens_out', 0))
            if sum(lost) and self.health is not None:
                self.health.add_tokens(G, model_id, sum(lost))
            if STREAM_RE.search(getattr(stall, 'provider_text', stall)):
                failure = ProviderError('transient', err.lstrip('; ')[:1500])
                failure.tokens_in, failure.tokens_out = lost
                self.save_health()
                raise failure
        spent = {}
        if provider == O:
            try:
                spent = self.codex_spent(codex_thread(out), started, 'route:' + self.run_id) or {}
            except Exception:   # the count must not take the call down  # noqa: BLE001
                spent = {}
        try:
            # the partial output of a timeout is not an answer and is not read for limit words
            result = parse(provider, model_id, code, '' if code == 124 else out, err)
            if spent.get('input_tokens', 0) > result['tokens_in']:     # turns that never completed
                result.update(tokens_in=spent['input_tokens'], tokens_out=spent.get('output_tokens', 0))
            return result
        except ProviderError as failure:
            # bug 1.0.246 (oni): a stopped agy call counted its transcript tokens in tokens_by_provider but the
            # call row said 0 tokens; the failure carries them now, as the stream-error path already did
            if provider == G and sum(lost) and not (getattr(failure, 'tokens_in', 0) or getattr(failure, 'tokens_out', 0)):
                failure.tokens_in, failure.tokens_out = lost
            spent_lost = spent.get('input_tokens', 0) + spent.get('output_tokens', 0)
            if spent_lost and self.health is not None:
                self.health.add_tokens(O, model_id, spent_lost)
            if provider == A:
                claude_tokens = _claude_stream_tokens(out)
                if code == 124 or claude_tokens:
                    failure.info['claude_tokens'] = int(claude_tokens)
            raise
        finally:
            self.save_health()


# ---- the headless driver ----

def _tested(eng, test_cmd):
    code, log = eng.shell(test_cmd)
    verdict = eng.triage(code, log, test_cmd)
    if verdict['status'] == 'flaky':
        code, log = eng.shell(test_cmd)
        verdict = eng.triage(code, log, test_cmd)
    return dict(verdict, exit=code)


def trivial(eng, item, test_cmd):
    """The conductor implements a trivial one-file change itself, on its own chain, with no workers."""
    sid = item['id']
    out = {'slice_id': sid, 'status': 'failed', 'attempts': 1, 'review': None, 'defects': []}
    used, _ = eng.call('conductor', route.agent_candidates('conductor'), {'task': 'implement', 'contract': item})
    out.update(author=used['model'], models=[used['model']])
    change = eng.diff(item)
    stray = route.outside_owned(change['files'], item.get('files_owned', []))
    if stray:
        return dict(out, defects=['wrote outside files_owned: ' + ', '.join(stray)])
    frame = None
    if test_cmd:
        verdict = _tested(eng, test_cmd)
        frame = verdict.get('frame')
        out['tests'] = {'cmd': test_cmd, 'status': verdict['status'], 'exit': verdict.get('exit')}
        if verdict['status'] != 'pass':
            return dict(out, defects=['tests: ' + verdict['status']])
    else:
        out['tests'] = {'cmd': None, 'status': 'none'}
    review, defects, judge = eng.judge(used['provider'], item, 'trivial', change['text'], frame, diff_ref=change)
    out.update(judge=judge, goal=item.get('goal'), files=list(change['files']),   # bug 1.0.205: merge note facts
               nits=list(getattr(eng, 'last_nits', None) or []))
    eng.ledger.verdicts.append({'slice': sid, 'attempt': 1, 'verdict': review, 'judge': judge})
    if review == 'unverified' and not test_cmd:        # nothing has checked this change
        return dict(out, review=review, defects=[route.UNVERIFIED])
    return dict(out, review=review, defects=defects, status='done' if review in ('pass', 'unverified') else 'failed')


# An absolute or home path: at the start or after a separator, so URLs ("https://x/y") and ratios ("1/2") are not paths.
_ABS_PATH = re.compile(r"""(?<![^\s'"=(`])((?:~|/)/?[\w.~-][^\s'"`;,)]*)""")
_PLAN_FIELDS = ('goal', 'acceptance', 'files_owned', 'invariants')
_CONDUCTOR_ONLY = re.compile(r'\s*(capture|screenshot|owner)\b', re.I)
_FORBIDS = re.compile(r"\b(never|nothing|not|no|don't|do not|outside)\b", re.I)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _strings(v)


# Top-level directories that make "/x/y" a filesystem path. 2026-11-20: "/upload/image" (an HTTP
# endpoint in an acceptance line) was refused as a path outside the repository.
_FS_TOPS = {'bin', 'boot', 'dev', 'etc', 'home', 'lib', 'media', 'mnt', 'opt', 'proc', 'root', 'run', 'sbin', 'srv',
            'sys', 'tmp', 'usr', 'var', 'workspace', 'workspaces', 'Users', 'Volumes'}


def _fs_top(raw):
    """True when the absolute text starts with a real top-level directory (known, or present on this machine)."""
    top = raw.lstrip('/').split('/', 1)[0]
    return bool(top) and (top in _FS_TOPS or os.path.isdir('/' + top))


def plan_path_problems(plan, root):
    """Brief gate (a), no model: a path a worker in a worktree of ROOT can never reach (owner 2026-11-20)."""
    root = os.path.normpath(root)
    found = []

    def check(where, value):
        for text in _strings(value):
            if _CONDUCTOR_ONLY.match(text) or _FORBIDS.search(text):
                continue        # a check the conductor runs itself, or a rule that keeps the worker away from the path
            for m in _ABS_PATH.finditer(text):
                raw = m.group(1).rstrip('.:')
                if (raw.startswith('~') and not raw.startswith('~/')) or (raw[0] == '/' and raw.count('/') < 2):
                    continue        # ~user text or a slash command such as /compact
                if raw[0] == '/' and not _fs_top(raw):
                    continue        # an HTTP endpoint such as /upload/image: no such top-level directory
                full = os.path.normpath(os.path.expanduser(raw))
                if full != root and not full.startswith(root + os.sep):
                    found.append('%s: %s is outside the repository root %s; use a path relative to it'
                                  % (where, raw, root))
    check('plan invariants', plan.get('invariants'))
    for item in plan.get('slices') or []:
        for field in _PLAN_FIELDS:
            check('slice %s %s' % (item.get('id'), field), item.get(field))
        for rel in _owned_rel(root, item.get('files_owned')):
            p = _stray(root, rel)
            if p:
                found.append('slice %s files_owned: %s' % (item.get('id'), p))
    return found


def _owned_rel(root, files):
    """files_owned entries as paths relative to root: an absolute path inside root is made relative; a path outside
    root, a '..' path and the whole tree ('.') are left to the other gates."""
    root, rels = os.path.normpath(root), []
    for f in files or []:
        if not isinstance(f, str) or not f.strip():
            continue
        full = os.path.normpath(os.path.join(root, os.path.expanduser(f)))
        if full.startswith(root + os.sep):
            rels.append(os.path.relpath(full, root))
    return rels


def pause_prompt(rec):
    """The owner's prompt for a token pause (stderr and pause.json say the same)."""
    prev = rec.get('previous') or {}
    lines = ['route: PAUSED run %s: slice %s attempt %s (%s %s) used %s tokens, the pause is at %s'
             % (rec.get('run'), rec.get('slice'), rec.get('attempt'), rec.get('model'), rec.get('effort') or '',
                '{:,}'.format(int(rec.get('tokens') or 0)), '{:,}'.format(int(rec.get('threshold') or 0))),
             '  doing: %s; %s s into the attempt' % (rec.get('phase'), rec.get('elapsed_s', '?')),
             '  changed so far: %s (%s lines)' % (', '.join(rec.get('files') or []) or 'unknown until the call ends',
                                                  rec.get('actual_lines', '?')),
             '  previous attempt defects: %s' % ('; '.join(str(d) for d in prev.get('defects') or []) or 'none'),
             '  approve (go on, same process, worktree and context): %s' % rec.get('approve'),
             '  decline (stop the run cleanly): %s' % rec.get('decline'),
             '  no answer in %d min is a decline; state: %s' % (int(rec.get('wait_s') or 0) // 60,
                                                              rec.get('worktree') or 'no worktree yet')]
    return '\n'.join(lines) + '\n'


def pause_answer(state, run_id, decision, threshold=None):
    """./hx route approve|decline: write runs/<run>/pause-decision.json for a run that is paused. Error text or None."""
    run_dir = os.path.join(state, 'runs', os.path.basename(run_id))
    try:
        with open(os.path.join(run_dir, 'pause.json')) as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return 'route: run %s is not paused (no pause.json)' % run_id
    if rec.get('status') != 'paused':
        return 'route: run %s is not paused (pause.json status %s)' % (run_id, rec.get('status'))
    ans = {'decision': decision, 'at': time.time()}
    if threshold is not None:
        ans['threshold'] = threshold
    write_json_atomic(os.path.join(run_dir, 'pause-decision.json'), ans)
    return None


def slice_new_files(root, files):
    """How many owned paths do not exist yet (new files: their size is not known before the attempt). Never raises."""
    try:
        return sum(1 for rel in _owned_rel(root, files) if not os.path.exists(os.path.join(root, rel)))
    except Exception:   # noqa: BLE001
        return 0


def estimate_report(runs_dir):
    """route.accuracy_text over every runs/<id>/report.json under runs_dir (read-only; unreadable reports are
    skipped like old ones without estimate fields)."""
    reports = []
    for path in sorted(glob.glob(os.path.join(runs_dir, '*', 'report.json'))):
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data.setdefault('run', os.path.basename(os.path.dirname(path)))
            reports.append(data)
    return route.accuracy_text(route.estimate_accuracy(reports))


def slice_file_bytes(root, files):
    """Total size in bytes of the existing regular files among files (relative to root). Missing files, directories
    and unreadable files count 0; never raises."""
    total = 0
    try:
        rels = _owned_rel(root, files)
    except Exception:
        return 0
    for rel in rels:
        try:
            path = os.path.join(root, rel)
            if os.path.isfile(path) and os.access(path, os.R_OK):
                total += os.path.getsize(path)
        except Exception:
            continue
    return total


def _nested_repo(root, rel):
    """The nested repository (relative dir) that holds rel below root, or None. Its files are not in the worktree."""
    parts = [p for p in os.path.normpath(rel).split(os.sep) if p not in ('', '.')]
    for n in range(1, len(parts) + 1):
        d = os.path.join(root, *parts[:n])
        if os.path.exists(os.path.join(d, '.git')):
            return os.path.join(*parts[:n])
        if not os.path.isdir(d):
            return None
    return None


def out_of_tree(root, texts, owned=()):
    """Paths the route worktree snapshot cannot hold: a path named in texts inside a nested repository, or an owned
    file that is git-ignored or in a nested repository. A bug: a slice in the ignored nested repo
    sub-repo/ ran router, planner twice and a worker on an empty tree, then asked for a model fallback; it is
    refused at intake, before any paid call. A request may name an ignored path only to read or run it."""
    root = os.path.normpath(root)
    cands = []
    for text in texts:
        text = str(text or '')
        for m in _ABS_PATH.finditer(text):
            full = os.path.normpath(os.path.expanduser(m.group(1).rstrip('.:')))
            if full.startswith(root + os.sep):
                cands.append(os.path.relpath(full, root))
        for tok in _PATHLIKE.findall(text):
            rel = os.path.normpath(tok[2:] if tok.startswith('./') else tok)
            if rel.startswith(('..', '/')) or rel == '.' or not os.path.exists(os.path.join(root, rel.split(os.sep)[0])):
                continue
            if '/' in tok or _nested_repo(root, rel) == rel:   # 'sub-repo/' tokenises as the bare name
                cands.append(rel)
    found = [p for p in (_stray(root, rel, ignored=False) for rel in dict.fromkeys(cands)) if p]
    return found + [p for p in (_stray(root, rel) for rel in owned) if p and p not in found]


def _stray(root, rel, ignored=True):
    nested = _nested_repo(root, rel)
    if nested:
        return '%s is inside the nested repository %s/, which the route worktree does not hold' % (rel, nested)
    if ignored and os.path.isdir(root):
        try:
            hit = subprocess.run(['git', 'check-ignore', '-q', '--', rel], cwd=root, capture_output=True,
                                 timeout=20).returncode == 0
        except (OSError, ValueError, subprocess.SubprocessError):
            hit = False     # no git, or a NUL byte in a planner path: not proven ignored
        if hit:
            return '%s is git-ignored, so the route worktree does not hold it' % rel
    return None


def owned_files(root, item):
    """The first lines of each owned file, for the brief check (gate b). A missing file is a new one."""
    files = []
    for rel in (item.get('files_owned') or [])[:route.BRIEF_FILES]:
        full = os.path.join(root, rel)
        try:
            with open(full, errors='replace') as f:
                text = f.read(route.BRIEF_FILE_CHARS)
                cut = bool(f.read(1))
        except (OSError, IsADirectoryError):
            text, cut = ('(new file)' if not os.path.exists(full) else '(not readable)'), False
        # A cut file shows only its start: the check must not call a symbol absent that lies past the cut
        # (bug: s9 brief check said console_test.mjs has no scout block; it is at line 252, past the cut).
        files.append(dict({'path': rel, 'text': text}, **({'truncated': True} if cut else {})))
    return files


MAX_REPLANS = 2   # planner re-asks after a failed brief check, all before any worker runs

CONTRACT_ID = re.compile(r'\s*slice\s+([A-Za-z]{1,4}\d+[A-Za-z]?)\b', re.I)   # s6, S12, p2a; not "slice the"


def contract_ids(plan, request):
    """A request that names its slice ("Slice s6 (...): ...") keeps that id in the router's plan, so worktrees, notes
    and the report say s6 in every run (bug 20261124-220317: the same contract was s6 in one run and s1
    in the next, as the planner chose). One slice takes the id; several become s6-s1, s6-s2, ... ."""
    m = CONTRACT_ID.match(request or '')
    slices = plan.get('slices') or []
    if not m or not slices:
        return plan
    cid = m.group(1)
    names = {s.get('id'): cid if len(slices) == 1 else '%s-%s' % (cid, s.get('id')) for s in slices}
    for s in slices:
        s['id'] = names[s.get('id')]
        s['depends_on'] = [names.get(d, d) for d in s.get('depends_on') or []]
    return plan


def check_plan_briefs(eng, root, plan, out):
    """Brief gate (b) on every slice of the plan at once. Returns the problems as 'slice <id>: ...' lines."""
    errors = []
    for item in plan.get('slices') or []:
        problems, note = eng.check_brief(item, plan.get('invariants') or [], plan.get('non_goals') or [],
                                         owned_files(root, item), run_only_files(root, item))
        if note:
            out.setdefault('notes', []).append('slice %s: %s' % (item['id'], note))
        errors += ['slice %s: %s' % (item['id'], p) for p in problems]
    return errors


_PATHLIKE = re.compile(r"[A-Za-z0-9_.~/-]*[A-Za-z0-9_]")


def run_only_files(root, item):
    """Files the brief names that exist in the repository but are not owned: the worker may run or read them.
    The brief check sees them, so a command an acceptance line only runs is not taken for a file to edit."""
    owned = {os.path.normpath(f) for f in item.get('files_owned') or []}
    text = ' '.join(str(item.get(k) or '') for k in ('goal', 'contract')) + ' ' + ' '.join(
        str(a) for a in item.get('acceptance') or [])
    found = []
    for tok in _PATHLIKE.findall(text):
        rel = os.path.normpath(tok[2:] if tok.startswith('./') else tok)
        if (rel in owned or rel in found or rel.startswith(('..', '/')) or rel == '.'
                or ('/' not in tok and '.' not in tok)):
            continue
        if os.path.isfile(os.path.join(root, rel)):
            found.append(rel)
    return found[:route.BRIEF_FILES]


def _preset(plan_path, slice_id=None):
    """One slice of a plan the conductor already has, without its dependencies (they are applied already).
    No slice id: every slice of that plan, in dependency order, still with no router and no planner
    (bug 20261123-025344: --plan without --slice was ignored and the route planner replanned)."""
    plan = json.load(open(plan_path))
    if slice_id is None:
        slices = plan.get('slices') or []
        if not slices:
            raise SystemExit('no slices in %s' % plan_path)
        return {'invariants': plan.get('invariants') or [], 'non_goals': plan.get('non_goals') or [],
                'slices': slices, 'tag': slices[0].get('tag'), 'whole': True}
    item = next((s for s in plan.get('slices') or [] if s.get('id') == slice_id), None)
    if item is None:
        raise SystemExit('no slice %s in %s' % (slice_id, plan_path))
    return {'invariants': plan.get('invariants') or [], 'non_goals': plan.get('non_goals') or [],
            'slices': [item], 'tag': item.get('tag')}


def _opinion(rt, request, decision):
    try:
        route_opinion.note_decision(
            rt.state, rt.run_id, os.path.basename(os.path.abspath(rt.root)),
            request, decision, cfg=route_opinion.config(os.path.join(HERE, 'config.json')))
    except Exception:
        pass


def _owned_sizes(root, files):
    rows = []
    for path in files or []:
        if not isinstance(path, str):
            continue
        full = os.path.join(root, path)
        try:
            size = os.path.getsize(full) if os.path.isfile(full) else None
        except OSError:
            size = None
        rows.append({'path': path, 'size': size})
    return rows


def _log_run_start(rt, log, request, decision, plan):
    first = next((ln for ln in (request or '').splitlines() if ln.strip()), '')
    slices = [{'id': s.get('id'), 'tag': s.get('tag') or decision.get('tag') or 'edit',
               'files_owned': _owned_sizes(rt.root, s.get('files_owned'))}
              for s in (plan.get('slices') or [])]
    log.event('run_start', rt.run_id,
              project=os.path.basename(os.path.abspath(rt.root)),
              request_sha1=brief_hash(request),
              title_sha1=brief_hash(first),
              lane=decision.get('lane'),
              slices=slices)


def _drive(rt, eng, out, request, test_cmd, apply, preset=None, log=None, results=None):
    owned = [f for s in (preset or {}).get('slices') or [] for f in _owned_rel(rt.root, s.get('files_owned'))]
    stray = out_of_tree(rt.root, [request], owned)
    if stray:   # no model fallback for a missing target (a bug)
        return out.update(status='out_of_tree', errors=stray, error=(
            'refused before any model call: run this slice in that repository (its own ./hx route run) or with '
            'the worker agent; no model fallback applies'))
    fingerprint = rt.fingerprint()
    if preset:      # a slice of the conductor's plan: no router, no second planner that splits it again
        decision = out['decision'] = {'lane': 'hard', 'tag': preset.get('tag') or 'edit', 'needs_plan': True,
                                      'why': 'preset slice'}
    else:
        decision = out['decision'] = eng.route(request, fingerprint)
    _opinion(rt, request, decision)
    if results is None:
        results = {}
    if log is None:
        log = RouteLog(getattr(rt, 'log_path', None))
    done = []
    if decision['needs_plan']:
        if preset:
            # The request text goes into the slice, so the brief check, the worker and the judge all see it
            # (a bug: the measured numbers in the request never reached the worker).
            extra = {'conductor_request': request.strip()} if (request or '').strip() else {}
            plan = {'invariants': preset.get('invariants') or [], 'non_goals': preset.get('non_goals') or [],
                    'slices': [dict(s, **extra) if preset.get('whole') else dict(s, depends_on=[], **extra)
                               for s in preset['slices']]}   # one slice: its deps are applied already
            errors = route.validate_plan(plan)
        else:
            # The router's own planner wrote the plan: a path problem in it is re-asked, and one left after the
            # retries is the planner's (plan_rejected), never a defect of the caller's brief
            # (a bug).
            plan, errors = eng.plan(request, fingerprint, check=lambda p: plan_path_problems(p, rt.root))
        replans = 0
        out['plan'] = plan
        if errors:
            return out.update(status='plan_rejected', errors=errors)
        problems = plan_path_problems(plan, rt.root)
        if problems:
            return out.update(status='brief_defect', errors=problems)
        # Every slice's brief is checked before any worker runs (bug 20261123-165020: s3's acceptance
        # line had a NameError, found only after s1 and s2 had run, ~230k tokens, and the run ended with nothing).
        while True:
            errors = check_plan_briefs(eng, rt.root, plan, out)
            if not errors:
                break
            if preset:
                return out.update(status='brief_defect', errors=errors)
            # The router's own planner wrote these slices: a failed brief check is the planner's fault, so the plan
            # is re-asked with the faults (no slice has run yet); one left after that is plan_rejected, never a
            # defect of the caller's brief (a bug: an owned file left out of files_owned).
            if replans >= MAX_REPLANS:
                return out.update(status='plan_rejected', errors=errors)
            replans += 1
            out.setdefault('notes', []).append('replanned after the brief check: ' + '; '.join(errors))
            plan, errors = eng.plan(request, fingerprint, check=lambda p: plan_path_problems(p, rt.root),
                                    rejected=errors)
            out['plan'] = plan
            if errors:
                return out.update(status='plan_rejected', errors=errors)
            problems = plan_path_problems(plan, rt.root)
            if problems:
                return out.update(status='plan_rejected', errors=problems)
        if not preset:
            contract_ids(plan, request)
        _log_run_start(rt, log, request, decision, plan)
        while True:
            ready = route.ready_slices(plan, done, [], cap=4, skip=results)
            if not ready:
                break
            item = ready[0]
            # The caller's --test is written for the whole request. When the router's own planner splits it, an
            # earlier slice owns only part of the files the test needs (a bug: s1 wrote
            # one file of three, the test found 0 tests, exit 5, and the run was blamed on the brief). Each slice
            # builds on the ones accepted before it, so the test runs on the last slice; the judge checks the others.
            last = (preset and not preset.get('whole')) or len(done) + 1 == len(plan['slices'])
            res = results[item['id']] = eng.run_slice(item, decision['lane'], plan.get('invariants') or [],
                                                      plan.get('non_goals') or [], test_cmd if last else None,
                                                      test_deferred=bool(test_cmd) and not last)
            if res['status'] == 'done':
                rt.accept(item['id'])
                done.append(item['id'])
            if res['status'] == 'declined':     # RES-36 item 15: the owner said stop at the token pause
                break
    else:
        _, reply = eng.call_agent('conductor', {'task': 'contract', 'request': request, 'fingerprint': fingerprint})
        item = route._json(reply['text'])
        plan = out['plan'] = {'invariants': [], 'non_goals': [], 'slices': [item]}
        if not isinstance(item, dict) or not item.get('id') or not item.get('files_owned') or route.validate_plan(plan):
            return out.update(status='plan_rejected', errors=['the conductor returned no valid one-slice contract'])
        contract_ids(plan, request)
        _log_run_start(rt, log, request, decision, plan)
        res = results[item['id']] = trivial(eng, item, test_cmd)
        if res['status'] == 'done':
            rt.accept(item['id'])
            done.append(item['id'])
    # each row carries id as well as slice_id (bug 20261124-220317: report.json .slices[].id was null)
    out['slices'] = [dict(results.get(s['id'], {'slice_id': s['id'], 'status': 'blocked'}), id=s['id'])
                     for s in plan['slices']]
    patch = rt.final_patch()
    if patch:
        out['patch'] = os.path.join(out['dir'], 'final.patch')
        open(out['patch'], 'w').write(patch)
    if any(r.get('status') == 'harness_bug' for r in out['slices']):
        return out.update(status='harness_bug')
    declined = [r for r in out['slices'] if r.get('status') == 'declined']
    if declined:
        return out.update(status='declined', pause=declined[0].get('pause'))
    capped = [r for r in out['slices'] if r.get('status') == 'budget_stop']
    if capped:      # bug 1.0.208: the run's Claude cap stopped a slice; the owner decides what runs next
        return out.update(status='budget_stop', budget=capped[0].get('budget'))
    blamed = [r for r in out['slices'] if r.get('status') == 'brief_defect']
    if blamed:
        return out.update(status='brief_defect', errors=['slice %s: brief defect: %s'
                                                          % (r['slice_id'], r.get('fault')) for r in blamed])
    if len(done) != len(plan['slices']):
        return None
    _, note = eng.call_agent('conductor', {'task': 'merge_note', 'request': request, 'slices': out['slices']})
    out.update(status='done', merge_note=note['text'])
    if apply and patch:
        out['applied'], problem = rt.apply(out['patch'])
        if problem:
            out['apply_error'] = problem
    return None


def _cleanup_on_exit(rt):
    """RES-36: register rt.cleanup for process exit and SIGTERM; returns the function that undoes both."""
    import atexit
    import threading

    def safe():
        try:
            rt.cleanup()
        except Exception:  # noqa: BLE001 - cleanup at exit never raises
            pass
    atexit.register(safe)
    old = None
    if threading.current_thread() is threading.main_thread():
        try:
            def term(signum, frame):
                raise SystemExit(128 + signum)
            old = signal.signal(signal.SIGTERM, term)
        except (ValueError, OSError):
            old = None

    def restore():
        atexit.unregister(safe)
        if old is not None:
            try:
                signal.signal(signal.SIGTERM, old)
            except (ValueError, OSError):
                pass
    return restore


def _drop_claude_shared(eng):
    """Remove this run's entry from the shared Claude total when the run ends (review 1.0.212: it stayed for 6 h)."""
    if getattr(eng, 'claude_shared', None):
        try:
            route.claude_shared_drop(eng.claude_shared, eng.run_id)
        except Exception:   # cleanup must never mask the run outcome  # noqa: BLE001
            pass


def _refusal_hold(eng, out):
    """Owner 2026-11-30: a final refusal (a slice that ended failed, a brief_defect, an intake refusal) holds the
    run (status refusal_hold, exit 9) and every refusal has a record: defect, where, to_pass."""
    if out['status'] in ('out_of_tree', 'brief_defect') and not any(r['kind'] == 'brief_defect' for r in eng.refusals):
        for err in out.get('errors') or []:
            if out['status'] == 'out_of_tree':
                eng.refuse('out_of_tree', None, 0, 'target outside this worktree', err, out.get('error'), by='intake')
            else:
                eng.refuse('brief_defect', None, 0, err, 'the plan or slice brief',
                           'fix the brief or plan as this says and rerun on the same model', by='intake')
    slices = out.get('slices') or []
    failed = [r for r in slices if r.get('status') == 'failed']
    if out['status'] == 'failed' and failed and not any(r.get('status') == 'needs_fallback_approval' for r in slices):
        out['status'] = 'refusal_hold'
        for r in failed:
            if not any(x['slice'] == r['slice_id'] for x in eng.refusals):
                eng.refuse('slice_failed', r['slice_id'], r.get('attempts'), '; '.join(r.get('defects') or [])
                           or 'no attempt passed', 'slice %s' % r['slice_id'],
                           'the owner decides: split, replan or rerun', by='harness')
    out['refusals'] = list(eng.refusals)


def discard(state, argv):
    """./hx route discard RUN --defect D --where W --to-pass T [--slice S] [--attempt N]: the conductor's discard
    of an attempt, recorded in the run's refusals.jsonl; a missing field refuses (owner 2026-11-30)."""
    if not argv or argv[0].startswith('-'):
        return 'usage: ./hx route discard RUN --defect D --where W --to-pass T [--slice S] [--attempt N]'
    opts, rest = {}, argv[1:]
    while rest:
        if len(rest) < 2 or rest[0] not in ('--defect', '--where', '--to-pass', '--slice', '--attempt'):
            return 'route discard: unknown or empty option %s' % rest[0]
        opts[rest[0][2:]], rest = rest[1].strip(), rest[2:]
    missing = [k for k in ('defect', 'where', 'to-pass') if not opts.get(k)]
    if missing:
        return 'route discard refused: missing --%s (owner rule: the exact defect, the file:line or test, ' \
               'and what would make it pass)' % ', --'.join(missing)
    if not route.WHERE_RE.search(opts['where']):
        return 'route discard refused: --where must name a file:line or a test'
    rundir = os.path.join(state, 'runs', os.path.basename(argv[0]))
    if not os.path.isdir(rundir):
        return 'route discard: no run %s' % argv[0]
    eng = route.Engine.__new__(route.Engine)
    eng.refusals, eng.refusal_log = [], os.path.join(rundir, 'refusals.jsonl')
    eng.refuse('discard', opts.get('slice'), opts.get('attempt'), opts['defect'], opts['where'], opts['to-pass'],
               by='conductor')
    return None


PICK_USAGE = 'usage: ./hx route pick options [--row ROW] | show | set | clear'


def pick_path(state):
    return os.path.join(state, 'next_pick.json')


def pick_show(state, now=None):
    """Return the pending valid pick object from state/next_pick.json, or None. Read-only."""
    path = pick_path(state)
    try:
        with open(path) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    _, errors, _ = route.pick_check(raw, now=now)
    return None if errors else raw


def pick_set(state, raw, now=None):
    """Validate and atomically write state/next_pick.json with at=now. Returns (stored_or_None, errors)."""
    now_ts = time.time() if now is None else now
    if isinstance(raw, dict):
        payload = dict(raw)
        if 'v' not in payload:
            payload['v'] = 1
        payload['at'] = now_ts
    else:
        payload = raw
    norm, errors, _ = route.pick_check(payload, now=now_ts)
    if errors:
        return None, errors
    steps = {}
    if norm['planner'] is not None:
        steps['planner'] = {'model': norm['planner']['model'], 'effort': norm['planner']['effort']}
    if norm['worker']:
        steps['worker'] = {str(k): {'model': v['model'], 'effort': v['effort']}
                           for k, v in sorted(norm['worker'].items())}
    if norm['judge'] is not None:
        steps['judge'] = {'model': norm['judge']['model'], 'effort': norm['judge']['effort']}
    stored = {
        'v': 1,
        'at': now_ts,
        'typed': 'fallback' if norm['typed'] else '',
        'row': norm['row'],
        'steps': steps,
    }
    write_json_atomic(pick_path(state), stored)
    return stored, []


def pick_clear(state):
    """Delete state/next_pick.json if present."""
    try:
        os.unlink(pick_path(state))
    except FileNotFoundError:
        pass


def take_pick(state, now=None):
    """Read and delete state/next_pick.json once, re-running route.pick_check.
    Returns (normalized_pick_or_None, dropped_note_or_None)."""
    path = pick_path(state)
    try:
        with open(path) as fh:
            text = fh.read()
    except FileNotFoundError:
        return None, None
    except OSError as err:
        try:
            os.unlink(path)
        except OSError:
            pass
        return None, {'step': 'file', 'reason': 'invalid', 'detail': str(err)}
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    try:
        raw = json.loads(text)
    except ValueError as err:
        return None, {'step': 'file', 'reason': 'invalid', 'detail': 'invalid JSON: %s' % err}
    norm, errors, _ = route.pick_check(raw, now=now)
    if errors:
        reason = 'expired' if errors == ['expired'] else 'invalid'
        return None, {'step': 'file', 'reason': reason, 'detail': '; '.join(errors)}
    return norm, None


def _picks_report(eng, picks, pick_dropped):
    plog = getattr(eng, 'pick_log', None) or {}
    applied = list(plog.get('applied') or [])
    dropped = ([pick_dropped] if pick_dropped else []) + list(plog.get('dropped') or [])
    typed = bool(picks.get('typed')) if isinstance(picks, dict) else False
    return {'applied': applied, 'dropped': dropped, 'typed': typed}


def drive(rt, request, test_cmd=None, apply=False, preset=None):
    """One request through the loop of the spec. Returns the outcome with the session report."""
    t0 = time.monotonic()
    log = RouteLog(getattr(rt, 'log_path', None))
    picks, pick_dropped = take_pick(rt.state)
    results = {}
    out = {}
    eng = None

    def on_attempt(rec):
        sid = rec.get('slice')
        slices = (out.get('plan') or {}).get('slices') or []
        item = next((s for s in slices if s.get('id') == sid), None)
        goal = route._slice_text(item) if item is not None else ''
        fields = {k: v for k, v in rec.items() if k not in ('event', 'run', 'ts', 'v', 'name')}
        fields['brief_sha1'] = brief_hash(goal)
        log.event('attempt', rt.run_id, **fields)
        try:
            partial = dict(out)
            partial['status'] = 'running' if (not slices or len(results) < len(slices)) else out.get('status', 'running')
            partial['slices'] = [dict(row, id=row.get('id', row.get('slice_id'))) for row in results.values()]
            partial['report'] = eng.report()
            partial['evidence'] = list(rt.evidence)
            partial['picks'] = _picks_report(eng, picks, pick_dropped)
            partial['partial'] = True
            write_json_atomic(out['report_path'], partial)
        except Exception:   # noqa: BLE001 - a partial report write error never raises or changes a run outcome
            pass

    def on_pause(kind, info):     # RES-36 item 15: route_log and the report show the pause while it waits
        log.event('token_pause', rt.run_id, kind=kind, slice=info.get('slice'), attempt=info.get('attempt'),
                  tokens=info.get('tokens'), threshold=info.get('threshold'), phase=info.get('phase'),
                  model=info.get('model'), new_threshold=info.get('new_threshold'),
                  why=(info.get('answer') or {}).get('why'))
        try:
            partial = dict(out, status='paused' if kind == 'paused' else 'running', partial=True,
                           slices=[dict(row, id=row.get('id', row.get('slice_id'))) for row in results.values()],
                           report=eng.report() if eng is not None else None)
            if kind == 'paused':
                partial['pause'] = info
            if out.get('report_path'):
                write_json_atomic(out['report_path'], partial)
        except Exception:   # noqa: BLE001 - a report write error never changes the run
            pass

    rt.pause_hook = on_pause
    eng = rt.engine(on_attempt=on_attempt, picks=picks)
    rt._ledger_calls = lambda: eng.ledger.calls
    # RES-36 warm worktrees: trees are removed on any exit. SIGINT already unwinds through the finally below; SIGTERM
    # is turned into SystemExit so it does too; atexit covers an exit outside drive; SIGKILL: the next run's sweep.
    restore = _cleanup_on_exit(rt)
    out.update({'status': 'failed', 'request': request, 'run': rt.run_id, 'dir': os.path.join(rt.state, 'runs', rt.run_id),
                'slices': [], 'merge_note': None, 'applied': False, 'patch': None,
                'unavailable': dict(rt.unavailable, **(rt.off or {}))})
    out['report_path'] = os.path.join(out['dir'], 'report.json')
    os.makedirs(out['dir'], exist_ok=True)
    rt.evidence_dir = out['dir']
    # owner 2026-11-29: per-slice worker notes, kept for the whole run, outside every worktree; removed at run end
    eng.notes_dir = os.path.join(out['dir'], 'cache')
    # owner 2026-11-29/30 (refusal notice): one record per refusal; a final refusal holds the run
    eng.refusal_log = os.path.join(out['dir'], 'refusals.jsonl')
    try:
        _drive(rt, eng, out, request, test_cmd, apply, preset, log=log, results=results)
    except route.QuotaStop:
        out['status'] = 'quota_stop'
    except route.BudgetStop as stop:    # bug 1.0.208: a planner call on Claude would pass the run's Claude cap
        out.update(status='budget_stop', budget=stop.info, error=str(stop))
    except SpendPause as err:
        out.update(status='spend_pause', error=str(err))
    except route.HarnessBug as bug:     # a router, planner or judge call that never reached its model
        out.update(status='harness_bug', harness_bug=bug.info, error=str(bug))
    except route.FallbackHeld as held:  # bug 1.0.85: a router or planner hold crashed the run
        out.update(status='needs_fallback_approval', fallback=held.info,
                   error='%s held: %s -> %s (%s)' % (held.info.get('agent'), held.info.get('from'),
                                                     held.info.get('to'), held.info.get('reason')))
    except (route.NoModel, ProviderError, RuntimeError) as err:
        out.update(status='stopped', error='%s: %s' % (type(err).__name__, err))
    except Exception as err:        # a defect in the harness or an answer no code expected: still leave a report
        out.update(status='crashed', error='%s: %s' % (type(err).__name__, err), traceback=traceback.format_exc())
    finally:
        _drop_claude_shared(eng)
        shutil.rmtree(eng.notes_dir, ignore_errors=True)
        rt.cleanup()
        rt.save_health()
        restore()
    _refusal_hold(eng, out)
    out['report'] = eng.report()
    out['evidence'] = list(rt.evidence)
    out['picks'] = _picks_report(eng, picks, pick_dropped)
    write_json_atomic(out['report_path'], out)
    totals = {'fresh': 0, 'cached': 0, 'out': 0}
    for row in (out['report'].get('tokens_split') or {}).values():
        for key in totals:
            totals[key] += int(row.get(key) or 0)
    wall_s = round(time.monotonic() - t0, 3)
    log.event('run_end', rt.run_id,
              status=out['status'],
              slices_done=sum(1 for s in out.get('slices') or [] if s.get('status') == 'done'),
              tokens=totals,
              wall_s=wall_s,
              wall_seconds=wall_s)
    if picks is not None or pick_dropped is not None:
        log.event('pick', rt.run_id,
                  row=picks.get('row') if isinstance(picks, dict) else None,
                  typed=out['picks']['typed'],
                  applied=out['picks']['applied'],
                  dropped=out['picks']['dropped'])
    if apply and out.get('applied'):
        log.event('applied', rt.run_id, how='auto')
    try:
        route_opinion.note_outcome(rt.state, rt.run_id, out, cfg=route_opinion.config(os.path.join(HERE, 'config.json')))
    except Exception:
        pass
    return out


FALLBACK_MINUTES = 30


def fallback_approved(path, now=None):
    """The owner approved model fallbacks and the approval has not run out (owner 2026-11-20: about 30 minutes)."""
    try:
        until = float(json.load(open(path)).get('until') or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return False
    return (time.time() if now is None else now) < until


def allow_fallback(path, minutes=FALLBACK_MINUTES, now=None):
    """Owner only (the guard denies it to the model): approve fallbacks for the next minutes. Returns the expiry."""
    until = (time.time() if now is None else now) + minutes * 60
    os.makedirs(os.path.dirname(path), exist_ok=True)
    json.dump({'until': until, 'minutes': minutes}, open(path, 'w'))
    return until


def exit_code(out):
    slices = out.get('slices') or []
    if any(s.get('status') == 'harness_bug' for s in slices):
        return 7
    if any(s.get('status') == 'needs_fallback_approval' for s in slices):
        return 5
    return {'done': 0, 'quota_stop': 3, 'spend_pause': 4, 'needs_fallback_approval': 5, 'brief_defect': 6,
            'out_of_tree': 6, 'harness_bug': 7, 'budget_stop': 8,
            'refusal_hold': 9, 'declined': 10}.get(out['status'], 1)


def _real_runtime(root=None):
    try:
        cfg = (json.load(open(os.path.join(HERE, 'config.json'))).get('route') or {})
    except (OSError, ValueError):
        cfg = {}
    return Runtime(root=root or ROOT, launch=lambda exe: _codex().launch(), private=cfg.get('private', []),
                   timeouts=(cfg.get('timeout', 600), cfg.get('timeout_worker', 1800)),
                   idle=cfg.get('timeout_worker_idle', 600), claude_cap=cfg.get('claude_cap', route.CLAUDE_CAP),
                   self_check=cfg.get('self_check', False),
                   warm_worktrees=cfg.get('warm_worktrees', True),
                   sweep_hours=cfg.get('worktree_sweep_hours', WARM_SWEEP_HOURS),
                   attempt_pause=attempt_pause_setting(cfg, os.environ),
                   attempt_warn=cfg.get('attempt_token_warn', route.ATTEMPT_TOKEN_WARN),
                   pause_wait=int(float(cfg.get('pause_wait_hours', PAUSE_WAIT_S / 3600)) * 3600))


def attempt_pause_setting(cfg, environ):
    """RES-36 item 15: the per-attempt token pause. env HX_ATTEMPT_TOKEN_PAUSE wins over config
    route.attempt_token_pause, else route.ATTEMPT_TOKEN_PAUSE; 0 turns the pause off (None)."""
    raw = environ.get('HX_ATTEMPT_TOKEN_PAUSE')
    if raw is None or not str(raw).strip().isdigit():
        raw = cfg.get('attempt_token_pause', route.ATTEMPT_TOKEN_PAUSE)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = route.ATTEMPT_TOKEN_PAUSE
    return value if value > 0 else None


def _summary(out):
    report = out['report']
    lines = ['route %s: %s' % (out['run'], out['status'])]
    if out['status'] == 'declined' and isinstance(out.get('pause'), dict):     # RES-36 item 15
        p = out['pause']
        lines.append('  TOKEN PAUSE DECLINED: slice %s attempt %s (%s) at %s tokens, pause %s: %s' % (
            p.get('slice'), p.get('attempt'), p.get('model'), p.get('tokens'), p.get('threshold'), p.get('why')))
    if out.get('error'):
        lines.append('  ' + out['error'])
    for provider, why in out['unavailable'].items():
        lines.append('  not available: %s (%s)' % (provider, why))
    for item in out['slices']:
        lines.append('  slice %s: %s, attempts %s, models %s, review %s%s' % (
            item['slice_id'], item['status'], item.get('attempts', 0), ','.join(item.get('models', [])) or '-',
            item.get('review'), ('; ' + '; '.join(item['defects'])) if item.get('defects') else ''))
        if item.get('judge_lab') == 'same':   # 1.0.214: no other lab on, Claude judged a Claude change
            lines.append('    judge: Claude (no other lab on)')
        if item.get('nits'):   # bug 1.0.207: non-blocking judge notes; the slice passed, the conductor may fix them
            lines.append('    nits (not blocking): ' + '; '.join(item['nits']))
        if item.get('judge_rejects'):              # fix 3 (1.0.249): each judge rejection handed the slice on
            lines.append('    judge handoffs: %d (each rejection went to the next model with the reasons)'
                         % item['judge_rejects'])
        if item.get('size_note'):                  # RES-36 token fix 2: a flag, never a cap
            lines.append('    size note: raw estimate %s tokens (>= %s): large owned files; consider splitting the '
                         'slice by file' % (item['size_note'].get('estimate_raw'), item['size_note'].get('threshold')))
        if item.get('route_reason') == 'estimate_over_cap':
            est = item.get('estimate') or {}
            lines.append('    routed: estimate_over_cap (estimate %s weighted / %s raw Claude tokens over the cap '
                         'left; Sol first, no fallback ask)' % (est.get('weighted'), est.get('raw')))
    for item in out['slices']:
        if item.get('status') == 'harness_bug':
            bug = item.get('harness_bug') or {}
            lines.append('  HARNESS BUG: slice %s: %s was refused a tool (%s). This is a harness bug, not a model '
                         'failure (owner 2026-11-21): file it with ./hx harness-bug, fix it in templates/, rerun on '
                         'the same model. No fallback.' % (item['slice_id'], bug.get('model'), bug.get('detail')))
    # owner 2026-11-23: a worker that went silent with zero tokens was rerun and reported as a model
    # failure; the session filed no harness bug until the owner said so. The run names it and gives the command.
    for call in report['calls']:
        if STREAM_RE.search(str(call.get('error') or '')) and 'rerun on the same model' not in str(call.get('error')):
            # the reruns carry 'at'; the last EOF is the raised error and has none, so it is counted, not timed.
            # Only this agent's reruns before this call: other slices on the same model are not mixed in.
            eofs = [c.get('at') for c in report['calls'][:report['calls'].index(call)]
                    if c.get('stream_eof') and c.get('model') == call.get('model')
                    and c.get('agent') == call.get('agent')][-2:]
            lines.append('  PROVIDER STREAM ERROR: worker %s lost its model stream %d times (reruns at %s, then the '
                         'last one) (%s). Not a harness bug and not a token cap: split the slice by file (one slice '
                         'per large owned file, implementation apart from tests) so each reply is smaller, then rerun '
                         'on %s.'
                         % (call.get('model'), len(eofs) + 1,
                            ', '.join(time.strftime('%H:%M:%S', time.localtime(t)) for t in eofs if t) or 'none',
                            str(call.get('error'))[:300], call.get('model')))
            break
        if call.get('tokens') == 0 and 'no output and no file change' in str(call.get('error') or ''):
            lines.append('  HARNESS BUG CANDIDATE: worker %s went silent with 0 tokens (%s). File it now, before any '
                         'rerun: ./hx harness-bug "route run: %s worker silent with zero tokens" --detail "run %s: '
                         '<the error above, what ran before it>". Then checkpoint and end the turn.'
                         % (call.get('model'), str(call.get('error'))[:300], call.get('model'), out['run']))
            break
    if out['status'] == 'budget_stop':
        cap = out.get('budget') or {}
        lines.append('  CLAUDE TOKEN CAP: this run used %s Claude tokens; the next %s call (about %s) would pass the cap '
                     'of %s (route.claude_cap in config.json; owner 2026-11-24: never again 1.6M on one slice). The '
                     'run stopped before it. Ask the owner before any rerun on Claude.'
                     % (cap.get('used'), cap.get('agent'), cap.get('next'), cap.get('cap')))
        if isinstance(cap.get('estimate'), dict):
            lines[-1] += (' The no-LLM estimate for this slice was %s weighted (%s raw) Claude tokens.'
                          % (cap['estimate'].get('weighted'), cap['estimate'].get('raw')))
    holds = [('slice ' + item['slice_id'], item) for item in out['slices']]
    if out['status'] == 'needs_fallback_approval':    # a hold in the router or planner step: no slice ran
        holds.append(('%s step' % (out.get('fallback') or {}).get('agent', 'run'), out))
    for where, item in holds:
        held = item.get('fallback')
        if item.get('status') == 'needs_fallback_approval' and held:
            reason, source = str(held.get('reason') or ''), held.get('from')
            # bug 1.0.122: a worker timeout or stall (<model>_failed) was reported as a
            # token cap; it is a failed attempt, and the first answer is a rerun on the same model
            if reason == '%s_failed' % source:
                state = 'failed earlier in this run (timeout, stall or error; %s), not a token cap' % reason
            elif reason == '%s_unavailable' % source:
                state = 'is unavailable (%s), not a token cap' % reason
            # bug 1.0.133 (owner 2026-11-23): the per-run Fable share rule (ROUTING.md) was reported as a token cap
            elif reason == 'no_change':   # bug 1.0.192
                state = ('made no change (empty diff; its log is <slice>.worker-<n>.log in the run dir), not a '
                         'token cap')
            elif reason == 'opus_once':   # owner 2026-11-30 (item 7): Opus to Neon is a fallback, never silent
                state = ('failed this slice and gets one attempt at it (opus_once: %s), not a token cap'
                         % (held.get('detail') or 'failed'))
            elif reason == 'fable_cap':
                state = ('is over its share of this run (Fable above %d%% of the routed tokens; fable_cap), not a token '
                         'cap' % round(route.FABLE_CAP * 100))
            else:
                state = 'is at its token cap (%s)' % reason
            lines.append('  FALLBACK HELD: %s: %s %s; the next model would be %s %s. Nothing ran on it.'
                         % (where, source, state, held.get('to'), held.get('effort')))
            if reason == '%s_failed' % source:
                lines.append('  A worker timeout or stall is not a token cap: rerun the slice on %s first with a new '
                             './hx route run (a new run starts with no failed models), with no Fallback prompt. Ask '
                             'the owner below only if the rerun fails the same way.' % source)
            if reason == 'fable_cap':
                lines.append('  The Fable share is counted per run: a new ./hx route run starts it at zero. Fix the brief '
                             'so the brief check passes, or pass the slice as --plan FILE --slice ID (no planner), with '
                             'no Fallback prompt.')
            # owner 2026-11-29: Sonnet gets one attempt at a slice; after a review or test failure the rerun is Opus
            same = ('the same model' if source != 'sonnet' or reason in ('sonnet_failed', 'sonnet_unavailable')
                    else 'Opus (Sonnet failed this slice; owner rule 2026-11-29, the router starts it on Opus itself)')
            if reason == 'opus_once':    # item 7: the rerun after a brief fix is the same fallback
                lines.append('  First check the brief, plan and prompt against the failure (owner 2026-11-20): a '
                             'contradiction, a missing target or a path outside the worktree is fixed first; the rerun '
                             'still goes to %s, which still needs the Fallback click (%s never writes this slice again).'
                             % (held.get('to'), source))
            else:
                lines.append('  First check the brief, plan and prompt against the failure (owner 2026-11-20): a '
                             'contradiction, a missing target or a path outside the worktree is fixed and the slice '
                             'rerun on %s, with no Fallback prompt. Only a model defect with a sound brief goes to the '
                             'owner.' % same)
            lines.append("  Then, if it is the model: ask the owner with AskUserQuestion, header 'Fallback', options 'Approve %d min' and "
                         "'Stop' (never pre-filled); an Approve answer opens fallbacks for that many minutes, then "
                         "rerun the slice. The owner can also type: ! ./hx route allow-fallback [MINUTES]"
                         % FALLBACK_MINUTES)
    for note in out.get('notes') or []:
        lines.append('  note: ' + note)
    for rec in out.get('refusals') or []:
        lines.append('  REFUSAL %(kind)s slice %(slice)s attempt %(attempt)s: %(defect)s | where: %(where)s | '
                     'to pass: %(to_pass)s' % rec)
    if out['status'] == 'refusal_hold':
        lines.append("  REFUSAL HOLD: relay each REFUSAL line above to the owner verbatim (owner rule 2026-11-29) "
                     "and wait for the owner's go before any split, discard, replan or rerun.")
    if out['status'] == 'brief_defect':
        lines.append('  BRIEF DEFECT: fix the brief or plan and rerun on the same model; no fallback, no slice ran.')
    for item in out['slices']:
        # owner 2026-11-29: "Sonnet gets one attempt at a slice. If that attempt fails review, do not retry Sonnet"
        if item.get('status') != 'done' and 'sonnet' in (item.get('models') or []) \
                and not str((item.get('defects') or [''])[0]).startswith('worker sonnet failed'):
            lines.append('  SONNET FAILED slice %s: the rerun goes to Opus, not Sonnet (owner rule 2026-11-29); a new '
                         './hx route run of this slice starts on Opus by itself, with no Fallback prompt.'
                         % item['slice_id'])
    for err in out.get('errors', []):
        lines.append({'brief_defect': '  brief: ', 'out_of_tree': '  path: '}.get(out['status'], '  plan: ') + err)
    lines.append('  calls: ' + ', '.join('%s=%s' % (c['agent'], c['model']) for c in report['calls']))
    for sub in report['substitutions']:
        if sub.get('reason') == 'pick_dropped' and 'from' not in sub:
            lines.append('  substitution: %s pick dropped %s %s (%s)' % (
                sub.get('agent'), sub.get('model'), sub.get('effort'), sub.get('detail')))
        else:
            lines.append('  substitution: %(agent)s %(from)s -> %(to)s (%(reason)s)' % sub)
    picks = out.get('picks') or {}
    if picks.get('applied') or picks.get('dropped'):
        parts = []
        if picks.get('applied'):
            parts.append('applied ' + ', '.join('%s=%s/%s' % (
                p.get('step') or p.get('agent'), p.get('model'), p.get('effort')) for p in picks['applied']))
        if picks.get('dropped'):
            parts.append('dropped ' + ', '.join('%s(%s)' % (
                p.get('step') or p.get('agent') or 'file', p.get('reason') or p.get('detail') or 'dropped')
                for p in picks['dropped']))
        if picks.get('typed'):
            parts.append('typed=fallback')
        lines.append('  picks: ' + '; '.join(parts))
    lines.append('  tokens: %s; Fable share %.1f%%; Astra calls %d; Luna calls %d; free requests today %d' % (
        report['tokens_by_provider'], report['fable_share'] * 100, report['astra_calls'], report['luna_calls'],
        report['free_requests_today']))
    split = report.get('tokens_split') or {}
    if split:
        lines.append('  token split: ' + '; '.join('%s fresh %d, cached %d, out %d' % (
            provider, s['fresh'], s['cached'], s['out']) for provider, s in sorted(split.items())))
    if out.get('patch'):
        if out.get('applied'):
            lines.append('  patch: %s (applied)' % out['patch'])
        else:
            lines.append('  patch: %s (not applied; after applying, run: ./hx route applied %s)'
                         % (out['patch'], out['run']))
    if out.get('merge_note'):
        lines.append('  merge note: ' + out['merge_note'].strip()[:600])
    if out['status'] != 'done' and out.get('evidence'):
        lines.append('  evidence (diffs, test output): %s/{%s}' % (out['dir'], ','.join(out['evidence'][-6:])))
    lines.append('  report: ' + out['report_path'])
    return '\n'.join(lines)


def run_args(argv):
    """`run TASK [--test CMD] [--root DIR] [--apply] [--plan FILE --slice ID]` as a dict. --root: the repository the
    slice is cut in. --plan/--slice: run that one slice of an existing plan, no router and no planner."""
    rest = argv[1:]

    def value(flag):
        return rest[rest.index(flag) + 1] if flag in rest[:-1] else None
    return {'task': argv[0], 'test_cmd': value('--test'), 'apply': '--apply' in rest, 'root': value('--root'),
            'plan': value('--plan'), 'slice': value('--slice')}


def main(argv):
    if argv[:1] == ['run']:
        import freeze
        freeze.guard('./hx route run')
    if argv == ['--self-test']:
        return subprocess.call([sys.executable, os.path.join(HERE, 'tests', 'test_route_run.py')])
    if argv[:1] == ['run'] and len(argv) > 1 and not argv[1].startswith('-'):
        a = run_args(argv[1:])
        if a['slice'] and not a['plan']:
            raise SystemExit('--slice needs --plan FILE')
        preset = _preset(a['plan'], a['slice']) if a['plan'] else None
        out = drive(_real_runtime(a['root']), a['task'], test_cmd=a['test_cmd'], apply=a['apply'], preset=preset)
        print(_summary(out))
        return exit_code(out)
    if argv == ['status']:
        rt = _real_runtime()
        health = rt.engine().health
        for provider in (*PAID, FREE):
            until = health.exhausted.get(provider)
            state = rt.off.get(provider) or ('up' if health.up(provider) else rt.unavailable.get(provider) or (
                'exhausted until ' + time.strftime('%Y-%m-%d %H:%M', time.localtime(until)) if until else 'exhausted'))
            print('%-12s %s' % (provider, state))
        print('free bucket: %d of %d requests today' % (health.free_requests_today(), route.FREE_RPD))
        if health.models_down:
            print('model buckets empty: ' + ', '.join(sorted(health.models_down)))
        runs = os.path.join(rt.state, 'runs')
        last = sorted(os.listdir(runs))[-1:] if os.path.isdir(runs) else []
        print('last run: ' + (os.path.join(runs, last[0], 'report.json') if last else 'none'))
        return 0
    if argv[:1] == ['applied']:
        if len(argv) != 2 or not argv[1] or argv[1].startswith('-'):
            print('usage: ./hx route applied RUN_ID')
            return 2
        run_id = os.path.basename(argv[1])
        state = os.path.join(HERE, 'state', 'route')
        report_path = os.path.join(state, 'runs', run_id, 'report.json')
        if not run_id or run_id in ('.', '..') or not os.path.isfile(report_path):
            print('route applied: no report for run %s' % argv[1])
            return 2
        try:
            with open(report_path) as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError) as err:
            print('route applied: cannot read %s: %s' % (report_path, err))
            return 2
        RouteLog(os.path.join(state, 'route_log.jsonl')).event('applied', run_id, how='manual')
        data['applied'] = True
        write_json_atomic(report_path, data)
        print('route: marked run %s applied' % run_id)
        return 0
    if argv[:1] == ['learn']:
        if len(argv) < 2 or argv[1] != 'collect':
            print(LEARN_USAGE)
            return 2
        parsed = _parse_learn_collect(argv[2:])
        if parsed is None:
            print(LEARN_USAGE)
            return 2
        pattern, out_path = parsed
        if out_path is None:
            out_path = _default_learn_out()
        try:
            res = collect(learn_sources(pattern), out_path)
        except OSError as err:
            print('learn collect: cannot write %s: %s' % (out_path, err))
            return 2
        print('learn collect: %d new rows (%d dup, %d bad) from %d logs in %d projects -> %s' % (
            res['new'], res['dup'], res['bad'], res['logs'], res['projects'], res['out']))
        return 0
    if argv[:1] == ['discard']:
        problem = discard(os.path.join(HERE, 'state', 'route'), argv[1:])
        print(problem or 'route: discard recorded in runs/%s/refusals.jsonl' % os.path.basename(argv[1]))
        return 2 if problem else 0
    if argv[:1] == ['pick']:
        sub = argv[1:2]
        rest = argv[2:]
        state = os.path.join(HERE, 'state', 'route')
        if sub == ['options']:
            if not rest:
                row = None
            elif len(rest) == 2 and rest[0] == '--row' and not rest[1].startswith('-'):
                row = rest[1]
            else:
                print(PICK_USAGE)
                return 2
            print(json.dumps(route.pick_options(row)))
            return 0
        if sub == ['show'] and not rest:
            print(json.dumps(pick_show(state)))
            return 0
        if sub == ['set'] and not rest:
            try:
                raw = json.load(sys.stdin)
            except ValueError as err:
                print('invalid pick JSON: %s' % err)
                return 2
            stored, errors = pick_set(state, raw)
            if errors:
                print('; '.join(errors))
                return 2
            print(json.dumps(stored))
            return 0
        if sub == ['clear'] and not rest:
            pick_clear(state)
            print(json.dumps({'ok': True}))
            return 0
        print(PICK_USAGE)
        return 2
    if argv[:1] in (['approve'], ['decline']) and len(argv) in (2, 4):      # RES-36 item 15
        thr = None
        if len(argv) == 4:
            if argv[0] != 'approve' or argv[2] != '--threshold' or not argv[3].isdigit():
                print(__doc__)
                return 2
            thr = int(argv[3])
        problem = pause_answer(os.path.join(HERE, 'state', 'route'), argv[1], argv[0], thr)
        print(problem or 'route: %s sent to run %s' % (argv[0], argv[1]))
        return 2 if problem else 0
    if argv[:1] == ['estimates'] and len(argv) <= 2:     # RES-36: read-only accuracy of estimate_diff_lines
        print(estimate_report(argv[1] if len(argv) == 2 else os.path.join(HERE, 'state', 'route', 'runs')))
        return 0
    if argv[:1] == ['allow-fallback'] and len(argv) <= 2:
        minutes = int(argv[1]) if len(argv) == 2 and argv[1].isdigit() else FALLBACK_MINUTES
        until = allow_fallback(os.path.join(HERE, 'state', 'route', 'fallback_approval.json'), minutes)
        print('route: model fallbacks approved until %s' % time.strftime('%Y-%m-%d %H:%M', time.localtime(until)))
        return 0
    if argv[:1] == ['scout'] and len(argv) == 3:
        rt = _real_runtime()
        eng = rt.engine()
        try:
            res = eng.scout_search(argv[1], rt.search(argv[2]), direct=True)
        except (route.QuotaStop, route.NoModel, ProviderError, SpendPause) as err:
            print('route scout: %s: %s' % (type(err).__name__, err))
            return 3
        finally:
            _drop_claude_shared(eng)
            rt.save_health()
        print(res['text'] or '\n\n'.join('%s:%d\n%s' % (e['path'], e['line'], e['text']) for e in res['excerpts']))
        print('(model: %s)' % (res['model'] or 'none'), file=sys.stderr)
        return 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
