#!/usr/bin/env python3
"""Tests for route_run.py (provider runners, worktree jobs, health file, headless driver). No network and no
real CLI: a fake process runner stands in for claude, codex and gemini; git runs for real in a temp repository.
Run: python3 .claude/harness/tests/test_route_run.py   Spec: .claude/harness/ROUTING.md"""
import inspect
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
# An owner freeze must not refuse the test's own route runs: point the lock at an unset scratch path before import.
os.environ['HARNESS_FREEZE_FILE'] = os.path.join(tempfile.mkdtemp(prefix='rr-test-'), 'no-freeze.json')
os.environ['HX_TICKETS_DIR'] = tempfile.mkdtemp()
import route  # noqa: E402
import route_run as rr  # noqa: E402

if 'claude_shared' not in inspect.signature(route.Engine.__init__).parameters:
    _orig_engine_init = route.Engine.__init__

    def _compat_engine_init(self, *args, claude_shared=None, **kwargs):
        _orig_engine_init(self, *args, **kwargs)
        self.claude_shared = claude_shared
    route.Engine.__init__ = _compat_engine_init

A, O, G, F = 'anthropic', 'openai', 'gemini', 'gemini_free'
BINS = {'claude': '/fake/claude', 'codex': '/fake/codex', 'gemini': '/fake/gemini', 'agy': '/fake/agy',
        'bwrap': '/fake/bwrap'}


def claude_out(text, tin=10, tout=5):
    return json.dumps({'type': 'result', 'is_error': False, 'result': text,
                       'usage': {'input_tokens': tin, 'cache_read_input_tokens': 0,
                                 'cache_creation_input_tokens': 0, 'output_tokens': tout}})


def codex_out(text, tin=10, tout=5):
    return '\n'.join(json.dumps(e) for e in (
        {'type': 'thread.started', 'thread_id': 't1'},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}},
        {'type': 'turn.completed', 'usage': {'input_tokens': tin, 'output_tokens': tout}}))


def gemini_out(text, model='gemini-4-neon', tin=10, tout=5):
    return json.dumps({'response': text, 'stats': {'models': {model: {'tokens': {'prompt': tin, 'candidates': tout}}}}})


def agy_out(text, tin=10, tout=5):
    return json.dumps({'conversation_id': 'c1', 'status': 'SUCCESS', 'response': text, 'num_turns': 1,
                       'usage': {'input_tokens': tin, 'output_tokens': tout, 'thinking_tokens': 0,
                                 'cache_read_tokens': 0, 'total_tokens': tin + tout}})


class Proc:
    """Fake process runner. replies[agent] is text or callable(payload, cwd) -> text; fail[provider] is a queue of
    (exit code, stdout, stderr) returned before any reply."""

    def __init__(self):
        self.calls, self.replies, self.fail = [], {}, {}

    def __call__(self, cmd, stdin, env, cwd, timeout):
        exe = next(k for k, v in BINS.items() if v in cmd)
        provider = {'claude': A, 'codex': O, 'agy': G}.get(exe) or (F if env.get('GEMINI_API_KEY') else 'old gemini')
        if exe == 'agy':        # agy does not read standard input: the prompt is attached to -p
            assert not stdin, 'agy got standard input'
            stdin = next(a for a in cmd if a.startswith('-p='))[3:]
        agent = re.search(r'^ROLE: (\w+)', stdin, re.M).group(1)
        payload = json.loads(stdin.split('INPUT (JSON):\n', 1)[1])
        self.calls.append({'provider': provider, 'agent': agent, 'cmd': cmd, 'env': env, 'cwd': cwd,
                           'stdin': stdin, 'payload': payload})
        if self.fail.get(provider):
            return self.fail[provider].pop(0)
        reply = self.replies.get(agent, '{}')
        text = reply(payload, cwd) if callable(reply) else reply
        return 0, {'claude': claude_out, 'codex': codex_out, 'gemini': gemini_out, 'agy': agy_out}[exe](text), ''

    def of(self, agent):
        return [c for c in self.calls if c['agent'] == agent]



# RES-36 (owner 2026-11-30): the edit row starts on Neon and one judge rejection stops a slice. The tests marked
# @legacy_route check other mechanics (picks, partial reports, route_log, dependency holds, provider walks) on the
# pre-1.0.247 fixture: the Sonnet-first edit row and no judge-rejection limit.
def legacy_route(fn):
    import functools
    from unittest.mock import patch

    @functools.wraps(fn)
    def run(*a, **kw):
        with patch.dict(route.WORKER_TABLE, {'edit': [('sonnet', 'high'), ('opus', 'high'), ('sol', 'high')]}):
            return fn(*a, **kw)
    return run


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout


def repo():
    root = tempfile.mkdtemp(prefix='route_run_')
    sh(root, 'git', 'init', '-q', '-b', 'main')
    sh(root, 'git', 'config', 'user.email', 't@localhost')
    sh(root, 'git', 'config', 'user.name', 't')
    open(os.path.join(root, 'a.txt'), 'w').write('one\n')
    os.makedirs(os.path.join(root, 'src'))
    open(os.path.join(root, 'src', 'm.py'), 'w').write('x = 1\n')
    open(os.path.join(root, '.gitignore'), 'w').write('.state/\n')
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-q', '-m', 'init')
    return root


def runtime(proc=None, root=None, **kw):
    root = root or repo()
    args = dict(root=root, state=os.path.join(root, '.state'), run=proc or Proc(), which=BINS.get,
                codex_limit=lambda: None, free_key=lambda: 'FREEKEY', gemini_login=lambda: True,
                spend=lambda: False, codex_spent=lambda thread, since, tag: {}, fallback_ok=lambda: True,
                providers_off=lambda: {}, week_high=lambda: False,
                balance=lambda: {'first': 'neon', 'neon_paused': False}, environ={'PATH': '/bin', 'GEMINI_API_KEY': 'LEAK', 'GOOGLE_API_KEY': 'LEAK',
                                              'OPENAI_API_KEY': 'LEAK', 'GEMINI_FREE_API_KEY': 'FREEKEY'})
    args.update(kw)
    return rr.Runtime(**args)


def writer(files):
    """Worker reply that writes files into its working directory, as an editing model would."""
    def reply(payload, cwd):
        for path, text in files.items():
            full = os.path.join(cwd, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            open(full, 'w').write(text)
        return json.dumps({'slice_id': payload['contract']['id'], 'hypothesis': 'h', 'files_changed': [], 'notes': ''})
    return reply


def sl(sid='s1', files=('a.txt',), tag='edit', deps=()):
    return {'id': sid, 'goal': 'g', 'tag': tag, 'files_owned': list(files), 'acceptance': ['works as asked'], 'depends_on': list(deps)}


# ---- commands ----

def test_a_test_command_that_points_into_the_main_tree_is_refused():
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, 'tests'))
    with open(os.path.join(root, 'tests', 't.py'), 'w') as fh:
        fh.write('pass\n')
    for cmd in ('cd %s && python3 tests/t.py' % root,
                'export X=; cd "%s/tests"; python3 t.py' % root,
                'python3 %s/tests/t.py' % root,
                'make -C %s check' % root):
        assert rr.main_tree_test(cmd, root), cmd
    for cmd in (None, '', 'python3 tests/t.py', 'cd tests && python3 t.py',
                'cd /tmp && true', '%s/.venv/bin/python -m pytest tests' % root,
                'python3 %s/.claude/harness/digest.py x' % root,
                'cd %s-other && make' % root):
        assert not rr.main_tree_test(cmd, root), cmd


def test_claude_agent_without_tools_runs_outside_the_repository():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['router'] = '{"lane":"trivial","tag":"edit","needs_plan":false,"why":"w"}'
    out = rt.client(A, 'claude-haiku-5-5', 'low', {'agent': 'router', 'request': 'fix typo'})
    call = proc.calls[0]
    cmd = call['cmd']
    assert cmd[0] == BINS['claude'] and '-p' in cmd
    assert cmd[cmd.index('--model') + 1] == 'claude-haiku-5-5' and cmd[cmd.index('--effort') + 1] == 'low'
    assert cmd[cmd.index('--tools') + 1] == '' and cmd[cmd.index('--output-format') + 1] == 'json'
    assert os.path.realpath(call['cwd']) != os.path.realpath(rt.root) and os.listdir(call['cwd']) == []
    assert 'fix typo' in call['stdin']
    assert out == {'text': proc.replies['router'], 'tokens_in': 10, 'tokens_cached': 0, 'tokens_out': 5}


def test_judge_reads_the_saved_diff_in_its_own_dir_and_falls_back_inline_on_a_hash_mismatch():
    import hashlib
    proc = Proc()
    rt = runtime(proc)
    proc.replies['judge'] = '{"verdict":"pass","defects":[]}'
    saved = os.path.join(rt.root, '.state', 'run-s1-1.diff')
    os.makedirs(os.path.dirname(saved), exist_ok=True)
    text = 'diff --git a/a.txt b/a.txt\n+NEWLINE\n'
    open(saved, 'w').write(text)
    ref = {'path': saved, 'sha1': hashlib.sha1(text.encode()).hexdigest(), 'files': ['a.txt'], 'bytes': len(text)}
    rt.client(A, 'claude-sonnet-5-5', 'medium', {'agent': 'judge', 'contract': sl(), 'diff_file': ref, 'test_frame': ''})
    call = proc.calls[-1]
    assert sorted(os.listdir(call['cwd'])) == ['a.txt', 'change.diff'] and open(os.path.join(call['cwd'], 'change.diff')).read() == text
    assert os.path.realpath(call['cwd']) != os.path.realpath(rt.root)
    assert '"change.diff"' in call['stdin'] and 'NEWLINE' not in call['stdin'] and saved not in call['stdin']
    assert call['cmd'][call['cmd'].index('--tools') + 1] == rr.READ_TOOLS
    rt.client(A, 'claude-sonnet-5-5', 'medium', {'agent': 'judge', 'contract': sl(), 'test_frame': '',
                                                  'diff_file': dict(ref, sha1='0' * 40)})
    call = proc.calls[-1]
    assert 'NEWLINE' in call['stdin'] and os.listdir(call['cwd']) == []


def test_judge_gets_the_tracked_files_the_contract_cites():
    """1.0.245: a spec named in the goal is copied into the judge's dir; ignored, outside or
    missing names are not. 1.0.247: an untracked file git does not ignore is (the route worktree has it too)."""
    import hashlib
    proc = Proc()
    rt = runtime(proc)
    proc.replies['judge'] = '{"verdict":"pass","defects":[]}'
    os.makedirs(os.path.join(rt.root, 'docs'))
    open(os.path.join(rt.root, 'docs', 'SPEC-0.1.md'), 'w').write('SPECBODY\n')
    open(os.path.join(rt.root, 'docs', '.gitignore'), 'w').write('loose.md\n')
    sh(rt.root, 'git', 'add', 'docs/SPEC-0.1.md', 'docs/.gitignore')
    sh(rt.root, 'git', 'commit', '-q', '-m', 'spec')
    open(os.path.join(rt.root, 'docs', 'loose.md'), 'w').write('ignored\n')
    saved = os.path.join(rt.root, '.state', 'run-s1-1.diff')
    os.makedirs(os.path.dirname(saved), exist_ok=True)
    text = 'diff --git a/src/m.py b/src/m.py\n+y = 2\n'
    open(saved, 'w').write(text)
    ref = {'path': saved, 'sha1': hashlib.sha1(text.encode()).hexdigest(), 'files': ['src/m.py'], 'bytes': len(text)}
    contract = dict(sl(files=('src/m.py',)), goal='copy exactly from docs/SPEC-0.1.md. Also see docs/loose.md, '
                    '../etc/passwd.txt, /etc/hosts.txt and docs/gone.md.')
    rt.client(A, 'claude-sonnet-5-5', 'medium', {'agent': 'judge', 'contract': contract, 'diff_file': ref,
                                                  'test_frame': ''})
    call = proc.calls[-1]
    assert open(os.path.join(call['cwd'], 'docs', 'SPEC-0.1.md')).read() == 'SPECBODY\n'
    assert not os.path.exists(os.path.join(call['cwd'], 'docs', 'loose.md'))
    assert open(os.path.join(call['cwd'], 'src', 'm.py')).read() == 'x = 1\n'
    payload = json.loads(call['stdin'].split('INPUT (JSON):', 1)[1])
    assert payload['cited_files'] == ['docs/SPEC-0.1.md', 'src/m.py']
    assert 'cited_files' in call['stdin'].split('INPUT (JSON):', 1)[0]


def test_judge_of_a_later_slice_reads_cited_files_with_earlier_slices_applied():
    """1.0.389 (VoiceCloner 20261214-224934): slice s1 changed zonos_shim.h and added new.h; the judge of s2 got the
    live tree's header (pre-s1) and refuted a doc quoting the s1 header verbatim. Cited files come from self.head."""
    import hashlib
    proc = Proc()
    rt = runtime(proc)
    proc.replies['judge'] = '{"verdict":"pass","defects":[]}'
    hdr = os.path.join(rt.root, 'zonos_shim.h')
    open(hdr, 'w').write('enum zonos_err { A };\n')
    sh(rt.root, 'git', 'add', 'zonos_shim.h')
    sh(rt.root, 'git', 'commit', '-q', '-m', 'v1')
    base = sh(rt.root, 'git', 'rev-parse', 'HEAD').strip()
    open(hdr, 'w').write('typedef enum zonos_err { A } zonos_err;\n')
    open(os.path.join(rt.root, 'new.h'), 'w').write('NEW\n')
    sh(rt.root, 'git', 'add', 'zonos_shim.h', 'new.h')
    sh(rt.root, 'git', 'commit', '-q', '-m', 's1 accepted')
    head = sh(rt.root, 'git', 'rev-parse', 'HEAD').strip()
    sh(rt.root, 'git', 'reset', '-q', '--hard', base)      # the live tree is as before s1
    rt.base, rt.head = base, head
    saved = os.path.join(rt.root, '.state', 'run-s2-1.diff')
    os.makedirs(os.path.dirname(saved), exist_ok=True)
    text = 'diff --git a/docs/spike.md b/docs/spike.md\n+typedef enum zonos_err { A } zonos_err;\n'
    open(saved, 'w').write(text)
    ref = {'path': saved, 'sha1': hashlib.sha1(text.encode()).hexdigest(), 'files': ['docs/spike.md'],
           'bytes': len(text)}
    contract = dict(sl(files=('docs/spike.md',)), goal='docs/spike.md quotes zonos_shim.h verbatim; see new.h.')
    rt.client(A, 'claude-sonnet-5-5', 'medium', {'agent': 'judge', 'contract': contract, 'diff_file': ref,
                                                  'test_frame': ''})
    call = proc.calls[-1]
    assert open(os.path.join(call['cwd'], 'zonos_shim.h')).read() == 'typedef enum zonos_err { A } zonos_err;\n'
    assert open(os.path.join(call['cwd'], 'new.h')).read() == 'NEW\n'
    payload = json.loads(call['stdin'].split('INPUT (JSON):', 1)[1])
    assert payload['cited_files'] == ['new.h', 'zonos_shim.h'], payload['cited_files']


def test_judge_gets_the_uncommitted_modules_the_contract_builds_on_and_the_diff_imports():
    """1.0.247 (DEMO ticket 20261130-145741): "build on pkg.bits, .records and .layout" names modules, uncommitted
    (applied from an earlier slice); the diff's own imports name more. All are copied; stdlib and missing are not."""
    import hashlib
    proc = Proc()
    rt = runtime(proc)
    proc.replies['judge'] = '{"verdict":"pass","defects":[]}'
    pkg = os.path.join(rt.root, 'pkg')
    os.makedirs(os.path.join(pkg, 'sub'))
    for name in ('__init__.py', 'bits.py', 'records.py', 'layout.py', 'hashing.py', 'unused.py',
                 'sub/__init__.py', 'sub/deep.py'):
        open(os.path.join(pkg, name), 'w').write('# %s\n' % name)
    saved = os.path.join(rt.root, '.state', 'run-s2-1.diff')
    os.makedirs(os.path.dirname(saved), exist_ok=True)
    text = ('diff --git a/pkg/container.py b/pkg/container.py\n--- /dev/null\n+++ b/pkg/container.py\n'
            '+import os, json\n+from . import hashing\n+from .sub.deep import thing as t\n'
            '+from pkg.layout import TAG\n')
    open(saved, 'w').write(text)
    ref = {'path': saved, 'sha1': hashlib.sha1(text.encode()).hexdigest(), 'files': ['pkg/container.py'],
           'bytes': len(text)}
    contract = dict(sl(files=('pkg/container.py',)),
                    goal='Build pkg/container.py on top of pkg.bits, .records and .layout (already present; import, '
                         'do not modify). See e.g. nowhere.mod too.')
    rt.client(A, 'claude-sonnet-5-5', 'medium', {'agent': 'judge', 'contract': contract, 'diff_file': ref,
                                                  'test_frame': ''})
    call = proc.calls[-1]
    payload = json.loads(call['stdin'].split('INPUT (JSON):', 1)[1])
    assert payload['cited_files'] == ['pkg/bits.py', 'pkg/hashing.py', 'pkg/layout.py',
                                      'pkg/records.py', 'pkg/sub/deep.py'], payload['cited_files']
    assert open(os.path.join(call['cwd'], 'pkg', 'records.py')).read() == '# records.py\n'
    assert not os.path.exists(os.path.join(call['cwd'], 'pkg', 'unused.py'))
    assert 'modules the diff imports' in call['stdin'].split('INPUT (JSON):', 1)[0]


def test_claude_worker_edits_in_its_worktree_without_a_shell():
    proc = Proc()
    rt = runtime(proc)
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    call = proc.calls[0]
    tools = call['cmd'][call['cmd'].index('--tools') + 1].split(',')
    # bug 20261210-162648: Bash is given for moves and removals; the PreToolUse hook (TREE_GUARD) limits it
    assert 'Edit' in tools and 'Write' in tools and 'Bash' in tools
    # Claude Code refuses a write under .claude/ in acceptEdits even with an allow rule (probed 2026-11-20 on
    # haiku): bypass mode, held to the worktree by a PreToolUse hook
    assert call['cmd'][call['cmd'].index('--permission-mode') + 1] == 'bypassPermissions'
    assert call['cwd'] == rt.worktree('s1') and os.path.exists(os.path.join(call['cwd'], 'a.txt'))
    assert os.path.realpath(call['cwd']) != os.path.realpath(rt.root)


def test_codex_sandbox_follows_the_role_and_no_api_key_is_passed():
    proc = Proc()
    rt = runtime(proc)
    rt.client(O, 'gpt-6.2-sol', 'medium', {'agent': 'judge', 'contract': sl(), 'diff': 'd', 'test_frame': None})
    rt.client(O, 'gpt-6.2-sol', 'high', {'agent': 'worker', 'contract': sl()})
    judge, worker = proc.calls
    assert judge['cmd'][judge['cmd'].index('-s') + 1] == 'read-only'
    assert worker['cmd'][worker['cmd'].index('-s') + 1] == 'workspace-write'
    assert worker['cmd'][worker['cmd'].index('-C') + 1] == rt.worktree('s1')
    assert 'exec' in judge['cmd'] and judge['cmd'][judge['cmd'].index('-m') + 1] == 'gpt-6.2-sol'
    assert 'model_reasoning_effort="high"' in worker['cmd'] and 'model_reasoning_effort="medium"' in judge['cmd']
    assert 'forced_login_method="chatgpt"' in judge['cmd']
    assert not any('KEY' in k for k in judge['env'])


def test_paid_gemini_never_gets_an_api_key():
    proc = Proc()
    rt = runtime(proc)
    rt.client(G, 'gemini-4-neon', 'high', {'agent': 'scout_map', 'question': 'q'})
    call = proc.calls[0]
    assert not any('KEY' in k for k in call['env']) and 'GEMINI_CLI_HOME' not in call['env']
    cmd = call['cmd']
    assert cmd[0] == BINS['agy'], cmd[0]          # owner 2026-11-20: the gemini CLI is deprecated, agy replaces it
    assert cmd[cmd.index('--mode') + 1] == 'plan'
    assert cmd[cmd.index('--model') + 1] == 'gemini-4-neon-high' and '--effort' not in cmd
    assert cmd[cmd.index('--output-format') + 1] == 'json'
    assert cmd[cmd.index('--print-timeout') + 1] == '%ds' % rt.timeouts[0]
    assert cmd[-1].startswith('-p=ROLE: scout_map')
    # measured on agy 1.5.13: plan mode denies every shell command, and the map then answers nothing
    allow = json.loads(cmd[cmd.index('--settings') + 1])['permissions']['allow']
    assert 'command(grep)' in allow and all(re.fullmatch(r'command\((grep|rg|ls|cat|head|wc)\)', a) for a in allow)
    rt.client(G, 'gemini-4-neon', 'high', {'agent': 'triage', 'request': 'r'})
    assert '--settings' not in proc.calls[1]['cmd']          # no tools where there is nothing to read
    assert call['cwd'] == rt.root          # the map reads the repository, read-only


def test_agy_writer_without_bwrap_keeps_the_read_only_allow_list():
    proc = Proc()
    rt = runtime(proc, which=lambda name: None if name == 'bwrap' else BINS[name])
    proc.replies['worker'] = writer({'a.txt': 'two\n'})
    rt.client(G, 'gemini-4-hydrogen', 'medium', {'agent': 'worker', 'contract': sl()})
    cmd = proc.calls[0]['cmd']
    assert cmd[0] == '/fake/agy' and '--dangerously-skip-permissions' not in cmd
    assert 'command(grep)' in json.loads(cmd[cmd.index('--settings') + 1])['permissions']['allow']


def test_writers_may_write_the_slice_notes_dir_and_nothing_else_outside_the_tree():
    # owner 2026-11-29: the notes file lives outside the worktree; every writer may write it, nothing else
    proc = Proc()
    rt = runtime(proc)
    tree, notes = tempfile.mkdtemp(), tempfile.mkdtemp()
    payload = {'agent': 'worker', 'contract': sl(), 'notes_file': os.path.join(notes, 'notes.md')}
    cmd = rt.command(A, 'claude-sonnet-5-5', 'high', payload, tree)[0]
    hook = json.loads(cmd[cmd.index('--settings') + 1])['hooks']['PreToolUse'][0]['hooks'][0]['command']
    def guard(path):
        res = subprocess.run(hook, shell=True, input=json.dumps({'cwd': tree, 'tool_input': {'file_path': path}}),
                             capture_output=True, text=True)
        return 'deny' not in res.stdout
    assert guard(os.path.join(tree, 'a.txt')) and guard(payload['notes_file'])
    assert not guard(os.path.join(os.path.dirname(notes), 'x.txt')) and not guard('/etc/passwd')
    cmd = rt.command(O, 'gpt-6.2-sol', 'high', payload, tree)[0]
    assert cmd[cmd.index('sandbox_workspace_write.writable_roots=%s' % json.dumps([notes])) - 1] == '-c'
    cmd = rt.command(G, 'gemini-4-neon', 'low', payload, tree)[0]
    assert ['--bind', notes, notes] == cmd[cmd.index(notes) - 1:cmd.index(notes) + 2]
    plain = dict(payload, notes_file=None)
    assert 'writable_roots' not in ' '.join(rt.command(O, 'gpt-6.2-sol', 'high', plain, tree)[0])
    judge = rt.command(A, 'claude-sonnet-5-5', 'high', dict(payload, agent='judge'), tree)[0]
    assert '--max-turns' not in judge and 'disableAllHooks' in judge[judge.index('--settings') + 1]


def test_final_refusal_holds_the_run_and_discard_needs_defect_where_and_to_pass():
    # owner 2026-11-30 (refusal notice): a failed slice holds the run (exit 9), every refusal has a record
    eng = route.Engine.__new__(route.Engine)
    eng.refusals, eng.refusal_log = [], None
    eng.refuse('judge_fail', 's1', 1, 'off by one', 'a.py:3', 'use <=', by='sol')
    out = {'status': 'failed', 'slices': [{'slice_id': 's1', 'status': 'failed', 'attempts': 3, 'defects': ['x']},
                                          {'slice_id': 's2', 'status': 'failed', 'attempts': 1, 'defects': []}]}
    rr._refusal_hold(eng, out)
    assert out['status'] == 'refusal_hold' and rr.exit_code(out) == 9, out
    assert [r['kind'] for r in out['refusals']] == ['judge_fail', 'slice_failed'] and \
        out['refusals'][1]['slice'] == 's2', out['refusals']
    out['report'] = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0,
                     'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    out.update(request='r', run='x', dir='d', merge_note=None, applied=False, patch=None, unavailable={})
    try:
        text = rr._summary(out)
    except (KeyError, TypeError):
        text = None
    if text is not None:
        assert 'REFUSAL judge_fail slice s1 attempt 1: off by one | where: a.py:3 | to pass: use <=' in text, text
        assert 'REFUSAL HOLD' in text, text
    eng.refusals = []
    out = {'status': 'out_of_tree', 'errors': ['../other/x.py'], 'error': 'run it there', 'slices': []}
    rr._refusal_hold(eng, out)
    assert out['status'] == 'out_of_tree' and out['refusals'][0]['where'] == '../other/x.py' \
        and out['refusals'][0]['to_pass'] == 'run it there', out
    eng.refusals = []
    out = {'status': 'failed', 'slices': [{'slice_id': 's1', 'status': 'needs_fallback_approval'},
                                          {'slice_id': 's2', 'status': 'failed'}]}
    rr._refusal_hold(eng, out)
    assert out['status'] == 'failed', out       # the Fallback ask comes first
    state = tempfile.mkdtemp()
    os.makedirs(os.path.join(state, 'runs', 'r1'))
    assert 'missing --where, --to-pass' in rr.discard(state, ['r1', '--defect', 'd'])
    assert 'file:line or a test' in rr.discard(state, ['r1', '--defect', 'd', '--where', 'there',
                                                              '--to-pass', 't'])
    assert 'no run' in rr.discard(state, ['r9', '--defect', 'd', '--where', 'a.py:1', '--to-pass', 't'])
    assert rr.discard(state, ['r1', '--defect', 'd', '--where', 'a.py:1', '--to-pass', 't',
                                     '--slice', 's1']) is None
    rec = json.loads(open(os.path.join(state, 'runs', 'r1', 'refusals.jsonl')).read())
    assert rec['kind'] == 'discard' and rec['by'] == 'conductor' and rec['slice'] == 's1', rec


def test_claude_turn_count_is_kept_per_call():
    out = json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', 'num_turns': 12,
                      'usage': {'input_tokens': 3, 'output_tokens': 1}})
    assert rr.parse(A, 'claude-opus-5-5', 0, out, '')['turns'] == 12
    assert 'turns' not in rr.parse(A, 'claude-opus-5-5', 0, claude_out('ok'), '')


def test_agy_scout_map_is_never_jailed_or_unrestricted():
    proc = Proc()
    rt = runtime(proc)
    cmd = rt.command(G, 'gemini-4-neon', 'low', {'agent': 'scout_map', 'query': 'q'}, rt.root)[0]
    assert cmd[0] == '/fake/agy' and '--dangerously-skip-permissions' not in cmd and '--settings' in cmd


def test_paid_gemini_worker_edits_through_agy():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'a.txt': 'two\n'})
    rt.client(G, 'gemini-4-hydrogen', 'medium', {'agent': 'worker', 'contract': sl()})
    cmd = proc.calls[0]['cmd']
    assert cmd[cmd.index('--mode') + 1] == 'accept-edits'
    assert cmd[0] == '/fake/bwrap' and '--dangerously-skip-permissions' in cmd and '--settings' not in cmd
    tree = cmd[cmd.index('--chdir') + 1]
    assert ['--bind', tree, tree] == cmd[cmd.index(tree) - 1:cmd.index(tree) + 2]
    assert cmd[1:4] == ['--ro-bind', '/', '/'] and cmd.index('/fake/agy') > cmd.index('--chdir')
    assert cmd[cmd.index('--print-timeout') + 1] == '%ds' % rt.timeouts[1]


def test_agy_answer_and_failures_are_parsed():
    got = rr.parse(G, 'gemini-4-neon', 0, json.dumps({'status': 'SUCCESS', 'response': 'hi', 'usage': {
        'input_tokens': 100, 'output_tokens': 7, 'thinking_tokens': 5, 'cache_read_tokens': 40}}), '')
    assert got == {'text': 'hi', 'tokens_in': 100, 'tokens_cached': 0, 'tokens_out': 12}, got
    for code, out, err, kind in (
            (0, json.dumps({'status': 'ERROR', 'response': 'half an answer'}), '', 'other'),
            (1, '', 'error: invalid model selection', 'other'),
            (1, '', 'RESOURCE_EXHAUSTED: quota exceeded for today', 'quota')):
        try:
            rr.parse(G, 'gemini-4-neon', code, out, err)
        except rr.ProviderError as e:
            assert e.kind == kind, (e.kind, kind)
            continue
        raise AssertionError('no error for %r' % (out or err))


def test_agy_planner_that_tries_a_tool_it_lacks_reruns_once():
    # ValhiemBrutal 20261223-114626-1132834: the Neon planner read a file, agy refused it, the run died
    denied = (0, json.dumps({'status': 'SUCCESS', 'response': '', 'denied_actions': [{'action': 'read_file'}]}), '')
    proc = Proc()
    proc.fail[G] = [denied]
    runtime(proc).client(G, 'gemini-4-neon', 'high', {'agent': 'planner', 'request': 'r'})
    calls = [' '.join(c['cmd']) for c in proc.calls]
    assert len(calls) == 2, calls
    assert all(rr.AGY_NO_TOOLS in c for c in calls), 'the planner is told it has no tools'
    assert 'you called a tool' in calls[1] and 'you called a tool' not in calls[0]
    proc = Proc()
    proc.fail[G] = [denied, denied]
    try:
        runtime(proc).client(G, 'gemini-4-neon', 'high', {'agent': 'planner', 'request': 'r'})
    except rr.ProviderError as err:
        assert err.kind == 'denied' and len(proc.calls) == 2
    else:
        raise AssertionError('a second refused tool is still a denial')


def test_agy_refusing_the_model_arguments_reruns_once_then_is_a_harness_bug():
    refused = (0, json.dumps({'status': 'ERROR', 'error': 'invalid model selection (--model "x" --effort "high")'}), '')
    proc = Proc()
    proc.fail[G] = [refused]
    runtime(proc).client(G, 'gemini-4-neon', 'high', {'agent': 'scout_map', 'question': 'q'})
    assert len(proc.calls) == 2, proc.calls
    proc = Proc()
    proc.fail[G] = [refused, refused]
    try:
        runtime(proc).client(G, 'gemini-4-neon', 'high', {'agent': 'scout_map', 'question': 'q'})
    except rr.route.HarnessBug as bug:
        assert bug.info['cli_refused'] and 'CLI call refused' in str(bug) and len(proc.calls) == 2, bug
        return
    raise AssertionError('a twice-refused agy call was not a harness bug')


def test_prompt_too_long_for_an_argument_never_starts_agy():
    proc = Proc()
    rt = runtime(proc)
    try:
        rt.client(G, 'gemini-4-neon', 'high', {'agent': 'scout_map', 'question': 'q' * rr.AGY_PROMPT_MAX})
    except rr.ProviderError as e:
        assert e.kind == 'other' and 'too long' in str(e), e
    else:
        raise AssertionError('oversized prompt reached agy')
    assert proc.calls == []


def test_provider_turned_off_by_hand_reaches_the_engine_and_stays_out_of_health():
    rt = runtime(providers_off=lambda: {O: 'turned off by the owner since x (./hx provider on codex)'})
    eng = rt.engine()
    assert eng.off == {O} and O not in rt.unavailable, (eng.off, rt.unavailable)
    assert 'provider on codex' in rt.off[O], rt.off


def test_engine_keeps_worker_logs_in_the_run_dir():
    # bug 1.0.264: run_slice writes <slice>.worker-<n>.log through eng._keep, never wired
    rt = runtime()
    rt.evidence_dir, rt.evidence = tempfile.mkdtemp(), []
    eng = rt.engine()
    assert eng._keep == rt._keep, eng.__dict__.get('_keep')
    eng._keep('s8.worker-1.log', 'model said: nothing to do\n')
    assert open(os.path.join(rt.evidence_dir, 's8.worker-1.log')).read() == 'model said: nothing to do\n'
    assert 's8.worker-1.log' in rt.evidence


def test_paid_lane_needs_agy_and_the_free_lane_the_gemini_cli():
    only_agy = runtime(which=lambda name: None if name == 'gemini' else BINS[name])
    only_agy.engine()
    assert set(only_agy.unavailable) == {F}, only_agy.unavailable
    only_gemini = runtime(which=lambda name: None if name == 'agy' else BINS[name])
    only_gemini.engine()
    assert set(only_gemini.unavailable) == {G} and 'agy' in only_gemini.unavailable[G], only_gemini.unavailable


def test_default_login_check_is_the_agy_token_file():
    home = tempfile.mkdtemp(prefix='agy_home_')
    old = os.environ.get('HOME')
    os.environ['HOME'] = home
    try:
        os.makedirs(os.path.join(home, '.gemini'))
        open(os.path.join(home, '.gemini', 'oauth_creds.json'), 'w').write('{}')      # the old CLI's login
        assert not rr.default_gemini_login()
        os.makedirs(os.path.join(home, '.gemini', 'antigravity-cli'))
        agy = os.path.join(home, '.gemini', 'antigravity-cli')
        open(os.path.join(agy, 'antigravity-oauth-token-unified-session'), 'w').write('x')
        assert not rr.default_gemini_login()            # the session file alone is no login
        open(os.path.join(agy, 'antigravity-oauth-token-unified'), 'w').write('x')
        assert rr.default_gemini_login()                # agy 1.5.30 name
        os.remove(os.path.join(agy, 'antigravity-oauth-token-unified'))
        open(os.path.join(agy, 'antigravity-oauth-token'), 'w').write('x')
        assert rr.default_gemini_login()                # older agy name
    finally:
        os.environ['HOME'] = old


def test_free_bucket_uses_its_own_key_and_home_and_cannot_see_the_repository():
    proc = Proc()
    rt = runtime(proc)
    rt.client(F, 'gemini-3.5-flash-lite', 'low', {'agent': 'scout_search', 'query': 'q', 'excerpts': []})
    call = proc.calls[0]
    assert call['env']['GEMINI_API_KEY'] == 'FREEKEY' and 'GOOGLE_API_KEY' not in call['env']
    assert call['env']['GEMINI_CLI_HOME'].startswith(rt.state)
    assert os.path.realpath(call['cwd']) != os.path.realpath(rt.root) and os.listdir(call['cwd']) == []
    assert call['cmd'][call['cmd'].index('--approval-mode') + 1] == 'plan'


def test_free_bucket_has_no_tools_and_writes_nowhere():
    """Bug 1.0.269 (20261201-114608): a free router call wrote docs/ARCHITECTURE.md in the main tree."""
    proc = Proc()
    rt = runtime(proc)
    which = rt.which
    rt.which = lambda name: '/usr/bin/bwrap' if name == 'bwrap' else which(name)
    rt.client(F, 'gemini-3.5-flash-lite', 'low', {'agent': 'scout_search', 'query': 'q', 'excerpts': []})
    call = proc.calls[0]
    home = call['env']['GEMINI_CLI_HOME']
    conf = json.load(open(os.path.join(home, '.gemini', 'settings.json')))
    for tool in ('write_file', 'replace', 'run_shell_command', 'read_file', 'read_many_files', 'glob', 'web_fetch'):
        assert tool in conf['tools']['exclude'], tool
    cmd = call['cmd']
    assert cmd[0] == '/usr/bin/bwrap' and cmd[1:4] == ['--ro-bind', '/', '/'], cmd
    binds = [cmd[i + 1] for i, a in enumerate(cmd) if a == '--bind']
    assert binds == [home], binds        # only its CLI home is writable: never the root, never cwd
    assert cmd.index('--chdir') < cmd.index(which('gemini'))
    proc2 = Proc()
    rt2 = runtime(proc2)
    which2 = rt2.which
    rt2.which = lambda name: None if name == 'bwrap' else which2(name)
    rt2.client(F, 'gemini-3.5-flash-lite', 'low', {'agent': 'scout_search', 'query': 'q', 'excerpts': []})
    assert proc2.calls[0]['cmd'][0] == which2('gemini')     # no bwrap: the exclude list still holds


def test_free_bucket_refuses_every_agent_but_scout_search():
    proc = Proc()
    rt = runtime(proc)
    for agent in ('triage', 'judge', 'worker', 'planner', 'conductor', 'scout_map'):   # router may (1.0.94)
        try:
            rt.client(F, 'gemini-3.5-flash-lite', 'low', {'agent': agent, 'contract': sl()})
        except ValueError:
            continue
        raise AssertionError(agent + ' reached the free bucket')
    assert proc.calls == []


# ---- results and errors ----

def test_claude_input_tokens_include_the_cache():
    out = json.dumps({'is_error': False, 'result': 'hi', 'usage': {
        'input_tokens': 3, 'cache_read_input_tokens': 100, 'cache_creation_input_tokens': 20, 'output_tokens': 7}})
    assert rr.parse(A, 'claude-opus-5-5', 0, out, '') == {'text': 'hi', 'tokens_in': 123, 'tokens_cached': 100,
                                                     'tokens_out': 7}


def kind_of(provider, model, code, out, err):
    try:
        rr.parse(provider, model, code, out, err)
    except route.ProviderError as error:
        return error
    raise AssertionError('no error raised')


def test_claude_usage_limit_is_quota():
    out = json.dumps({'is_error': True, 'result': 'Claude usage limit reached. Your limit will reset at 3am.'})
    assert kind_of(A, 'claude-opus-5-5', 1, out, '').kind == 'quota'


def test_codex_usage_limit_is_quota_with_the_reset_time():
    out = json.dumps({'type': 'turn.failed', 'error': {'message': "You've hit your usage limit. Try again in 2 hours 5 minutes."}})
    err = kind_of(O, 'gpt-6.2-sol', 1, out, '')
    assert err.kind == 'quota' and abs(err.until - (rr.time.time() + 7500)) < 5


def test_astra_bucket_error_is_model_quota_only_for_astra():
    # the live ids: model pins move them (gpt-6.2-astra -> gpt-6.3-astra on 2026-12-16 broke a hardcoded id)
    astra, sol = rr.route.MODELS['astra'][1], rr.route.MODELS['sol'][1]
    text = "You've hit your usage limit for %s. Switch to another model or try again later." % astra
    out = json.dumps({'type': 'turn.failed', 'error': {'message': text}})
    assert kind_of(O, astra, 1, out, '').kind == 'model_quota'
    plain = json.dumps({'type': 'turn.failed', 'error': {'message': "You've hit your usage limit."}})
    assert kind_of(O, astra, 1, plain, '').kind == 'quota'
    assert kind_of(O, sol, 1, out.replace(astra, sol), '').kind == 'quota'


def test_gemini_short_rate_limit_is_rate_and_daily_quota_is_quota():
    assert kind_of(G, 'gemini-4-neon', 1, '', 'Error 429: rate limit, retry shortly').kind == 'rate'
    assert kind_of(G, 'gemini-4-neon', 1, '', 'You have exhausted your daily quota on this model.').kind == 'quota'


def test_agy_empty_zero_token_success_is_a_cap_not_an_attempt():
    # bug 20261215-030046: neon at its usage cap gave SUCCESS, an empty response, 0 tokens and 0 s;
    # it was 'other' (no output) and burned one of the slice's three attempts
    zero = {'input_tokens': 0, 'output_tokens': 0, 'thinking_tokens': 0}
    capped = json.dumps({'status': 'SUCCESS', 'response': '', 'duration_seconds': 0, 'usage': zero})
    t0 = time.time()
    err = kind_of(G, 'gemini-4-neon', 0, capped, '')
    assert err.kind == 'quota' and 'usage cap' in err.text, err.text
    assert err.until and t0 + rr.AGY_EMPTY_PAUSE - 5 <= err.until <= time.time() + rr.AGY_EMPTY_PAUSE
    # an empty reply after real work (tokens or time spent) stays an ordinary failure
    spent = json.dumps({'status': 'SUCCESS', 'response': '', 'duration_seconds': 40,
                        'usage': dict(zero, input_tokens=900)})
    assert kind_of(G, 'gemini-4-neon', 0, spent, '').kind == 'other'


def test_free_bucket_429_is_quota_and_leaves_paid_gemini_up():
    proc = Proc()
    rt = runtime(proc)
    proc.fail[F] = [(1, '', 'Error 429: too many requests')]
    eng = rt.engine()
    proc.replies['scout_search'] = 'a.txt:1 one'
    res = eng.scout_search('q', [{'path': 'src/m.py', 'text': 'x\n' * 90}])
    assert res['model'] == 'haiku' and not eng.health.up(F) and eng.health.up(G)
    assert len(proc.of('scout_search')) == 2      # no second try on the free bucket


def test_unknown_failure_is_other_and_login_failure_is_unavailable():
    assert kind_of(A, 'claude-opus-5-5', 1, '', 'segfault').kind == 'other'
    err = kind_of(G, 'gemini-4-neon', 1, '', 'Please login: no credentials found')
    assert err.kind == 'quota' and 'unavailable' in str(err)


def test_empty_answer_with_exit_zero_is_an_error():
    assert kind_of(O, 'gpt-6.2-sol', 0, json.dumps({'type': 'turn.completed', 'usage': {}}), '').kind == 'other'


# ---- availability ----

def test_active_codex_limit_blocks_the_launch_and_carries_its_reset():
    proc = Proc()
    rt = runtime(proc, codex_limit=lambda: 4102444800)
    try:
        rt.client(O, 'gpt-6.2-sol', 'medium', {'agent': 'judge', 'contract': sl()})
    except route.ProviderError as err:
        assert err.kind == 'quota' and err.until == 4102444800
    else:
        raise AssertionError('launched')
    assert proc.calls == []


def test_engine_keeps_the_reset_time_of_a_quota_error():
    proc = Proc()
    rt = runtime(proc, codex_limit=lambda: 4102444800)
    eng = rt.engine()
    proc.replies['judge'] = '{"verdict":"pass","defects":[]}'
    verdict, _, model = eng.judge(A, sl(), 'scoped', 'diff', None)
    assert (verdict, model) == ('pass', 'neon') and eng.health.exhausted[O] == 4102444800


def test_provider_that_is_not_set_up_starts_exhausted_with_a_reason():
    rt = runtime(which=lambda name: None if name == 'codex' else BINS[name], gemini_login=lambda: False,
                 free_key=lambda: None)
    eng = rt.engine()
    assert eng.health.paid_up() == [A]
    assert set(rt.unavailable) == {O, G, F} and 'login' in rt.unavailable[G]


def test_spend_guard_stops_before_any_process():
    proc = Proc()
    rt = runtime(proc, spend=lambda: True)
    try:
        rt.client(A, 'claude-haiku-5-5', 'low', {'agent': 'router', 'request': 'r'})
    except rr.SpendPause:
        assert proc.calls == []
    else:
        raise AssertionError('ran while the spend guard was tripped')


# ---- scout-search: no opinions ----

def test_scout_search_reasks_once_for_excerpts_only_on_the_same_model():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['scout_search'] = lambda payload, cwd: ('src/m.py:1 x = 1' if payload.get('instruction')
                                                         else 'I think you should refactor src/m.py')
    res = rt.engine().scout_search('q', [{'path': 'src/m.py', 'text': 'x\n' * 90}])
    calls = proc.of('scout_search')
    assert len(calls) == 2 and calls[0]['provider'] == calls[1]['provider'] == F
    assert 'excerpts only' in calls[1]['payload']['instruction'].lower() and res['text'] == 'src/m.py:1 x = 1'


def test_scout_search_discards_a_second_opinion():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['scout_search'] = 'I recommend rewriting it'
    res = rt.engine().scout_search('q', [{'path': 'src/m.py', 'text': 'x\n' * 90}])
    assert len(proc.of('scout_search')) == 2 and res['text'] is None and res['excerpts']


def test_search_tool_reads_at_most_40_lines_around_a_hit_and_skips_ignored_files():
    root = repo()
    open(os.path.join(root, 'big.txt'), 'w').write(''.join('line %d\n' % i for i in range(300)).replace('line 150\n', 'NEEDLE\n'))
    os.makedirs(os.path.join(root, '.state'))
    open(os.path.join(root, '.state', 'x.txt'), 'w').write('NEEDLE\n')
    sh(root, 'git', 'add', 'big.txt')
    rt = runtime(root=root)
    found = rt.search('NEEDLE')
    assert [e['path'] for e in found] == ['big.txt']
    assert 'NEEDLE' in found[0]['text'] and found[0]['text'].count('\n') + 1 <= 41


# ---- worktree jobs ----

def test_harness_diff_sees_new_and_changed_files_and_the_main_tree_stays_untouched():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'a.txt': 'two\n', 'new/b.txt': 'b\n'})
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    change = rt.diff(sl())
    assert sorted(change['files']) == ['a.txt', 'new/b.txt'] and '+two' in change['text']
    assert open(os.path.join(rt.root, 'a.txt')).read() == 'one\n' and not os.path.exists(os.path.join(rt.root, 'new'))


def test_each_attempt_starts_from_a_clean_tree():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'stray.txt': 's\n'})
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    first = rt.worktree('s1')
    proc.replies['worker'] = writer({'a.txt': 'two\n'})
    rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert rt.worktree('s1') != first and rt.diff(sl())['files'] == ['a.txt']


def test_tests_run_in_the_worktree_of_the_last_attempt():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'a.txt': 'two\n'})
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    code, log = rt.shell('cat a.txt; exit 3')
    assert code == 3 and 'two' in log


def test_test_pipeline_fails_when_an_earlier_stage_fails():
    rt = runtime(Proc())
    code, _ = rt.shell('false | tail -1')
    assert code != 0
    code, log = rt.shell('echo ok | tail -1')
    assert code == 0 and 'ok' in log


def test_working_tree_snapshot_includes_uncommitted_work():
    root = repo()
    open(os.path.join(root, 'a.txt'), 'w').write('dirty\n')
    proc = Proc()
    rt = runtime(proc, root=root)
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert open(os.path.join(rt.worktree('s1'), 'a.txt')).read() == 'dirty\n'
    assert sh(root, 'git', 'status', '--porcelain').strip() == 'M a.txt'      # the real index is untouched


def _snap_repo(root, ignore='.state/\n'):
    """A committed repo in ROOT (a fresh tempfile dir): a.txt, src/m.py and .gitignore."""
    sh(root, 'git', 'init', '-q', '-b', 'main')
    sh(root, 'git', 'config', 'user.email', 't@localhost')
    sh(root, 'git', 'config', 'user.name', 't')
    open(os.path.join(root, 'a.txt'), 'w').write('one\n')
    os.makedirs(os.path.join(root, 'src'))
    open(os.path.join(root, 'src', 'm.py'), 'w').write('x = 1\n')
    open(os.path.join(root, '.gitignore'), 'w').write(ignore)
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-q', '-m', 'init')
    return root


def _snap_files(root, commit):
    return set(sh(root, 'git', 'ls-tree', '-r', '--name-only', commit).splitlines())


def test_snapshot_skips_untracked_file_over_per_file_cap():
    root = _snap_repo(tempfile.mkdtemp(prefix='route_snap_'))
    open(os.path.join(root, 'big.bin'), 'wb').write(b'x' * 10240)
    open(os.path.join(root, 'small.txt'), 'w').write('hi\n')
    open(os.path.join(root, 'a.txt'), 'w').write('dirty\n')     # tracked edit
    os.remove(os.path.join(root, 'src', 'm.py'))                # tracked deletion
    rt = runtime(Proc(), root=root, snapshot_max_file_mb=0.001)
    commit = rt.snapshot()
    files = _snap_files(root, commit)
    assert 'big.bin' not in files, files
    assert 'small.txt' in files and 'src/m.py' not in files, files
    assert sh(root, 'git', 'show', commit + ':a.txt') == 'dirty\n'
    assert rt.snapshot_skipped == [('big.bin', 10240)], rt.snapshot_skipped
    assert sh(root, 'git', 'status', '--porcelain').count('??') == 2     # the real index is untouched


def test_snapshot_total_cap_limits_untracked_files():
    root = _snap_repo(tempfile.mkdtemp(prefix='route_snap_'))
    names = ['u1.txt', 'u2.txt', 'u3.txt']
    for name in names:
        open(os.path.join(root, name), 'w').write('y' * 1000)
    rt = runtime(Proc(), root=root, snapshot_max_file_mb=50, snapshot_max_total_mb=0.002)   # 2097 bytes in total
    files = _snap_files(root, rt.snapshot())
    assert not all(n in files for n in names), files
    assert rt.snapshot_skipped, rt.snapshot_skipped
    assert sum(n in files for n in names) == 2 and len(rt.snapshot_skipped) == 1, (files, rt.snapshot_skipped)


def test_snapshot_never_adds_ignored_file():
    root = _snap_repo(tempfile.mkdtemp(prefix='route_snap_'), ignore='.state/\nignored.log\n')
    open(os.path.join(root, 'ignored.log'), 'w').write('z' * 10240)
    open(os.path.join(root, 'new.txt'), 'w').write('new\n')
    rt = runtime(Proc(), root=root, snapshot_max_file_mb=0.001)
    files = _snap_files(root, rt.snapshot())
    assert 'ignored.log' not in files and 'new.txt' in files, files
    assert 'ignored.log' not in [p for p, _ in rt.snapshot_skipped], rt.snapshot_skipped


def test_git_timeout_raises_runtime_error():
    root = _snap_repo(tempfile.mkdtemp(prefix='route_snap_'))
    rt = runtime(Proc(), root=root)
    with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired(['git'], 5)):
        try:
            rt.git('hash-object', '--stdin', input='blob\n', timeout=5)
        except RuntimeError as err:
            assert 'timed out' in str(err), err
        else:
            raise AssertionError('no RuntimeError on a git timeout')


def test_a_repository_with_no_commits_runs_and_applies():
    root = tempfile.mkdtemp(prefix='route_run_')
    sh(root, 'git', 'init', '-q', '-b', 'main')
    open(os.path.join(root, 'a.txt'), 'w').write('one\n')
    open(os.path.join(root, '.gitignore'), 'w').write('.state/\n')
    proc = Proc()
    rt = runtime(proc, root=root)
    assert 'tracked files' in rt.fingerprint()
    proc.replies['worker'] = writer({'a.txt': 'two\n'})
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert rt.diff(sl())['files'] == ['a.txt']
    rt.accept('s1')
    patch_path = os.path.join(root, '.state', 'final.patch')
    open(patch_path, 'w').write(rt.final_patch())
    ok, err = rt.apply(patch_path)
    assert ok, err
    assert open(os.path.join(root, 'a.txt')).read() == 'two\n'
    assert subprocess.run(['git', 'rev-parse', '--verify', '-q', 'HEAD'], cwd=root, capture_output=True).returncode != 0   # still no commits
    rt.cleanup()


def test_an_accepted_slice_is_the_base_of_the_next_one():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'a.txt': 'two\n'})
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    rt.diff(sl())
    rt.accept('s1')
    proc.replies['worker'] = writer({'src/m.py': 'x = 2\n'})
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl('s2', ['src/m.py'])})
    assert open(os.path.join(rt.worktree('s2'), 'a.txt')).read() == 'two\n'
    assert rt.diff(sl('s2', ['src/m.py']))['files'] == ['src/m.py']
    rt.accept('s2')
    patch = rt.final_patch()
    assert '+two' in patch and '+x = 2' in patch
    rt.cleanup()
    assert not os.path.exists(rt.worktree_dir) or os.listdir(rt.worktree_dir) == []
    assert len(sh(rt.root, 'git', 'worktree', 'list').splitlines()) == 1


# ---- health file ----

def test_health_file_keeps_limits_and_the_free_log_but_not_session_tokens():
    rt = runtime()
    eng = rt.engine()
    now = rr.time.time()
    eng.health.mark(O, until=now + 3600)
    eng.health.mark(G)                       # reset time unknown: tried again by the next run
    eng.health.free_log.append((now, 100))
    eng.health.add_tokens(A, 'fable', 500)
    rt.save_health()
    again = runtime(root=rt.root).engine().health
    assert not again.up(O) and again.up(G) and again.free_requests_today() == 1
    assert again.tokens == {} and again.fable_tokens == 0


def test_health_is_saved_after_every_call():
    proc = Proc()
    rt = runtime(proc)
    proc.fail[A] = [(1, json.dumps({'is_error': True, 'result': 'usage limit reached'}), '')]
    proc.replies['router'] = '{"lane":"scoped","tag":"edit","needs_plan":true,"why":"w"}'
    rt.engine().route('api_key = "abcd1234efgh5678ijkl"', 'fp')   # a secret skips the free router lane
    saved = json.load(open(rt.health_path))
    assert A in saved['exhausted']


# ---- driver ----

def plan_json(*slices):
    return json.dumps({'invariants': ['i'], 'non_goals': ['n'], 'slices': list(slices)})


def scripted(proc, lane='scoped', needs_plan=True):
    proc.replies['router'] = json.dumps({'lane': lane, 'tag': 'edit', 'needs_plan': needs_plan, 'why': 'w'})
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']), sl('s2', ['src/m.py'], deps=['s1']))
    proc.replies['worker'] = lambda payload, cwd: writer(
        {payload['contract']['files_owned'][0]: 'changed by %s\n' % payload['contract']['id']})(payload, cwd)
    proc.replies['triage'] = lambda payload, cwd: json.dumps(
        {'status': 'pass' if payload['exit_code'] == 0 else 'fail', 'frame': 'f'})
    proc.replies['judge'] = '{"verdict":"pass","defects":[]}'
    proc.replies['conductor'] = 'merge note'


@legacy_route
def test_the_planner_gets_the_test_command_and_a_doc_cited_test_line_is_reasked():
    # bug 20261204-075621: the planner never saw --test and wrote 'The repository test command
    # documented in CLAUDE.md (the hx wrapper's test target) builds and exits 0'; CLAUDE.md had no checks
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    invented = dict(sl('s1', ['a.txt']), acceptance=["The repository test command documented in CLAUDE.md (the hx "
                                                     "wrapper's test target) builds and exits 0"])
    good = plan_json(sl('s1', ['a.txt']))
    proc.replies['planner'] = lambda payload, cwd: good if payload.get('rejected') else plan_json(invented)
    out = rr.drive(rt, 'change a.txt', test_cmd='test -f a.txt')
    calls = proc.of('planner')
    assert [c['payload'].get('request_test') for c in calls] == ['test -f a.txt'] * 2, calls
    assert 'cites a command from a doc' in ' '.join(calls[1]['payload']['rejected'])
    assert out['status'] == 'done', out.get('errors')
    assert '"request_test"' in rr.INSTRUCTIONS['planner'] and 'Never invent a test command' in rr.INSTRUCTIONS['planner']
    assert 'test_command' not in rr.INSTRUCTIONS['planner']
    # the request itself may name a documented command; then the line is the caller's, not invented
    plan = {'slices': [invented]}
    assert rr.plan_doc_cited_tests(plan, 'run the test command documented in CLAUDE.md') == []
    assert rr.plan_doc_cited_tests({'slices': [dict(sl('s1', ['a.txt']), acceptance=['grep -q X CLAUDE.md'])]}, 'r') == []


@legacy_route
def test_a_plan_line_naming_the_planner_key_is_reasked_and_the_key_is_no_contract_test():
    # bug 20261204-085538: 1.0.328 sent --test as "test_command"; the planner wrote "The request's test_command,
    # run exactly as given ..., exits 0" and the contract gate demanded `def test_command` in the diff
    import contract_gate
    assert contract_gate.contract_tests({'goal': 'g', 'acceptance': ["The request's request_test exits 0"]}) == []
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    leaked = dict(sl('s1', ['a.txt']), acceptance=["The request's test_command, run exactly as given, exits 0"])
    good = plan_json(sl('s1', ['a.txt']))
    proc.replies['planner'] = lambda payload, cwd: good if payload.get('rejected') else plan_json(leaked)
    out = rr.drive(rt, 'change a.txt', test_cmd='test -f a.txt')
    calls = proc.of('planner')
    assert len(calls) == 2 and 'names the planner key' in ' '.join(calls[1]['payload']['rejected']), calls
    assert out['status'] == 'done', out.get('errors')
    assert not [r for r in out.get('refusals') or [] if r.get('kind') == 'missing_test']
    # a request that itself names test_command (a real test of that name) keeps the line
    assert rr.plan_doc_cited_tests({'slices': [leaked]}, 'add test_command to tests/t.py') == []

@legacy_route
def test_drive_runs_router_planner_slices_tests_judge_and_merge_note():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    out = rr.drive(rt, 'change both files', test_cmd='test -f a.txt')
    assert out['status'] == 'done' and [s['status'] for s in out['slices']] == ['done', 'done']
    assert [c['agent'] for c in proc.calls if c['agent'] in ('router', 'planner', 'conductor')] == ['router', 'planner', 'conductor']
    assert proc.of('judge')[0]['provider'] == O and proc.of('worker')[0]['provider'] == A
    assert out['merge_note'] == 'merge note' and os.path.exists(out['patch'])
    assert '+changed by s1' in open(out['patch']).read() and '+changed by s2' in open(out['patch']).read()
    assert open(os.path.join(rt.root, 'a.txt')).read() == 'one\n'          # not applied without apply=True
    notes = proc.of('worker')[0]['payload']['notes_file']        # owner 2026-11-29: per-slice notes file
    assert notes == os.path.join(out['dir'], 'cache', 's1', 'notes.md') and 'notes.md' not in open(out['patch']).read()
    assert not os.path.exists(os.path.join(out['dir'], 'cache'))       # removed when the run ends
    for key in ('calls', 'substitutions', 'tokens_by_provider', 'astra_calls', 'luna_calls', 'free_requests_today',
                'fable_share', 'attempts', 'verdicts'):
        assert key in out['report'], key
    assert json.load(open(out['report_path']))['status'] == 'done'


def test_drive_runs_a_preset_slice_without_router_or_planner():
    # live 2026-11-20: the route planner split an already planned slice and ran its whole test on each part
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    preset = {'invariants': ['i'], 'non_goals': ['n'], 'slices': [sl('s2', ['a.txt'], deps=['s1'])], 'tag': 'ui'}
    out = rr.drive(rt, 'r', test_cmd='test -f a.txt', preset=preset)
    assert out['status'] == 'done' and [s['status'] for s in out['slices']] == ['done']
    assert not [c for c in proc.calls if c['agent'] in ('router', 'planner')]
    assert out['decision']['tag'] == 'ui' and '+changed by s2' in open(out['patch']).read()


def test_plan_without_slice_runs_every_slice_of_that_plan_without_planner():
    # bug 20261123-025344: --plan FILE without --slice was ignored; the route planner replanned
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    path = os.path.join(rt.root, 'given_plan.json')
    with open(path, 'w') as f:
        f.write(plan_json(sl('s1', ['a.txt']), sl('s2', ['src/m.py'], deps=['s1'])))
    preset = rr._preset(path)
    assert preset['whole'] and [s['id'] for s in preset['slices']] == ['s1', 's2']
    out = rr.drive(rt, 'r', test_cmd='test -f a.txt', preset=preset)
    assert out['status'] == 'done' and [s['status'] for s in out['slices']] == ['done', 'done']
    assert not [c for c in proc.calls if c['agent'] in ('router', 'planner')]
    assert [s['id'] for s in out['plan']['slices']] == ['s1', 's2']
    assert out['plan']['slices'][1]['depends_on'] == ['s1']
    try:
        rr.main(['run', 'r', '--slice', 's1'])
        assert False, '--slice without --plan must refuse'
    except SystemExit as e:
        assert '--plan' in str(e)


def test_preset_slice_carries_the_request_text_to_worker_and_judge():
    # a bug: route run --plan/--slice dropped the request, so the worker never saw
    # the measured numbers in it and the judge blamed the brief
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    preset = {'invariants': ['i'], 'non_goals': [], 'slices': [sl('s2', ['a.txt'])], 'tag': 'ui'}
    out = rr.drive(rt, 'measured: 41.7 ms per frame', test_cmd='test -f a.txt', preset=preset)
    assert out['status'] == 'done', out['status']
    for agent in ('worker', 'judge'):
        seen = [c['payload'].get('contract', {}).get('conductor_request') for c in proc.of(agent)]
        assert seen and all(s == 'measured: 41.7 ms per frame' for s in seen), (agent, seen)
    assert 'conductor_request' not in preset['slices'][0]       # the caller's plan is not changed


def test_plan_path_outside_root_is_a_brief_defect_before_any_model_call():
    # live 2026-11-20: acceptance lines named /home/... paths the worktree worker could never reach
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    item = dict(sl('s2', ['a.txt']), acceptance=['cd /opt/elsewhere/web && node t.mjs', 'ok'],
                invariants_note='x')
    preset = {'invariants': ['read ~/notes/plan.md first'], 'non_goals': [], 'slices': [item], 'tag': 'ui'}
    out = rr.drive(rt, 'r', test_cmd='true', preset=preset)
    assert out['status'] == 'brief_defect' and proc.calls == [], (out['status'], proc.calls)
    assert any('/opt/elsewhere/web' in e for e in out['errors']) and any('~/notes/plan.md' in e for e in out['errors'])
    assert rr.exit_code(out) == 6 and 'BRIEF DEFECT' in rr._summary(out)


def test_plan_path_placeholder_is_not_a_path():
    root = '/home/x/proj'
    plan = {'invariants': ['a destination on /mnt/<letter> is checked against that drive'], 'slices': []}
    assert rr.plan_path_problems(plan, root) == []
    assert rr.plan_path_problems({'invariants': ['writes /mnt/e/out.bin'], 'slices': []}, root)


def test_plan_path_inside_root_or_relative_passes():
    root = '/r/repo'
    plan = {'invariants': ['keep /r/repo/web/a.js', 'nothing under /home/x/game is edited'], 'slices': [dict(sl('s1', ['web/a.js']), goal='edit web/a.js, '
            'see https://x.org/a/b and 1/2 of it, then /compact')]}
    plan['slices'][0]['acceptance'] = ['Capture: header matches /mnt/c/mock/shot.png', 'ok']
    assert rr.plan_path_problems(plan, root) == []
    assert rr.plan_path_problems({'slices': [sl('s1', ['/tmp/abs/a.js'])]}, root)


def test_plan_http_endpoints_are_not_paths():
    # 2026-11-20: "posts two /upload/image requests and a /prompt" was refused as a path outside the root
    root = '/r/repo'
    item = dict(sl('s2', ['a.py']), acceptance=['the fake posts two /upload/image requests and a /prompt; '
                                                'GET /api/v1/items returns 200', 'ok'])
    assert rr.plan_path_problems({'slices': [item]}, root) == []
    item['acceptance'].append('writes /home/x/out.png')
    assert rr.plan_path_problems({'slices': [item]}, root)


def test_plan_edit_arrow_values_are_not_paths():
    # bug 20261216-154948: a path-migration goal names old -> new path strings; they are values, not files
    root = '/r/repo'
    item = dict(sl('s1b', ['tools/x.sh']),
                goal='tools/x.sh:15 ${GAME_DIR:-/mnt/f/Old} -> ${GAME_DIR:-/mnt/f/Steam/New}; '
                     'tools/y.py:177 /mnt/f/Old -> /mnt/f/Steam/New and /home/a/b => /home/c/d',
                invariants=['paths /home/z/keep1 and /mnt/f/keep2 stay unchanged'])
    assert rr.plan_path_problems({'slices': [item]}, root) == []
    item['goal'] += '; then write the log to /home/x/out.log'           # a plain path outside is still refused
    probs = rr.plan_path_problems({'slices': [item]}, root)
    assert len(probs) == 1 and '/home/x/out.log' in probs[0], probs


def test_plan_existing_system_tool_paths_are_not_repo_paths():
    # bug 20261210-061543: cmake -DCMAKE_CUDA_COMPILER=/usr/bin/nvcc in the test was refused as outside root
    root = '/r/repo'
    item = dict(sl('s3', ['a.py']), acceptance=['cmake -S . -B build -DCMAKE_CUDA_COMPILER=/usr/bin/env && /bin/sh -c true'])
    assert rr.plan_path_problems({'slices': [item]}, root) == []
    item['acceptance'].append('run /usr/bin/zz-missing-tool-xyz')     # a system path that does not exist is still refused
    assert rr.plan_path_problems({'slices': [item]}, root)


def test_plan_test_cmd_interpreter_outside_root_is_allowed():
    # bug 20261214-030110: the planner copied the --test (venv python under ~/.venvs) into acceptance; refused
    root = '/r/repo'
    test = 'CUDA_VISIBLE_DEVICES= ~/.venvs/zz-none/bin/python -m pytest tests/t.py -q'
    item = dict(sl('s1', ['a.py']), acceptance=[test])
    assert rr.plan_path_problems({'slices': [item]}, root)                    # no test named: still refused
    assert rr.plan_path_problems({'slices': [item]}, root, test) == []
    item['acceptance'].append('writes ~/.venvs/zz-none/out.txt')            # another path outside is still refused
    assert rr.plan_path_problems({'slices': [item]}, root, test)
    exe = dict(sl('s2', ['a.py']), acceptance=[sys.executable + ' -m pytest -q'])   # an existing interpreter: run
    assert rr.plan_path_problems({'slices': [exe]}, root) == []


def test_plan_env_value_naming_an_existing_path_is_allowed():
    # T-0222: 'VALHEIM_DIR=/mnt/.../Valheim cmd' in acceptance was refused as a path outside the root
    root = '/r/repo'
    seen = tempfile.mkdtemp()

    def problems(line):
        return rr.plan_path_problems({'slices': [dict(sl('s1', ['a.py']), acceptance=[line])]}, root)
    assert problems('GAME_DIR=%s python3 t.py exits 0' % seen) == []
    assert problems('GAME_DIR="%s" python3 t.py exits 0' % seen) == []
    assert problems('GAME_DIR=%s/nope python3 t.py' % seen)                 # a path that is not there
    assert problems('python3 t.py --out=%s' % seen)                         # not an environment value
    assert problems('writes %s/out.txt' % seen)


def test_plan_kernel_pseudo_files_are_not_repo_paths():
    # 2026-12-04 GPU plan: "/proc/PID/stat" and "/proc/uptime" in invariants were refused as outside the root;
    # /proc, /sys and /dev are kernel files every worker reads from any worktree.
    root = '/r/repo'
    plan = {'invariants': ['read /proc/PID/stat and /proc/uptime; /sys/class/drm/card0 and /dev/nvidia0'],
            'slices': [sl('s1', ['a.py'])]}
    assert rr.plan_path_problems(plan, root) == []
    plan['invariants'].append('writes /tmp/x/out.json')
    assert rr.plan_path_problems(plan, root)


def test_run_args_reads_the_plan_and_slice_flags():
    a = rr.run_args(['t', '--plan', 'p.json', '--slice', 's3', '--test', 'x'])
    assert a['plan'] == 'p.json' and a['slice'] == 's3' and a['test_cmd'] == 'x'


def test_claude_calls_load_no_claude_md_and_carry_a_short_system_prompt():
    # live 2026-11-20: project CLAUDE.md plus the memory index added about 9k tokens to every call, the default
    # system prompt about 3k more
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'a.txt': 'x\n'})
    rt.client(A, 'claude-haiku-5-5', 'low', {'agent': 'router', 'request': 'r'})
    rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    for call in proc.calls:
        assert call['env'].get('CLAUDE_CODE_DISABLE_CLAUDE_MDS') == '1'
        text = call['cmd'][call['cmd'].index('--system-prompt') + 1]
        assert 0 < len(text) < 400
    rt.cleanup()


def test_drive_keeps_the_diff_and_the_test_output_of_every_attempt():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    out = rr.drive(rt, 'r', test_cmd='echo BOOM-OUTPUT; exit 1')
    assert out['status'] == 'refusal_hold', out['status']
    names = out['evidence']
    diffs = [n for n in names if n.endswith('.diff')]
    logs = [n for n in names if n.endswith('.log') and '.test-' in n]
    assert diffs and logs, names
    assert any('.worker-' in n for n in names), names   # bug 1.0.264: the worker log is kept too
    assert '+changed by s1' in open(os.path.join(out['dir'], diffs[0])).read()
    assert 'BOOM-OUTPUT' in open(os.path.join(out['dir'], logs[0])).read()
    assert json.load(open(out['report_path']))['evidence'] == names


def test_drive_applies_the_patch_to_the_main_tree_when_asked():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    out = rr.drive(rt, 'r', apply=True)
    assert out['applied'] is True and open(os.path.join(rt.root, 'a.txt')).read() == 'changed by s1\n'
    assert open(os.path.join(rt.root, 'src', 'm.py')).read() == 'changed by s2\n'


@legacy_route
def test_drive_does_not_start_a_slice_whose_dependency_failed():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['judge'] = json.dumps({'verdict': 'fail', 'defects': [{'defect': 'wrong', 'where': 'a.txt:1', 'to_pass': 'right', 'quote': 'works as asked'}]})
    out = rr.drive(rt, 'r')
    assert out['status'] == 'refusal_hold' and len(proc.of('worker')) == 3
    assert [(s['slice_id'], s['status']) for s in out['slices']] == [('s1', 'failed'), ('s2', 'blocked')]
    assert out['applied'] is False and out['merge_note'] is None


def test_drive_stops_on_a_rejected_plan_and_shows_it():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']), sl('s2', ['a.txt']))
    out = rr.drive(rt, 'r')
    assert out['status'] == 'plan_rejected' and out['errors'] and out['plan']['slices'] and proc.of('worker') == []


def test_trivial_lane_skips_the_planner_and_the_conductor_implements():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc, lane='trivial', needs_plan=False)
    proc.replies['conductor'] = lambda payload, cwd: (
        json.dumps(sl('s1', ['a.txt'])) if payload['task'] == 'contract'
        else writer({'a.txt': 'fixed\n'})(payload, cwd) if payload['task'] == 'implement' else 'merge note')
    out = rr.drive(rt, 'fix typo', apply=True)
    assert out['status'] == 'done' and proc.of('planner') == [] and proc.of('worker') == []
    assert [c['payload']['task'] for c in proc.of('conductor')] == ['contract', 'implement', 'merge_note']
    note_in = proc.of('conductor')[2]['payload']['slices'][0]       # bug 1.0.205: trivial record has goal and files
    assert note_in['goal'] and note_in['files'] == ['a.txt']
    assert proc.of('judge')[0]['provider'] != proc.of('conductor')[1]['provider']
    assert open(os.path.join(rt.root, 'a.txt')).read() == 'fixed\n'
    models = {c['model'] for c in out['report']['calls']}
    assert not models & {'fable', 'astra'}


def test_merge_note_sees_each_slice_judge_and_test_run():
    # bug 1.0.126: the note claimed no cross-model review and no test run for a slice an opus judge passed
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    out = rr.drive(rt, 'change both files', test_cmd='test -f a.txt')
    seen = [c['payload'] for c in proc.of('conductor') if c['payload'].get('task') == 'merge_note'][0]['slices']
    assert seen[0]['judge'] and [s['judge'] for s in seen] == [v['judge'] for v in out['report']['verdicts']]
    # the test runs once, after the last slice; the earlier slice says so
    assert [s['tests'] for s in seen] == [{'cmd': None, 'status': 'deferred'},
                                          {'cmd': 'test -f a.txt', 'status': 'pass', 'exit': 0}]
    assert 'judge model' in rr.INSTRUCTIONS['conductor:merge_note']


def test_merge_note_sees_each_slice_goal_and_changed_files():
    # bug 1.0.205: request named s2 and prior work by s1; the note credited s1 with work not in the patch
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    rr.drive(rt, 'change both files', test_cmd='test -f a.txt')
    seen = [c['payload'] for c in proc.of('conductor') if c['payload'].get('task') == 'merge_note'][0]['slices']
    assert all(s.get('goal') for s in seen) and all(s.get('files') for s in seen)
    assert all(isinstance(s['files'], list) for s in seen)
    rule = rr.INSTRUCTIONS['conductor:merge_note']
    assert 'files' in rule and 'never credit' in rule


def test_trivial_write_outside_the_contract_fails():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc, lane='trivial', needs_plan=False)
    proc.replies['conductor'] = lambda payload, cwd: (
        json.dumps(sl('s1', ['a.txt'])) if payload['task'] == 'contract' else writer({'src/m.py': 'no\n'})(payload, cwd))
    out = rr.drive(rt, 'fix typo', apply=True)
    assert out['status'] == 'refusal_hold' and 'outside files_owned' in out['slices'][0]['defects'][0], out['status']
    assert open(os.path.join(rt.root, 'src', 'm.py')).read() == 'x = 1\n'


def test_drive_stops_with_a_quota_report_when_every_paid_provider_is_down():
    proc = Proc()
    rt = runtime(proc, which=lambda name: None)
    out = rr.drive(rt, 'r')
    assert out['status'] == 'quota_stop' and proc.calls == [] and set(out['unavailable']) >= {A, O, G}
    assert rr.exit_code(out) == 3


@legacy_route
def test_drive_with_anthropic_down_runs_the_slice_on_sol_and_judges_on_neon():
    proc = Proc()
    rt = runtime(proc, which=lambda name: None if name == 'claude' else BINS[name])
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    out = rr.drive(rt, 'r')
    assert out['status'] == 'done'
    assert proc.of('worker')[0]['provider'] == O and proc.of('judge')[0]['provider'] == G
    assert any(s['reason'] == 'quota' for s in out['report']['substitutions'])


def hook_decision(cmd, cwd, path):
    settings = json.loads(cmd[cmd.index('--settings') + 1])
    assert 'disableAllHooks' not in settings
    (entry,) = settings['hooks']['PreToolUse']
    assert set(entry['matcher'].split('|')) >= {'Edit', 'Write'}
    hook = entry['hooks'][0]['command']
    r = subprocess.run(hook, shell=True, cwd=cwd, capture_output=True, text=True,
                       input=json.dumps({'tool_name': 'Edit', 'cwd': cwd, 'tool_input': {'file_path': path}}))
    out = json.loads(r.stdout) if r.stdout.strip() else {}
    return (out.get('hookSpecificOutput') or {}).get('permissionDecision', 'allow' if r.returncode == 0 else 'deny')


def test_claude_worker_may_write_under_dot_claude_in_its_tree_and_nowhere_else():
    proc = Proc()
    rt = runtime(proc)
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    call = proc.calls[0]
    tree = call['cwd']
    assert hook_decision(call['cmd'], tree, os.path.join(tree, '.claude', 'harness', 'x.py')) == 'allow'
    assert hook_decision(call['cmd'], tree, 'a.txt') == 'allow'
    assert hook_decision(call['cmd'], tree, os.path.join(rt.root, 'a.txt')) == 'deny'
    assert hook_decision(call['cmd'], tree, os.path.join(tree, '..', 'escape.txt')) == 'deny'
    assert hook_decision(call['cmd'], tree, os.path.expanduser('~/.bashrc')) == 'deny'


def test_planner_keeps_a_test_in_the_slice_of_the_code_it_tests():
    # 2026-11-20 runs 1 and 2: a slice that owned only the tests could never pass on its own
    for text in (rr.INSTRUCTIONS['planner'], open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'agents', 'planner.md')).read()):
        assert 'same slice' in text and 'its own files' in text, text[:200]


def test_claude_reader_keeps_hooks_off_and_no_bypass():
    proc = Proc()
    rt = runtime(proc)
    rt.client(A, 'claude-haiku-5-5', 'low', {'agent': 'router', 'request': 'x'})
    cmd = proc.calls[0]['cmd']
    assert '--permission-mode' not in cmd and json.loads(cmd[cmd.index('--settings') + 1]) == {'disableAllHooks': True}


def test_claude_writer_has_a_turn_cap_and_stops_at_its_first_denied_write():
    proc = Proc()
    rt = runtime(proc)
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    cmd, tree = proc.calls[0]['cmd'], proc.calls[0]['cwd']
    assert cmd[cmd.index('--max-turns') + 1] == str(rr.WORKER_MAX_TURNS) and rr.WORKER_MAX_TURNS <= 30
    settings = json.loads(cmd[cmd.index('--settings') + 1])
    hook = settings['hooks']['PreToolUse'][0]['hooks'][0]['command']
    r = subprocess.run(hook, shell=True, cwd=tree, capture_output=True, text=True,
                       input=json.dumps({'tool_name': 'Edit', 'cwd': tree, 'tool_input': {'file_path': '/etc/x'}}))
    # bug 20261211-023653: the first stray write is denied with a hint, the second stops the call
    assert json.loads(r.stdout).get('continue') is not False
    assert 'Your worktree is' in json.loads(r.stdout)['hookSpecificOutput']['permissionDecisionReason']
    r = subprocess.run(hook, shell=True, cwd=tree, capture_output=True, text=True,
                       input=json.dumps({'tool_name': 'Edit', 'cwd': tree, 'tool_input': {'file_path': '/etc/x'}}))
    assert json.loads(r.stdout).get('continue') is False


def test_turn_cap_or_denied_write_is_a_failed_attempt_not_a_provider_error():
    capped = json.dumps({'type': 'result', 'subtype': 'error_max_turns', 'is_error': True, 'result': '',
                         'usage': {'input_tokens': 5, 'output_tokens': 1}})
    out = rr.parse(A, 'claude-opus-5-5', 1, capped, '')
    assert 'turn cap' in out['text'] and out['tokens_in'] == 5
    denied = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'gave up',
                         'permission_denials': [{'tool_name': 'Edit'}], 'usage': {}})
    assert 'denied' in rr.parse(A, 'claude-opus-5-5', 0, denied, '')['text']


def test_denied_read_only_calls_are_not_called_a_denied_write():
    # bug 20261214-235843-VoiceCloner: a user-level hook (context-mode) refused a whole-file Read in the worktree and
    # a cat of the run's notes; the worker went on to its verdict, but the log said 'stopped: a write was denied'
    wt = '/x/wt/run-s1-1/src/a.cpp'
    reads = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'BRIEF DEFECT: stubs exist',
                        'permission_denials': [{'tool_name': 'Bash', 'tool_input': {'command': 'cat /x/notes.md'}},
                                               {'tool_name': 'Read', 'tool_input': {'file_path': wt}}], 'usage': {}})
    for code in (0, 1):
        text = rr.parse(A, 'claude-opus-5-5', code, reads, '')['text']
        assert 'write' not in text.split('none a file write')[0] and not text.startswith('stopped'), text
        assert text.startswith('denied: 2 tool call(s), none a file write (Bash cat /x/notes.md; Read ' + wt + ')'), text
        assert 'the worker went on. BRIEF DEFECT: stubs exist' in text, text
    mixed = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'gave up',
                        'permission_denials': [{'tool_name': 'Read', 'tool_input': {'file_path': wt}},
                                               {'tool_name': 'Write', 'tool_input': {'file_path': '/etc/x'}}], 'usage': {}})
    assert rr.parse(A, 'claude-opus-5-5', 0, mixed, '')['text'].startswith('stopped: a write was denied (2: '), mixed


def test_a_stray_write_warns_once_then_stops_and_the_stop_is_a_plain_failed_attempt():
    # bug 20261211-023653: one write to the worktree path without its -2 suffix stopped the call, the
    # stop came back as a raw result-JSON fragment classed 'other', and the only worker model was burned
    root = tempfile.mkdtemp()
    stray = os.path.join(root + '-x', 'a.rs')
    hook = rr.tree_guard(root)
    def say(sid):
        r = subprocess.run(hook, shell=True, capture_output=True, text=True, input=json.dumps(
            {'tool_name': 'Write', 'cwd': root, 'session_id': sid, 'tool_input': {'file_path': stray}}))
        return json.loads(r.stdout)
    first, second, other = say('s1'), say('s1'), say('s2')
    assert first.get('continue') is not False and root in first['hookSpecificOutput']['permissionDecisionReason']
    assert second.get('continue') is False and stray in second['stopReason'], second
    assert other.get('continue') is not False      # a new call (session) gets its own warning
    stop = second['stopReason']
    stream = '\n'.join([
        json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'is_error': True,
                    'content': 'PreToolUse:Write hook error: ' + stop}]}}),
        json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True, 'result': '',
                    'session_id': 'x', 'usage': {'input_tokens': 5, 'output_tokens': 3}})])
    out = rr.parse(A, 'claude-opus-5-5', 1, stream, '')
    assert out['text'].startswith('stopped: wrote outside the worktree ' + root) and stray in out['text'], out['text']
    assert 'total_cost_usd' not in out['text']
    for sid in ('s1', 's2'):     # root is no git worktree: the marks went to the temp dir
        key = hashlib.md5((os.path.realpath(root) + '|' + sid).encode()).hexdigest()[:16]
        os.remove(os.path.join(tempfile.gettempdir(), 'hx-tree-guard-' + key))
    shutil.rmtree(root)


def test_worktrees_never_sit_under_a_dot_claude_folder():
    # Claude Code refuses a write under .claude/ even with acceptEdits, so a worker tree there can never be edited
    d = tempfile.mkdtemp()
    state = os.path.join(d, '.claude', 'harness', 'state', 'route')
    rt = rr.Runtime(root=d, state=state)
    assert '.claude' not in rt.worktree_dir.split(os.sep), rt.worktree_dir
    other = rr.Runtime(root=tempfile.mkdtemp(), state=state)
    assert other.worktree_dir != rt.worktree_dir


def test_fingerprint_is_30_lines_or_fewer_and_cached():
    rt = runtime()
    text = rt.fingerprint()
    assert 0 < len(text.splitlines()) <= 30 and 'src' in text
    open(os.path.join(rt.root, 'zzz.txt'), 'w').write('z\n')
    assert rt.fingerprint() == text          # cached per commit


def test_run_refuses_an_empty_request_before_any_model_call():
    called = []
    real_drive, real_runtime = rr.drive, rr._real_runtime
    rr.drive = lambda *a, **k: called.append('drive')
    rr._real_runtime = lambda *a, **k: called.append('runtime')
    try:
        for request in ('', '   \n\t'):
            try:
                rr.main(['run', request, '--test', 'true'])
                assert False, 'an empty request must refuse'
            except SystemExit as e:
                assert 'request is empty' in str(e)
    finally:
        rr.drive, rr._real_runtime = real_drive, real_runtime
    assert called == []


def test_run_refuses_a_gpu_test_with_exit_2_and_names_the_cpu_pin():
    # bug 20261210-111434: the refusal was the bare Bash-guard line, said nothing about --test or a CPU-only
    # torch import, and a 2>&1 | tail made it look like success
    import io
    import tool_rules
    called = []
    real_drive, real_runtime, real_gl = rr.drive, rr._real_runtime, tool_rules.gpu_launch
    rr.drive = lambda *a, **k: called.append('drive')
    rr._real_runtime = lambda *a, **k: called.append('runtime')
    tool_rules.gpu_launch = lambda cmd, root=None, config=None: 'Local GPU job' if 'pytest' in cmd else ''
    out, err = io.StringIO(), io.StringIO()
    real_out, real_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, err
    try:
        rc = rr.main(['run', 'slice x', '--test', 'V=1 python -m pytest -q tests/test_a.py && git diff --quiet'])
    finally:
        sys.stdout, sys.stderr = real_out, real_err
        rr.drive, rr._real_runtime, tool_rules.gpu_launch = real_drive, real_runtime, real_gl
    assert rc == 2 and called == [], (rc, called)
    for text in (out.getvalue(), err.getvalue()):
        assert 'REFUSED, no run started' in text and '--test' in text, text
        assert './hx gpu run -- <cmd>' in text and 'CUDA_VISIBLE_DEVICES= <cmd>' in text, text
        assert 'python -m pytest -q tests/test_a.py' in text, text


def test_run_args_take_a_root_for_another_repository():
    """`--root DIR` runs the slice in another repository (the harness repo: Claude Code refuses writes under .claude/)."""
    a = rr.run_args(['fix it', '--root', '/tmp/other', '--test', 'make t', '--apply'])
    assert a == {'task': 'fix it', 'test_cmd': 'make t', 'apply': True, 'root': '/tmp/other', 'plan': None,
                 'slice': None}, a
    b = rr.run_args(['fix it'])
    assert b == {'task': 'fix it', 'test_cmd': None, 'apply': False, 'root': None, 'plan': None, 'slice': None}, b
    assert rr._real_runtime(root='/tmp').root == os.path.realpath('/tmp')
    assert rr._real_runtime().root == os.path.realpath(rr.ROOT)


def test_trivial_change_with_no_test_and_no_judge_verdict_is_not_done():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc, lane='trivial', needs_plan=False)
    proc.replies['conductor'] = lambda payload, cwd: (
        json.dumps(sl('s1', ['a.txt'])) if payload['task'] == 'contract'
        else writer({'a.txt': 'fixed\n'})(payload, cwd) if payload['task'] == 'implement' else 'merge note')
    proc.replies['judge'] = 'garbage'
    out = rr.drive(rt, 'fix typo', apply=True)
    assert out['status'] == 'refusal_hold' and out['applied'] is False, out['status']
    assert out['slices'][0]['review'] == 'unverified' and 'no test' in out['slices'][0]['defects'][0]
    assert open(os.path.join(rt.root, 'a.txt')).read() == 'one\n'


def test_already_done_slice_is_verified_and_applies_an_empty_patch():
    # T-0223: the slice asked for what the tree already had; the empty diff held the run as a failed attempt
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    contract = sl('s1', ['a.txt'])
    proc.replies['planner'] = plan_json(contract)
    proc.replies['worker'] = 'ALREADY DONE: "%s" shown by a.txt:1' % contract['acceptance'][0]
    seen = []
    proc.replies['judge'] = lambda payload, cwd: (seen.append(payload), '{"verdict":"pass","defects":[]}')[1]
    out = rr.drive(rt, 'change a.txt', test_cmd='grep -q one a.txt', apply=True)
    assert out['status'] == 'done' and out['slices'][0].get('already_done') == 'a.txt:1', (out['status'], out['slices'])
    assert seen[0]['already_done']['files'] == {'a.txt': 'one\n'} and seen[0]['diff'] == '', seen
    assert not out.get('apply_error'), out


def test_files_the_test_command_writes_stay_out_of_the_patch():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    out = rr.drive(rt, 'r', test_cmd='echo junk > test-output.log; echo more >> a.txt', apply=True)
    assert out['status'] == 'done' and out['applied'] is True, out
    patch = open(out['patch']).read()
    assert '+changed by s1' in patch and 'test-output.log' not in patch and '+more' not in patch, patch
    assert not os.path.exists(os.path.join(rt.root, 'test-output.log'))
    assert open(os.path.join(rt.root, 'a.txt')).read() == 'changed by s1\n'      # the tree the judge saw


def test_apply_is_refused_when_the_main_tree_changed_during_the_run():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))

    def worker(payload, cwd):
        open(os.path.join(rt.root, 'src', 'm.py'), 'w').write('owner edit\n')      # the owner edits meanwhile
        return writer({'a.txt': 'changed by s1\n'})(payload, cwd)
    proc.replies['worker'] = worker
    out = rr.drive(rt, 'r', apply=True)
    assert out['status'] == 'done' and out['applied'] is False and 'changed' in out['apply_error'], out
    assert open(os.path.join(rt.root, 'a.txt')).read() == 'one\n' and os.path.exists(out['patch'])
    assert open(os.path.join(rt.root, 'src', 'm.py')).read() == 'owner edit\n'


def test_empty_model_bucket_is_tried_again_after_the_ttl_however_often_health_is_saved():
    rt = runtime()
    rt.engine().health.set_model('astra', False)
    rt.save_health()
    data = json.load(open(rt.health_path))
    old = data['models_marked']['astra'] = data['models_marked']['astra'] - rr.MODELS_DOWN_TTL + 60
    json.dump(data, open(rt.health_path, 'w'))
    again = runtime(root=rt.root)
    assert 'astra' in again.engine().health.models_down
    again.save_health()                       # a later run saves: the mark keeps its first time
    data = json.load(open(rt.health_path))
    assert data['models_marked']['astra'] == old, data
    data['models_marked']['astra'] = old - 120
    json.dump(data, open(rt.health_path, 'w'))
    assert runtime(root=rt.root).engine().health.models_down == set()


def test_word_login_or_credentials_in_an_error_is_not_a_login_failure():
    assert kind_of(O, 'gpt-6.2-sol', 1, '', 'error: src/login.py failed: credentials table has no api key column').kind == 'other'
    for text in ('Not logged in. Run agy to log in.', 'HTTP 401 Unauthorized', 'Invalid API key provided'):
        err = kind_of(G, 'gemini-4-neon', 1, '', text)
        assert err.kind == 'quota' and 'unavailable' in str(err), text


def test_codex_limit_with_a_clock_time_carries_the_reset():
    text = "You've hit your usage limit. Try again at Dec 31st, 2099 4:27 PM."
    err = kind_of(O, 'gpt-6.2-sol', 1, json.dumps({'type': 'turn.failed', 'error': {'message': text}}), '')
    assert err.kind == 'quota' and err.until is not None, err.until
    assert abs(err.until - rr.time.mktime((2099, 12, 31, 16, 27, 0, 0, 0, -1))) < 5, err.until


def test_timeout_kills_the_children_of_a_model_process():
    mark = os.path.join(tempfile.mkdtemp(prefix='route_kill_'), 'late')
    code, _, err = rr.run_proc(['sh', '-c', '(sleep 2; touch %s) & wait' % mark], '', None, None, 1)
    assert code == 124 and 'timeout' in err
    rr.time.sleep(2.5)
    assert not os.path.exists(mark), 'the child outlived the timeout'


def test_timeout_kills_the_children_of_the_test_command():
    rt = runtime(timeouts=(1, 1))
    mark = os.path.join(tempfile.mkdtemp(prefix='route_kill_'), 'late')
    code, log = rt.shell('(sleep 2; touch %s) & wait' % mark)
    assert code == 124 and 'timed out' in log
    rr.time.sleep(2.5)
    assert not os.path.exists(mark), 'the child outlived the timeout'


def test_two_runs_saving_health_keep_both_limits_and_both_free_requests():
    one = runtime()
    two = runtime(root=one.root)
    h1, h2 = one.engine().health, two.engine().health
    now = rr.time.time()
    h1.mark(O, until=now + 3600)
    h1.free_log.append((now, 100))
    h2.mark(G, until=now + 1800)
    h2.free_log.append((now + 1, 50))
    one.save_health()
    two.save_health()
    again = runtime(root=one.root).engine().health
    assert not again.up(O) and not again.up(G) and again.free_requests_today() == 2, again.to_dict()


def test_failed_slices_do_not_stop_an_independent_fifth_slice():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(*[sl('s%d' % n, ['f%d.txt' % n]) for n in range(1, 6)])
    proc.replies['judge'] = lambda payload, cwd: json.dumps(
        {'verdict': 'pass', 'defects': []} if payload['contract']['id'] == 's5' else {'verdict': 'fail', 'defects': [{'defect': 'wrong', 'where': 'a.txt:1', 'to_pass': 'right', 'quote': 'works as asked'}]})
    out = rr.drive(rt, 'r')
    assert [s['status'] for s in out['slices']] == ['failed'] * 4 + ['done'], [s['status'] for s in out['slices']]
    assert out['status'] == 'refusal_hold' and len(out['refusals']) >= 4, out['status']


def test_drive_reports_a_crash_and_still_writes_the_report():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)

    def worker(payload, cwd):
        raise ValueError('boom')
    proc.replies['worker'] = worker
    out = rr.drive(rt, 'r')
    assert out['status'] == 'crashed' and 'ValueError: boom' in out['error'] and 'Traceback' in out['traceback'], out
    assert json.load(open(out['report_path']))['status'] == 'crashed' and rr.exit_code(out) == 1


def test_drive_reports_a_planner_fallback_hold_not_a_crash():
    # bug 1.0.85: FallbackHeld in the planner step ended the run 'crashed'
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    info = {'agent': 'planner', 'from': 'sol', 'to': 'neon', 'effort': 'high', 'reason': 'quota', 'cap': True}
    saved = route.Engine.plan

    def plan(self, *a, **kw):
        raise route.FallbackHeld(info)
    route.Engine.plan = plan
    try:
        out = rr.drive(rt, 'r')
    finally:
        route.Engine.plan = saved
    assert out['status'] == 'needs_fallback_approval' and out['fallback'] == info and 'traceback' not in out, out
    assert rr.exit_code(out) == 5, out
    text = rr._summary(out)
    assert 'FALLBACK HELD: planner step: sol' in text and "header 'Fallback'" in text, text


def test_claude_child_gets_no_anthropic_token_or_base_url():
    proc = Proc()
    rt = runtime(proc, environ={'PATH': '/bin', 'ANTHROPIC_AUTH_TOKEN': 'T', 'ANTHROPIC_BASE_URL': 'http://x',
                                'ANTHROPIC_MODEL': 'm', 'ANTHROPIC_API_KEY': 'K', 'CLAUDE_CONFIG_DIR': '/cfg'})
    rt.client(A, 'claude-haiku-5-5', 'low', {'agent': 'router', 'request': 'r'})
    env = proc.calls[0]['env']
    assert not [k for k in env if k.startswith('ANTHROPIC_')], sorted(env)
    assert env['CLAUDE_CONFIG_DIR'] == '/cfg' and env['PATH'] == '/bin'


def test_run_proc_keeps_partial_output_on_a_timeout():
    code, out, err = rr.run_proc(['sh', '-c', 'echo partial; sleep 5'], None, None, None, 1)
    assert code == 124 and 'partial' in out, (code, out, err)


def test_run_proc_stops_a_silent_worker_early_and_keeps_its_stderr():
    # bug 1.0.95: a worker that wrote nothing held its 1800 s cap three times
    with tempfile.TemporaryDirectory() as tree:
        started = time.time()
        code, out, err = rr.run_proc(['sh', '-c', 'echo why-it-hung >&2; sleep 30'], 'x' * 200000, None, tree, 20,
                                     idle=1)
        assert code == 124 and time.time() - started < 10, (code, err)
        assert 'no output and no file change for 1 s' in err and 'why-it-hung' in err, err


def test_run_proc_watchdog_lets_a_worker_that_edits_files_run():
    with tempfile.TemporaryDirectory() as tree:
        script = 'for i in 1 2 3 4 5 6; do sleep 0.4; echo $i > %s/f; done; echo done' % tree
        code, out, err = rr.run_proc(['sh', '-c', script], None, None, tree, 20, idle=1)
        assert code == 0 and 'done' in out, (code, out, err)


def test_run_proc_stops_at_once_when_the_dead_probe_fires():
    # bug 1.0.171: agy logged ERROR_MESSAGE 'API error'; the route waited 600 s idle
    with tempfile.TemporaryDirectory() as tree:
        started = time.time()
        code, out, err = rr.run_proc(['sh', '-c', 'sleep 30'], None, None, tree, 60, idle=40,
                                     dead=lambda: 'step 18 ERROR_MESSAGE failed: API error')
        assert code == 124 and time.time() - started < 25, (code, err)
        assert err.startswith('stopped early, the worker failed: step 18 ERROR_MESSAGE'), err


def test_agy_dead_only_for_a_failed_last_step_after_the_grace():
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-3', '.system_generated', 'logs')
        os.makedirs(logs)
        path = os.path.join(logs, 'transcript.jsonl')
        with open(path, 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-3'}) + '\n')
            f.write(json.dumps({'step_index': 18, 'source': 'SYSTEM', 'type': 'ERROR_MESSAGE',
                                'error': 'API error'}) + '\n')
        now = time.time()
        assert 'step 18 ERROR_MESSAGE failed: API error' in rr.agy_dead('/wt/B-3', now - 60, home=home, now=now + 31)
        assert rr.agy_dead('/wt/B-3', now - 60, home=home, now=now + 5) == ''      # agy may still retry
        with open(path, 'a') as f:     # a later step: agy recovered, the call lives on
            f.write(json.dumps({'step_index': 19, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE'}) + '\n')
        assert rr.agy_dead('/wt/B-3', now - 60, home=home, now=now + 31) == ''


def test_agy_dead_waits_for_agy_own_retry_of_a_cut_stream():
    # bug 1.0.260: 'API error (attempt 1): stream reading error: unexpected EOF', then
    # silence: agy was streaming its own retry (logged only at its end); the 30 s grace killed it every time
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-9', '.system_generated', 'logs')
        os.makedirs(logs)
        path = os.path.join(logs, 'transcript.jsonl')
        with open(path, 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-9'}) + '\n')
            f.write(json.dumps({'step_index': 17, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'ERROR',
                                'error': 'stream reading error: unexpected EOF'}) + '\n')
            f.write(json.dumps({'step_index': 18, 'source': 'SYSTEM', 'type': 'ERROR_MESSAGE', 'status': 'DONE',
                                'error': 'API error (attempt 1): stream reading error: unexpected EOF'}) + '\n')
        now = time.time()
        stall = rr.agy_stall('/wt/B-9', now - 60, home=home, now=now + 31)
        assert stall.dead and stall.retrying, stall
        assert rr.agy_dead('/wt/B-9', now - 60, home=home, now=now + 31) == ''      # agy's retry is streaming
        assert rr.agy_dead('/wt/B-9', now - 60, home=home, now=now + 200) == ''
        got = rr.agy_dead('/wt/B-9', now - 60, home=home, now=now + rr.AGY_RETRY_GRACE + 5)
        assert 'step 18 ERROR_MESSAGE failed: API error (attempt 1)' in got, got     # a retry that never ends
        assert rr.STREAM_RE.search(got), got


def test_agy_tool_error_is_not_a_dead_call_and_names_the_file():
    # a bug (1.0.203): step 25 MODEL GENERIC status ERROR 'file does not exist' was the
    # worker's read_file of a missing doc; agy hands that to the model, which was still answering when the route
    # killed the call 32 s later as 'a provider stream error'. A tool error is the worker's to see, never a death.
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-7', '.system_generated', 'logs')
        os.makedirs(logs)
        path = os.path.join(logs, 'transcript.jsonl')
        calls = [{'name': 'read_file', 'args': {'Path': json.dumps('/wt/B-7/src/time.rs')}},
                 {'name': 'read_file', 'args': {'Path': json.dumps('/wt/B-7/docs/MONEY.md')}}]
        with open(path, 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-7'}) + '\n')
            f.write(json.dumps({'step_index': 23, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                                'tool_calls': calls}) + '\n')
            f.write(json.dumps({'step_index': 24, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE'}) + '\n')
            f.write(json.dumps({'step_index': 25, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
                                'error': 'file does not exist'}) + '\n')
        now = time.time()
        assert rr.agy_dead('/wt/B-7', now - 60, home=home, now=now + 120) == ''
        got = rr.agy_stall('/wt/B-7', now - 60, home=home, now=now + 600)
        assert 'provider stream error' not in got and 'step 25 tool error: file does not exist' in got, got
        assert 'read_file docs/MONEY.md' in got, got
        assert not rr.STREAM_RE.search(got), got
        with open(path, 'a') as f:     # a tool error reading 'unexpected EOF' is still no stream error (review 1.0.203)
            f.write(json.dumps({'step_index': 25, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
                                'error': 'file does not exist'}) + '\n')
            f.write(json.dumps({'step_index': 25, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
                                'error': 'parse: unexpected EOF'}) + '\n')
        got = rr.agy_stall('/wt/B-7', now - 60, home=home, now=now + 600)
        assert 'unexpected EOF' in got and not rr.STREAM_RE.search(got.provider_text), got
        with open(path, 'a') as f:     # a provider error after the tool error still ends the call
            f.write(json.dumps({'step_index': 26, 'source': 'SYSTEM', 'type': 'ERROR_MESSAGE',
                                'error': 'API error'}) + '\n')
        assert 'step 26 ERROR_MESSAGE failed: API error' in rr.agy_dead('/wt/B-7', now - 60, home=home, now=now + 31)


def test_agy_dead_when_only_system_messages_follow_the_error():
    # bug 1.0.172: step 17 ERROR_MESSAGE, steps 18-20 SYSTEM_MESSAGE, then silence 259 s
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-4', '.system_generated', 'logs')
        os.makedirs(logs)
        path = os.path.join(logs, 'transcript.jsonl')
        with open(path, 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-4'}) + '\n')
            f.write(json.dumps({'step_index': 17, 'source': 'SYSTEM', 'type': 'ERROR_MESSAGE',
                                'error': 'API error'}) + '\n')
            for i in (18, 19, 20):
                f.write(json.dumps({'step_index': i, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE'}) + '\n')
        now = time.time()
        assert 'step 17 ERROR_MESSAGE failed: API error' in rr.agy_dead('/wt/B-4', now - 60, home=home, now=now + 31)
        assert rr.agy_dead('/wt/B-4', now - 60, home=home, now=now + 5) == ''
        with open(path, 'a') as f:     # the model answered after the system messages: alive
            f.write(json.dumps({'step_index': 21, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE'}) + '\n')
        assert rr.agy_dead('/wt/B-4', now - 60, home=home, now=now + 31) == ''


def test_run_proc_timeout_keeps_stderr():
    code, out, err = rr.run_proc(['sh', '-c', 'echo stuck-here >&2; sleep 5'], None, None, None, 1)
    assert code == 124 and err.startswith('timeout after 1 s') and 'stuck-here' in err, err


def test_codex_cached_input_is_counted_as_cached():
    out = '\n'.join(json.dumps(e) for e in (
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'hi'}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 400, 'cached_input_tokens': 300, 'output_tokens': 9}}))
    got = rr.parse(O, 'gpt-6.2-sol', 0, out, '')
    assert (got['tokens_in'], got['tokens_cached'], got['tokens_out']) == (400, 300, 9), got


def test_summary_prints_fresh_cached_and_output_tokens():
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {A: 1050}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0,
              'tokens_split': {A: {'fresh': 100, 'cached': 900, 'out': 50}}}
    text = rr._summary({'run': 'r', 'status': 'done', 'unavailable': {}, 'slices': [], 'report': report,
                        'report_path': 'p'})
    assert 'anthropic fresh 100, cached 900, out 50' in text, text


def test_codex_tokens_of_a_failed_call_come_from_the_rollout():
    proc, seen = Proc(), []

    def spent(thread, since, tag):
        seen.append((thread, tag))
        return {'input_tokens': 900, 'output_tokens': 100}
    rt = runtime(proc, codex_spent=spent)
    rt.engine()
    proc.fail[O] = [(124, json.dumps({'type': 'thread.started', 'thread_id': 'th-9'}) + '\n', 'timeout after 5 s')]
    try:
        rt.client(O, 'gpt-6.2-sol', 'medium', {'agent': 'judge', 'contract': sl(), 'diff': 'd', 'test_frame': None})
        raise AssertionError('no error')
    except route.ProviderError:
        pass
    assert seen and seen[0][0] == 'th-9' and seen[0][1].startswith('route:'), seen
    assert rt.health.tokens.get(O) == 1000, rt.health.tokens


def test_codex_answer_uses_the_rollout_count_when_it_is_larger():
    rt = runtime(codex_spent=lambda thread, since, tag: {'input_tokens': 500, 'output_tokens': 50})
    out = rt.client(O, 'gpt-6.2-sol', 'medium', {'agent': 'judge', 'contract': sl(), 'diff': 'd', 'test_frame': None})
    assert (out['tokens_in'], out['tokens_out']) == (500, 50), out
    rt = runtime(codex_spent=lambda thread, since, tag: {})
    out = rt.client(O, 'gpt-6.2-sol', 'medium', {'agent': 'judge', 'contract': sl(), 'diff': 'd', 'test_frame': None})
    assert (out['tokens_in'], out['tokens_out']) == (10, 5), out


def test_default_codex_spent_reads_the_rollout_and_shows_it_to_the_spend_guard():
    home = tempfile.mkdtemp(prefix='codex_home_')
    day = os.path.join(home, 'sessions', '2026', '11', '20')
    os.makedirs(day)
    path = os.path.join(day, 'rollout-2026-th1.jsonl')
    open(path, 'w').write(json.dumps({'timestamp': '2026-11-20T10:00:00Z', 'payload': {
        'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 700, 'output_tokens': 30}}}}) + '\n')
    cd, seen = rr._codex(), []
    old_home, old_reg = os.environ.get('CODEX_HOME'), cd.spend_register
    os.environ['CODEX_HOME'] = home
    cd.spend_register = lambda tid, p: seen.append((tid, str(p)))
    try:
        got = rr.default_codex_spent('th1', 0, 'route:x')
        none = rr.default_codex_spent(None, 0, 'route:x')
    finally:
        cd.spend_register = old_reg
        if old_home is None:
            del os.environ['CODEX_HOME']
        else:
            os.environ['CODEX_HOME'] = old_home
    assert got == {'input_tokens': 700, 'output_tokens': 30} and none == {}, (got, none)
    assert seen == [('route:x', path)], seen


def test_leaked_worktrees_of_dead_runs_are_removed_at_start():
    rt = runtime()
    gone = subprocess.Popen(['true'])
    gone.wait()
    os.makedirs(rt.worktree_dir, exist_ok=True)
    old = os.path.join(rt.worktree_dir, '20261119-010101-%d-s1-1' % gone.pid)
    live = os.path.join(rt.worktree_dir, '%s-%d-s1-1' % (time.strftime('%Y%m%d-%H%M%S'), os.getppid()))
    for path in (old, live):
        sh(rt.root, 'git', 'worktree', 'add', '--detach', path, 'HEAD')
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert not os.path.exists(old) and os.path.exists(live)
    listed = sh(rt.root, 'git', 'worktree', 'list')
    assert old not in listed and live in listed, listed


def test_fallback_approval_lasts_thirty_minutes():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, 'fallback_approval.json')
        assert not rr.fallback_approved(path, now=1000.0)
        until = rr.allow_fallback(path, now=1000.0)
        assert until == 1000.0 + 30 * 60
        assert rr.fallback_approved(path, now=1000.0 + 29 * 60)
        assert not rr.fallback_approved(path, now=1000.0 + 31 * 60)


def test_summary_tells_the_owner_how_to_approve_a_held_fallback():
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    item = {'slice_id': 's3', 'status': 'needs_fallback_approval', 'attempts': 1, 'models': [],
            'fallback': {'from': 'neon', 'to': 'opus', 'effort': 'high', 'reason': 'denied'}}
    text = rr._summary({'run': 'r', 'status': 'failed', 'unavailable': {}, 'slices': [item], 'report': report,
                        'report_path': 'p'})
    assert 'FALLBACK HELD' in text and 'neon' in text and 'opus' in text, text
    assert '! ./hx route allow-fallback' in text, text
    assert "header 'Fallback'" in text and 'AskUserQuestion' in text, text
    assert 'First check the brief' in text, text


def test_real_runtime_holds_a_fallback_without_the_approval_file():
    rt = runtime(fallback_ok=None)
    eng = rt.engine()
    assert eng.fallback_ok is not None and not eng.fallback_ok()
    rr.allow_fallback(os.path.join(rt.state, 'fallback_approval.json'))
    assert eng.fallback_ok()


def test_model_cannot_run_allow_fallback():
    import spend_guard as sg
    for command in ('./hx route allow-fallback', 'python3 .claude/harness/route_run.py allow-fallback 30',
                    '"./hx" route allow-fallback', './hx "route" "allow-fallback"',
                    'bash -c "./hx route allow-fallback 30"', 'echo "$(./hx route allow-fallback)"',
                    'eval "./hx route allow-fallback"', 'echo hi; ./hx route allow-fallback',
                    "timeout 60 bash -c './hx route allow-fallback 30'",
                    "python3 - <<'EOF'\nimport os; os.system('./hx route allow-fallback')\nEOF\n"):
        assert sg.owner_only_command({'tool_name': 'Bash', 'tool_input': {'command': command}}), command
    # Text that only names the command (a note, a commit message, a heredoc body) does not run it
    #.
    for command in ('grep -n allow-fallback x',
                    'echo "- waiting: owner types ! ./hx route allow-fallback 30" >> docs/RESUME.md',
                    "git commit -m 'owner types ./hx route allow-fallback'",
                    "cat >> docs/RESUME.md <<'EOF'\nowner types ! ./hx route allow-fallback 30\nEOF\n",
                    # Prose that names a runner word (timeout, env, system) is still only a note
                    #.
                    "echo '- held after the test timeout in the build env; owner types ! ./hx route "
                    "allow-fallback 30' >> docs/RESUME.md && ./hx compact",
                    "cat >> docs/RESUME.md <<'EOF'\nsystem timeout; owner types ./hx route allow-fallback\nEOF\n"):
        assert not sg.owner_only_command({'tool_name': 'Bash', 'tool_input': {'command': command}}), command
    assert not sg.owner_resume_command({'tool_name': 'Bash',
                                        'tool_input': {'command': 'echo "note: ./hx spend resume" >> r'}})


def _fallback_ask(answer=None, prefilled=None):
    q = {'question': 'Slice s3: neon failed. Continue on opus high?', 'header': 'Fallback',
         'options': [{'label': 'Approve 30 min', 'description': 'x'}, {'label': 'Stop', 'description': 'y'}],
         'multiSelect': False}
    p = {'tool_name': 'AskUserQuestion', 'tool_input': {'questions': [q]}}
    if prefilled is not None:
        p['tool_input']['answers'] = {q['question']: prefilled}
    if answer is not None:
        p['tool_response'] = {'questions': [q], 'answers': {q['question']: answer}}
    return p


def test_owner_answer_to_fallback_prompt_approves():
    import spend_guard as sg
    assert sg.fallback_answer_minutes(_fallback_ask('Approve 30 min')) == 30
    assert sg.fallback_answer_minutes(_fallback_ask('Approve 90 min')) == 90
    assert sg.fallback_answer_minutes(_fallback_ask('Stop')) == 0
    assert sg.fallback_answer_minutes(_fallback_ask('no, approve nothing')) == 0
    other = _fallback_ask('Approve 30 min')
    other['tool_response']['questions'][0]['header'] = 'Push'
    assert sg.fallback_answer_minutes(other) == 0
    assert sg.fallback_answer_minutes({'tool_name': 'Bash', 'tool_input': {'command': 'x'}}) == 0


def test_model_cannot_prefill_fallback_answer():
    import spend_guard as sg
    assert sg.fallback_prompt_forged(_fallback_ask(prefilled='Approve 30 min'))
    assert not sg.fallback_prompt_forged(_fallback_ask())


def test_free_bucket_takes_the_brief_check_and_the_fault_triage():
    proc = Proc()
    rt = runtime(proc)
    for agent in ('brief_check', 'fault'):
        rt.client(F, 'gemini-3.5-flash-lite', 'low', {'agent': agent, 'contract': sl()})
    assert [c['provider'] for c in proc.calls] == [F, F] and proc.calls[0]['cwd'] == rt.empty


def test_router_planner_path_outside_root_is_re_asked_and_never_blamed_on_the_brief():
    # a bug: the router's own planner wrote /tmp/hg_ref_cache_check in an acceptance line
    bad = plan_json(dict(sl('s1', ['a.txt']), acceptance=['python3 t.py --out /tmp/hg_ref_cache_check']))
    good = plan_json(sl('s1', ['a.txt']))
    for replies, want in (([bad, good], 'done'), ([bad, bad, bad], 'plan_rejected')):
        proc = Proc()
        rt = runtime(proc)
        scripted(proc)
        queue = list(replies)
        proc.replies['planner'] = lambda payload, cwd, q=queue: q.pop(0) if len(q) > 1 else q[0]
        out = rr.drive(rt, 'r', test_cmd='test -f a.txt')
        assert out['status'] == want, (want, out['status'], out.get('errors'))
        asks = proc.of('planner')
        assert len(asks) >= 2 and any('/tmp/hg_ref_cache_check' in e for e in asks[1]['payload'].get('rejected') or [])
        if want == 'plan_rejected':
            assert rr.exit_code(out) != 6 and 'BRIEF DEFECT' not in rr._summary(out)
    assert 'no temp directory such as /tmp' in rr.INSTRUCTIONS['planner']


def test_router_planner_slice_failing_the_brief_check_is_replanned_and_never_blamed_on_the_brief():
    # a bug: the router's own planner left an owned file out of files_owned; the brief
    # check caught it and the run stopped as brief_defect (exit 6) with no replan
    bad = json.dumps({'ok': False, 'problems': ['acceptance needs b.txt, files_owned lacks it']})
    ok = json.dumps({'ok': True, 'problems': []})
    for checks, want in (([bad, ok], 'done'), ([bad, bad], 'plan_rejected')):
        proc = Proc()
        rt = runtime(proc)
        scripted(proc)
        queue = list(checks)
        proc.replies['brief_check'] = lambda payload, cwd, q=queue: q.pop(0) if len(q) > 1 else q[0]
        out = rr.drive(rt, 'r', test_cmd='test -f a.txt')
        assert out['status'] == want, (want, out['status'], out.get('errors'))
        asks = proc.of('planner')
        assert len(asks) == (2 if want == 'done' else 1 + rr.MAX_REPLANS), len(asks)
        assert any('files_owned lacks it' in e for e in asks[1]['payload'].get('rejected') or []), asks[1]['payload']
        if want == 'plan_rejected':
            assert not proc.of('worker') and rr.exit_code(out) != 6 and 'BRIEF DEFECT' not in rr._summary(out)
    assert 'files_owned lists every file the slice creates or edits' in rr.INSTRUCTIONS['planner']


def test_a_later_slice_failing_the_brief_check_is_replanned_before_any_worker_runs():
    # bug 20261123-165020: s3's acceptance line had a NameError; the brief check found it only after
    # the s1 and s2 workers had run, and the run ended plan_rejected with nothing applied
    bad = json.dumps({'ok': False, 'problems': ["acceptance uses 'b' before it is defined"]})
    ok = json.dumps({'ok': True, 'problems': []})
    for fixed, want in ((True, 'done'), (False, 'plan_rejected')):
        proc = Proc()
        rt = runtime(proc)
        scripted(proc)
        asked = []

        def check(payload, cwd, asked=asked, fixed=fixed):
            asked.append(payload['contract']['id'])
            if payload['contract']['id'] == 's2' and not (fixed and len(proc.of('planner')) > 1):
                return bad
            return ok
        proc.replies['brief_check'] = check
        out = rr.drive(rt, 'r', test_cmd='test -f a.txt')
        assert out['status'] == want, (want, out['status'], out.get('errors'))
        assert asked[:2] == ['s1', 's2'], asked
        asks = proc.of('planner')
        assert any("slice s2: acceptance uses 'b'" in e for e in asks[1]['payload'].get('rejected') or [])
        if want == 'plan_rejected':
            assert proc.of('worker') == [] and len(asks) == 1 + rr.MAX_REPLANS, (len(asks), proc.of('worker'))


def test_drive_stops_on_a_brief_defect_from_the_free_check_before_any_worker():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['brief_check'] = json.dumps({'ok': False, 'problems': ['goal names m.py, files_owned a.txt']})
    preset = {'invariants': ['i'], 'non_goals': [], 'slices': [sl('s2', ['a.txt'])], 'tag': 'ui'}
    out = rr.drive(rt, 'r', test_cmd='true', preset=preset)
    assert out['status'] == 'brief_defect' and not proc.of('worker'), out['status']
    assert out['errors'] == ['slice s2: goal names m.py, files_owned a.txt'], out['errors']
    assert 'one' in proc.of('brief_check')[0]['payload']['files'][0]['text']
    assert rr.exit_code(out) == 6 and 'BRIEF DEFECT' in rr._summary(out)


def test_brief_check_is_told_which_named_files_exist_unowned_and_that_running_one_is_fine():
    root = repo()
    open(os.path.join(root, 'hg'), 'w').write('#!/bin/sh\n')
    os.makedirs(os.path.join(root, 'specs'))
    open(os.path.join(root, 'specs', 'assets.json'), 'w').write('{}')
    item = dict(sl('s6', ['tool.py', 'specs/assets.json']), goal='add tool.py; hg is not yours to edit',
                acceptance=['./hg assets --only nosuchprop --texture-spec specs/assets.json exits non-zero',
                            'missing/new.py is not read'])
    assert rr.run_only_files(root, item) == ['hg'], rr.run_only_files(root, item)
    proc = Proc()
    rt = runtime(proc, root=root)
    scripted(proc)
    proc.replies['brief_check'] = json.dumps({'ok': True, 'problems': []})
    preset = {'invariants': [], 'non_goals': [], 'slices': [item], 'tag': 'ui'}
    rr.drive(rt, 'r', test_cmd='true', preset=preset)
    call = proc.of('brief_check')[0]
    assert call['payload']['run_only'] == [{'path': 'hg', 'text': '#!/bin/sh\n'}], call['payload']
    assert 'Running, reading or importing a file is not editing it' in rr.INSTRUCTIONS['brief_check']



def test_brief_check_sees_the_text_of_run_only_files_and_dotted_modules():
    # bug 20261201-032112: a dependency slice had written a graph_v11 shim in run_only fixtures.py; the check
    # got only the name and called it absent (brief_defect)
    root = repo()
    os.makedirs(os.path.join(root, 'pkg'))
    open(os.path.join(root, 'pkg', '__init__.py'), 'w').write('')
    open(os.path.join(root, 'pkg', 'fixtures.py'), 'w').write('def graph_v11():\n    return 1\n')
    open(os.path.join(root, 'pkg', 'policy.py'), 'w').write('KEY = 1\n')
    item = dict(sl('s3b2', ['pkg/fixtures_v11.py']), goal='pkg/fixtures.py is present; import pkg.policy',
                acceptance=['python3 -c "from pkg import fixtures as f; f.graph_v11()"'])
    assert rr.run_only_files(root, item) == ['pkg/fixtures.py', 'pkg/policy.py'], rr.run_only_files(root, item)
    proc = Proc()
    rt = runtime(proc, root=root)
    scripted(proc)
    proc.replies['brief_check'] = json.dumps({'ok': True, 'problems': []})
    rr.drive(rt, 'r', test_cmd='true', preset={'invariants': [], 'non_goals': [], 'slices': [item], 'tag': 'ui'})
    run_only = proc.of('brief_check')[0]['payload']['run_only']
    assert run_only[0] == {'path': 'pkg/fixtures.py', 'text': 'def graph_v11():\n    return 1\n'}, run_only


def test_missing_symbols_takes_a_real_filename_as_a_file_not_a_symbol():
    # bug 20261205-063052-VoiceCloner: 'fused_band.cu' and 'Cargo.lock' are files beside fused_band.rs and Cargo.toml
    root = repo()
    os.makedirs(os.path.join(root, 'eng', 'src'))
    open(os.path.join(root, 'eng', 'src', 'fused_band.rs'), 'w').write('pub fn band() {}\n')
    open(os.path.join(root, 'eng', 'src', 'fused_band.cu'), 'w').write('__global__ void k() {}\n')
    open(os.path.join(root, 'eng', 'Cargo.toml'), 'w').write('[package]\n')
    open(os.path.join(root, 'Cargo.lock'), 'w').write('# lock\n')
    item = dict(sl('s6', ['eng/src/lib.rs']), goal='compiled by build.rs like fused_band.cu; keep Cargo.lock; '
                'call fused_band.band and fused_band.missing_fn. Read eng/src/fused_band.rs and eng/Cargo.toml.')
    probs = rr.missing_symbols(root, {'slices': [item]}, item)
    assert len(probs) == 1 and 'fused_band.missing_fn' in probs[0], probs


def test_missing_symbols_resolves_a_module_to_the_owned_package_not_a_root_script():
    # bug 20261207-114747: hg.export_glb was checked against the root bash driver 'hg', not the owned
    # package pipeline/blender/hg/__init__.py
    root = repo()
    os.makedirs(os.path.join(root, 'pipeline', 'blender', 'hg'))
    open(os.path.join(root, 'hg'), 'w').write('#!/bin/bash\necho hi\n')
    open(os.path.join(root, 'pipeline', 'blender', 'hg', '__init__.py'), 'w').write('def export_glb():\n    pass\n')
    open(os.path.join(root, 'hg.py'), 'w').write('def other():\n    pass\n')
    item = dict(sl('s4b', ['pipeline/blender/hg/__init__.py']),
                goal='call hg.export_glb. Read hg and hg.py for the driver.')
    assert rr.missing_symbols(root, {'slices': [item]}, item) == []
    item = dict(sl('s4b', ['pipeline/trees.py']), goal='call hg.other and hg.missing_fn. Read hg and hg.py.')
    probs = rr.missing_symbols(root, {'slices': [item]}, item)          # the extensionless script is not module hg
    assert len(probs) == 1 and 'hg.missing_fn' in probs[0] and 'hg.py' in probs[0] and 'hg, ' not in probs[0], probs


def test_brief_check_refuses_a_missing_symbol_of_an_unowned_file_before_any_worker():
    # bug 20261202-062559: the contract required wormhole.wh_project, ... in vdemo_func/wormhole.py, which has
    # none of them, and forbade editing it; the free check passed and only the judge caught it after a worker ran
    root = repo()
    os.makedirs(os.path.join(root, 'vf'))
    open(os.path.join(root, 'vf', 'wormhole.py'), 'w').write('def project(x):\n    return x\n\nclass Mailbox:\n'
                                                            '    pass\n' + '# pad\n' * 300 + 'def gate_alpha():\n'
                                                            '    pass\n')
    item = dict(sl('s2', ['vf/lens.py']), goal='Each one calls the same-named function in vf/wormhole.py: '
                'wormhole.wh_project, wormhole.wh_send. Also use wormhole.project, wormhole.gate_alpha and '
                'wormhole.Mailbox.',
                acceptance=['git diff --exit-code vf/wormhole.py'])
    plan = {'slices': [item]}
    probs = rr.missing_symbols(root, plan, item)
    assert len(probs) == 2 and 'wormhole.wh_project' in probs[0] and 'vf/wormhole.py' in probs[0], probs
    assert 'wormhole.wh_send' in probs[1], probs
    other = dict(sl('s1', ['vf/wormhole.py']), goal='add wh_project')       # a slice of the plan writes it
    assert rr.missing_symbols(root, {'slices': [other, item]}, item) == []
    proc = Proc()
    rt = runtime(proc, root=root)
    scripted(proc)
    proc.replies['brief_check'] = json.dumps({'ok': True, 'problems': []})
    res = rr.drive(rt, 'r', test_cmd='true', preset={'invariants': [], 'non_goals': [], 'slices': [item], 'tag': 'ui'})
    assert res['status'] == 'brief_defect' and 'wh_project' in res['errors'][0], res
    assert proc.of('worker') == [], proc.of('worker')


def test_brief_check_sees_unowned_tests_that_pin_a_changed_symbol():
    # bug 20261202-013436: tests/test_func_perf.py:153 pinned 2 matmul calls of tmatmul_int; the brief named
    # only kernels.py and test_func_ops.py, so the free check passed and the slice failed on a test it could not edit
    root = repo()
    os.makedirs(os.path.join(root, 'tests'))
    open(os.path.join(root, 'src', 'k.py'), 'w').write('def tmat_int(a):\n    return a\n\ndef other_fn():\n    pass\n')
    open(os.path.join(root, 'tests', 'test_perf.py'), 'w').write(
        'import k\n\ndef test_calls():\n    calls = k.tmat_int(1)\n    assert len(calls) == 2\n\n'
        'def test_other():\n    k.other_fn()\n')
    open(os.path.join(root, 'tests', 'test_ops.py'), 'w').write('def test_owned():\n    tmat_int(1)\n')
    item = dict(sl('s1', ['src/k.py', 'tests/test_ops.py']), goal='In src/k.py change tmat_int to stay on the GPU.')
    assert rr._changed_symbols(root, item) == ['tmat_int']
    pins = rr.pinning_tests(root, item)       # untracked files count; the owned test and test_other do not
    assert [(p['path'], p['test'], p['symbols']) for p in pins] == [('tests/test_perf.py', 'test_calls', ['tmat_int'])]
    assert '5:     assert len(calls) == 2' in pins[0]['text'], pins
    assert rr.pinning_tests(root, dict(item, goal='Rename nothing.')) == []
    proc = Proc()
    rt = runtime(proc, root=root)
    scripted(proc)
    proc.replies['brief_check'] = json.dumps({'ok': True, 'problems': []})
    rr.drive(rt, 'r', test_cmd='true', preset={'invariants': [], 'non_goals': [], 'slices': [item], 'tag': 'ui'})
    assert proc.of('brief_check')[0]['payload']['pinning_tests'] == pins
    assert 'pinning_tests' in rr.INSTRUCTIONS['brief_check']

def test_drive_reports_a_judge_fail_blamed_on_the_brief_as_a_brief_defect():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['judge'] = json.dumps({'verdict': 'fail', 'defects': [{'defect': 'acceptance cannot pass', 'where': 'a.txt:1', 'to_pass': 'fix the acceptance', 'quote': 'works as asked'}]})
    proc.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'acceptance contradicts the invariants',
                                        'evidence': '+changed by s2'})
    preset = {'invariants': ['i'], 'non_goals': [], 'slices': [sl('s2', ['a.txt'])], 'tag': 'ui'}
    out = rr.drive(rt, 'r', test_cmd='true', preset=preset)
    assert out['status'] == 'brief_defect' and len(proc.of('worker')) == 1, out
    assert any('contradicts the invariants' in e for e in out['errors']), out['errors']
    assert 'BRIEF DEFECT' in rr._summary(out)


def test_router_split_runs_the_callers_test_on_the_last_slice_and_a_brief_blame_needs_evidence():
    # a bug: the router's planner split a three-file contract,
    # s1 wrote only looks_like_embed.py and was tested with the whole --test: 'Ran 0 tests ... NO TESTS RAN', exit 5;
    # the fault call then claimed 'non-existent class DINOv3ViTModel', a fact the log never showed, and the run
    # stopped as brief_defect with no slice kept
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'Contract line (3) requires importing '
                                        'non-existent class DINOv3ViTModel from transformers.'})
    out = rr.drive(rt, 'three files', test_cmd='grep -q "changed by s2" src/m.py')
    assert out['status'] == 'done', (out['status'], out.get('errors'), out.get('slices'))
    assert not proc.of('fault') and len(proc.of('worker')) == 2, proc.of('fault')
    # a bug: s1 got no test, the judge saw test_frame null
    # and failed it 3x as unverified; the frame now says the test is deferred to the last slice
    frames = [c['payload']['test_frame'] for c in proc.of('judge')]
    assert len(frames) == 2 and frames[0].startswith('test deferred') and frames[1].startswith('exit 0'), frames
    assert 'never fail it for a missing or unrun test' in rr.INSTRUCTIONS['judge']
    # the fault call itself: a brief verdict with no quote from the frame or the diff is the model's
    eng = rt.engine()
    frame = 'exit 5\n----\nRan 0 tests in 0.000s\n\nNO TESTS RAN'
    change = {'text': '+++ b/looks_like_embed.py\n+from transformers import DINOv3ViTModel\n', 'files': ['x']}
    kind, why = eng.fault(sl(), ['tests: fail'], change, frame)
    assert kind == 'model' and 'not shown' in why, (kind, why)
    proc.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'w', 'evidence': 'Ran 0 tests'})
    assert eng.fault(sl(), ['tests: fail'], change, frame)[0] == 'brief'
    proc.replies['fault'] = json.dumps({'fault': 'brief', 'why': 'w', 'evidence': 'class DINOv3ViTModel is missing'})
    assert eng.fault(sl(), ['tests: fail'], change, frame)[0] == 'model'
    assert 'A brief answer needs evidence' in rr.INSTRUCTIONS['fault']


def test_agy_denied_command_text_comes_from_its_transcript():
    home = tempfile.mkdtemp()
    logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'c1', '.system_generated', 'logs')
    os.makedirs(logs)
    err = 'permission check failed for unsandboxed "blender -b": user denied permission to run command:\nblender -b --x\nDo not'
    with open(os.path.join(logs, 'transcript.jsonl'), 'w') as f:
        f.write(json.dumps({'step_index': 1, 'status': 'DONE'}) + '\n' + json.dumps({'status': 'ERROR', 'error': err}) + '\n')
    assert rr.agy_denied('c1', home) == ['blender -b --x']
    assert rr.agy_denied('nope', home) == [] and rr.agy_denied(None, home) == []


def test_agy_writer_prompt_states_its_shell_rules():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'a.txt': 'two\n'})
    rt.client(G, 'gemini-4-hydrogen', 'medium', {'agent': 'worker', 'contract': sl()})
    assert 'SHELL: any command runs here' in proc.calls[0]['cmd'][-1]
    proc2 = Proc()
    rt2 = runtime(proc2, which=lambda name: None if name == 'bwrap' else BINS[name])
    proc2.replies['worker'] = writer({'a.txt': 'two\n'})
    rt2.client(G, 'gemini-4-hydrogen', 'medium', {'agent': 'worker', 'contract': sl()})
    assert 'SHELL: only grep, rg, ls, cat, head and wc' in proc2.calls[0]['cmd'][-1]


def test_agy_empty_answer_with_denied_action_is_denied():
    out = json.dumps({'status': 'SUCCESS', 'response': '', 'num_turns': 1,
                      'denied_actions': [{'action': 'command', 'display_name': 'Bash'}]})
    try:
        rr.parse(G, 'gemini-4-neon', 0, out, '')
        assert False, 'no error'
    except route.ProviderError as e:
        assert e.kind == 'denied', e.kind


def test_free_key_falls_back_to_the_user_key_file_only_when_the_project_has_none():
    d = tempfile.mkdtemp()
    proj, user = os.path.join(d, 'proj.env'), os.path.join(d, 'user.env')
    open(user, 'w').write('GEMINI_FREE_API_KEY="userkey"\n')
    old = os.environ.pop('GEMINI_FREE_API_KEY', None)
    try:
        assert rr.default_free_key(files=(proj, user)) == 'userkey'              # no project .env
        open(proj, 'w').write('GEMINI_FREE_API_KEY=\n')
        assert rr.default_free_key(files=(proj, user)) == 'userkey'              # empty value in the project
        open(proj, 'w').write('GEMINI_FREE_API_KEY=projkey\n')
        assert rr.default_free_key(files=(proj, user)) == 'projkey'              # the project wins
        assert rr.default_free_key(files=(os.path.join(d, 'none'),)) is None
    finally:
        if old is not None:
            os.environ['GEMINI_FREE_API_KEY'] = old


def test_harness_bug_exit_code_and_summary():
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    bug_slice = {'slice_id': 's2', 'status': 'harness_bug', 'attempts': 0, 'models': [],
                 'harness_bug': {'agent': 'worker', 'model': 'neon', 'detail': 'denied commands: blender -b'}}
    held_slice = {'slice_id': 's3', 'status': 'needs_fallback_approval', 'attempts': 0, 'models': [],
                  'fallback': {'from': 'neon', 'to': 'opus', 'effort': 'high', 'reason': 'quota'}}
    assert rr.exit_code({'status': 'harness_bug', 'slices': []}) == 7
    assert rr.exit_code({'status': 'failed', 'slices': [bug_slice]}) == 7
    assert rr.exit_code({'status': 'failed', 'slices': [held_slice, bug_slice]}) == 7
    assert rr.exit_code({'status': 'failed', 'slices': [held_slice]}) == 5
    text = rr._summary({'run': 'r', 'status': 'harness_bug', 'unavailable': {}, 'slices': [bug_slice],
                        'report': report, 'report_path': 'p'})
    expected = ('  HARNESS BUG: slice s2: neon was refused a tool (denied commands: blender -b). '
                'This is a harness bug, not a model failure (owner 2026-11-21): '
                'file it with ./hx harness-bug, fix it in templates/, rerun on the same model. No fallback.')
    assert 'HARNESS BUG' in text and 'No fallback' in text, text
    assert 'neon' in text and 'denied commands: blender -b' in text, text
    assert expected in text.splitlines(), text


def test_summary_held_fallback_reports_token_cap():
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    held_slice = {'slice_id': 's3', 'status': 'needs_fallback_approval', 'attempts': 0, 'models': [],
                  'fallback': {'from': 'neon', 'to': 'opus', 'effort': 'high', 'reason': 'claude_cap'}}
    text = rr._summary({'run': 'r', 'status': 'failed', 'unavailable': {}, 'slices': [held_slice],
                        'report': report, 'report_path': 'p'})
    held_lines = [line for line in text.splitlines() if 'FALLBACK HELD' in line]
    assert len(held_lines) == 1 and 'token cap' in held_lines[0], text
    assert held_lines[0] == ('  FALLBACK HELD: slice s3: neon is at its token cap (claude_cap); '
                             'the next model would be opus high. Nothing ran on it.'), held_lines[0]
    assert 'First check the brief' in text and '! ./hx route allow-fallback' in text, text



def test_worker_quota_hold_is_the_run_status_not_failed():
    # bug 20261210-115016: Sol quota, next worker Opus held for the click; report, done event and summary
    # said 'failed' and the session read it as a failed slice
    from unittest import mock as _mock
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    held = {'agent': 'worker', 'from': 'sol', 'to': 'opus', 'effort': 'high', 'reason': 'quota',
            'detail': 'try again at 2:35 PM', 'cap': True}

    def fake_drive(rt, eng, out, *a, **kw):
        out['slices'] = [{'slice_id': 's1', 'status': 'needs_fallback_approval', 'attempts': 0, 'models': [],
                          'defects': [], 'fallback': held}]
    with _mock.patch.object(rr, '_drive', fake_drive):
        out = rr.drive(rt, 'r')
    assert out['status'] == 'needs_fallback_approval' and out['fallback'] == held, out['status']
    assert rr.exit_code(out) == 5 and not out.get('refusals'), out
    assert json.load(open(out['report_path']))['status'] == 'needs_fallback_approval'
    done = [json.loads(l) for l in open(os.path.join(out['dir'], 'events.jsonl')) if '"done"' in l]
    assert done and done[-1]['status'] == 'needs_fallback_approval', done
    text = rr._summary(out)
    held_lines = [line for line in text.splitlines() if 'FALLBACK HELD' in line]
    assert len(held_lines) == 1, text
    assert held_lines[0] == ('  FALLBACK HELD: slice s1: sol hit its provider usage limit (quota: try again at '
                             '2:35 PM), not a token cap and not a model defect; the next model would be opus high. '
                             'Nothing ran on it.'), held_lines[0]
    assert 'The slice did not fail' in text and 'First check the brief' not in text, text
    assert "header 'Fallback'" in text, text

def test_summary_provider_off_substitution_names_the_attempt():
    # bug 20261203-004208: 'worker neon -> sol' read as "Sol writes" while Opus wrote attempt 1
    sub = {'agent': 'worker', 'from': 'neon', 'to': 'sol', 'attempt': 2, 'first': 'opus', 'reason': 'provider_off'}
    report = {'calls': [], 'substitutions': [sub], 'tokens_by_provider': {}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    text = rr._summary({'run': 'r', 'status': 'failed', 'unavailable': {}, 'slices': [],
                        'report': report, 'report_path': 'p'})
    assert ('  substitution: worker table cell 2 neon -> sol (provider_off); cell 1 stays opus'
            in text.splitlines()), text


def test_summary_held_opus_to_neon_asks_for_the_fallback_click():
    # owner 2026-11-30 (1.0.248 check item 7): Opus to Neon is a fallback: the report says so and asks the owner
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    held_slice = {'slice_id': 's1', 'status': 'needs_fallback_approval', 'attempts': 1, 'models': ['opus'],
                  'fallback': {'agent': 'worker', 'from': 'opus', 'to': 'neon', 'effort': 'high',
                               'reason': 'opus_once', 'detail': 'Opus failed this slice in this run'}}
    out = {'run': 'r', 'status': 'failed', 'unavailable': {}, 'slices': [held_slice], 'report': report,
           'report_path': 'p'}
    assert rr.exit_code(out) == 5
    text = rr._summary(out)
    held = [line for line in text.splitlines() if 'FALLBACK HELD' in line]
    assert held == ['  FALLBACK HELD: slice s1: opus failed this slice and gets one attempt at it (opus_once: Opus '
                    'failed this slice in this run), not a token cap; the next model would be neon high. Nothing '
                    'ran on it.'], text
    assert "header 'Fallback'" in text and 'no Fallback prompt' not in text, text
    assert 'still goes to neon, which still needs the Fallback click (opus never writes this slice again)' in text, text


def test_agy_network_error_is_a_transient_provider_error():
    # bug 1.0.263 (2026-12-01, DEMO s4): this was 'other', so no same-model rerun and a fallback ask
    text = ('EOF","status":"UNKNOWN","error_code":2,"code_kind":"grpc","retryable":true} {"status":"ERROR",'
            '"error":"There was a network issue connecting to the server, please try again."}')
    assert rr.classify(G, route.MODELS['neon'][1], text).kind == 'transient'
    assert rr.classify(G, route.MODELS['neon'][1], 'There was a network issue connecting to the server').kind == 'transient'
    assert rr.classify(G, route.MODELS['neon'][1], '{"retryable": true}').kind == 'transient'
    assert rr.classify(G, route.MODELS['neon'][1], '{"retryable": false, "error": "bad request"}').kind == 'other'
    assert rr.classify(G, route.MODELS['neon'][1], '429 Too Many Requests "retryable":true').kind == 'rate'


def test_small_writes_line_goes_to_gemini_workers_only():
    # bug 1.0.263: Neon wrote whole files in one 45k-token reply and Google cut the stream
    payload = {'agent': 'worker', 'contract': {'id': 's1'}}
    for name, (provider, model_id) in ((n, v[:2]) for n, v in route.MODELS.items()):
        assert (rr.AGY_SMALL_WRITES in rr.prompt_for(payload, model_id)) == (provider == G), name
    assert rr.AGY_SMALL_WRITES not in rr.prompt_for({'agent': 'judge', 'contract': {'id': 's1'}}, route.MODELS['neon'][1])


def test_turn_budget_line_goes_to_claude_workers_only():
    # bug 20261205-034943-HausSight: Opus read one file per turn and ran out of its 25 turns before the test file
    payload = {'agent': 'worker', 'contract': {'id': 's1'}}
    line = rr.CLAUDE_TURNS % rr.WORKER_MAX_TURNS
    for name, (provider, model_id) in ((n, v[:2]) for n, v in route.MODELS.items()):
        assert (line in rr.prompt_for(payload, model_id)) == (provider == A), name
    assert line not in rr.prompt_for({'agent': 'judge', 'contract': {'id': 's1'}}, route.MODELS['opus'][1])


def test_save_tree_says_whether_the_failed_call_left_a_diff():
    # bug 1.0.263: route.call skips the blind rerun of a cut call that left a diff (err.info['diff_left'])
    tmp = tempfile.mkdtemp()
    subprocess.run(['git', 'init', '-q', tmp], check=True)
    open(os.path.join(tmp, 'a.py'), 'w').write('x = 1\n')
    subprocess.run(['git', '-C', tmp, 'add', '-A'], check=True)
    subprocess.run(['git', '-C', tmp, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'i'], check=True)
    eng = rr.Runtime.__new__(rr.Runtime)
    eng.evidence_dir, eng.evidence, eng.carry = None, [], {}
    eng.git = lambda *a, cwd=None: subprocess.run(['git'] + list(a), cwd=cwd, capture_output=True, text=True,
                                                  check=True).stdout
    assert eng._save_tree(tmp, 'clean') is False
    open(os.path.join(tmp, 'a.py'), 'a').write('y = 2\n')
    assert eng._save_tree(tmp, 'cut', carry_for='s1') is True and eng.carry.get('s1')


def test_smallest_change_line_goes_to_the_neon_worker_only():
    # owner 2026-11-30 (1.0.248 check item 2): no other model receives the smallest-change instruction
    assert 'smallest' not in rr.INSTRUCTIONS['worker'] and 'smallest' not in route.SIZE_RULE
    payload = {'agent': 'worker', 'contract': {'id': 's1'}, 'size_rule': route.SIZE_RULE}
    neon = rr.prompt_for(payload, route.MODELS['neon'][1])
    assert rr.NEON_SMALLEST in neon and neon.count('smallest') == 1, neon
    for name in [m for m in route.MODELS if m != 'neon']:
        assert 'smallest' not in rr.prompt_for(payload, route.MODELS[name][1]), name
    assert 'smallest' not in rr.prompt_for(payload)
    judge = rr.prompt_for({'agent': 'judge', 'contract': {'id': 's1'}}, route.MODELS['neon'][1])
    assert 'smallest' not in judge


def test_drive_marks_run_harness_bug_on_denied_tool():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.fail[G] = [(0, json.dumps({'status': 'SUCCESS', 'response': '', 'num_turns': 1,
                                    'denied_actions': [{'action': 'command', 'display_name': 'Bash'}]}), '')]
    preset = {'invariants': ['i'], 'non_goals': [], 'slices': [sl('s2', ['a.txt'])], 'tag': 'ui'}
    out = rr.drive(rt, 'r', test_cmd='true', preset=preset)
    assert out['status'] == 'harness_bug' and out['slices'][0]['status'] == 'harness_bug', out
    assert len(proc.of('worker')) == 1 and rr.exit_code(out) == 7, (proc.calls, rr.exit_code(out))
    text = rr._summary(out)
    assert 'HARNESS BUG: slice s2: neon was refused a tool' in text and 'No fallback' in text, text



def test_claude_answer_with_no_turn_is_a_runner_error():
    # bug 1.0.74: a project hook blocked the prompt; claude -p exited 0 with 0 tokens
    out = json.dumps({'is_error': False, 'num_turns': 0, 'result': '', 'usage': {'input_tokens': 0, 'output_tokens': 0}})
    try:
        rr.parse(A, 'claude-sonnet-5-5', 0, out, 'hook error')
    except rr.ProviderError as err:
        assert err.kind == 'runner' and 'hook error' in str(err.text), err.text
    else:
        raise AssertionError('no error')


def test_claude_calls_never_load_project_settings():
    proc = Proc()
    rt = runtime(proc)
    proc.replies['worker'] = writer({'a.txt': 'x\n'})
    rt.client(A, 'claude-haiku-5-5', 'low', {'agent': 'router', 'request': 'r'})
    rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    for call in proc.calls:
        cmd = call['cmd']
        assert cmd[cmd.index('--setting-sources') + 1] == 'user', cmd
    rt.cleanup()

def test_summary_held_fallback_worker_failed_is_not_token_cap():
    # bug 1.0.122: a neon timeout (neon_failed) was reported as a token cap
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    held_slice = {'slice_id': 's2', 'status': 'needs_fallback_approval', 'attempts': 1, 'models': ['neon'],
                  'fallback': {'from': 'neon', 'to': 'opus', 'effort': 'high', 'reason': 'neon_failed', 'cap': True}}
    text = rr._summary({'run': 'r', 'status': 'failed', 'unavailable': {}, 'slices': [held_slice],
                        'report': report, 'report_path': 'p'})
    held = [line for line in text.splitlines() if 'FALLBACK HELD' in line]
    assert len(held) == 1 and 'is at its token cap' not in held[0] and 'not a token cap' in held[0], text
    assert 'rerun the slice on neon first' in text, text


def test_summary_held_fable_share_is_not_token_cap():
    # bug 1.0.133 (owner 2026-11-23): the per-run Fable share rule (fable_cap) was reported as a token cap
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.211,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    out = {'run': 'r', 'status': 'needs_fallback_approval', 'unavailable': {}, 'slices': [], 'report': report,
           'report_path': 'p', 'fallback': {'agent': 'planner', 'from': 'fable', 'to': 'astra', 'effort': 'high',
                                           'reason': 'fable_cap', 'cap': True}}
    text = rr._summary(out)
    held = [line for line in text.splitlines() if 'FALLBACK HELD' in line]
    assert len(held) == 1 and 'is at its token cap' not in held[0], text
    assert 'over its share of this run' in held[0] and '15%' in held[0] and 'not a token cap' in held[0], text
    assert 'counted per run' in text and '--plan FILE --slice ID' in text, text


def test_agy_stall_names_the_conversation_and_its_last_step():
    # bug 1.0.127: a silent neon worker left no cause in the report
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-1', '.system_generated', 'logs')
        os.makedirs(logs)
        with open(os.path.join(logs, 'transcript.jsonl'), 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-1'}) + '\n')
            f.write(json.dumps({'step_index': 1, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE'}) + '\n')
        now = time.time()
        got = rr.agy_stall('/wt/B-1', now - 60, now=now + 600, home=home)
        assert 'cid-1' in got and '2 steps' in got and 'last step 1 SYSTEM SYSTEM_MESSAGE' in got, got
        assert 'silent 6' in got and 'no model reply' in got, got
        assert 'never reached the model' in rr.agy_stall('/other/tree', now - 60, home=home)


def test_agy_timeout_error_carries_the_transcript_diagnosis():
    proc = Proc()
    proc.fail[G] = [(124, '', 'no output and no file change for 600 s (timeout after 1800 s cap not reached)')]
    rt = runtime(proc, agy_stall=lambda cwd, since: 'agy conversation cid-9: 4 steps')
    try:
        rt.client(G, 'gemini-4-neon', 'high', {'agent': 'router', 'request': 'r'})
    except rr.ProviderError as err:
        assert 'no output and no file change' in str(err) and 'cid-9' in str(err), err
    else:
        raise AssertionError('no ProviderError')


def test_agy_stall_names_a_failed_step_and_counts_its_tokens():
    # bug 1.0.129: step 22 was a 52603-token reply agy logged as ERROR, then it hung
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-2', '.system_generated', 'logs')
        os.makedirs(logs)
        with open(os.path.join(logs, 'transcript.jsonl'), 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-2',
                                'input_tokens': 100}) + '\n')
            f.write(json.dumps({'step_index': 22, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'ERROR',
                                'error': 'stream reading error: unexpected EOF', 'input_tokens': 3374,
                                'cache_read_tokens': 71179, 'output_tokens': 52603}) + '\n')
        now = time.time()
        got = rr.agy_stall('/wt/B-2', now - 60, now=now + 600, home=home)
        assert 'step 22 PLANNER_RESPONSE failed: stream reading error: unexpected EOF (52603 output tokens)' in got, got
        assert got.tokens_in == 100 + 3374 + 71179 and got.tokens_out == 52603, got


def test_agy_stall_counts_the_cut_reply_tokens_not_agys_error_message_step():
    # bug 1.0.262 (2026-12-01, DEMO s3b2): step 24 was a 45410-token reply cut by 'unexpected EOF', step 25
    # agy's own ERROR_MESSAGE 'API error (attempt 1)' with no tokens; the report said '(0 output tokens)'
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-3', '.system_generated', 'logs')
        os.makedirs(logs)
        with open(os.path.join(logs, 'transcript.jsonl'), 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-3'}) + '\n')
            f.write(json.dumps({'step_index': 24, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'ERROR',
                                'error': 'stream reading error: unexpected EOF', 'output_tokens': 45410}) + '\n')
            f.write(json.dumps({'step_index': 25, 'source': 'SYSTEM', 'type': 'ERROR_MESSAGE', 'status': 'DONE',
                                'error': 'API error (attempt 1): stream reading error: unexpected EOF'}) + '\n')
        now = time.time()
        got = rr.agy_stall('/wt/B-3', now - 60, now=now + 600, home=home)
        assert ('step 25 ERROR_MESSAGE failed: API error (attempt 1): stream reading error: unexpected EOF '
                '(45410 output tokens in the cut reply, step 24)') in got, got
        assert '(0 output tokens' not in got and got.tokens_out == 45410, got


def test_agy_stream_error_is_transient_with_its_tokens():
    proc = Proc()
    proc.fail[G] = [(124, '', 'no output and no file change for 600 s (timeout after 1800 s cap not reached)')]
    rt = runtime(proc, agy_stall=lambda cwd, since: rr.Stall('agy conversation c: step 22 failed: stream reading '
                                                             'error: unexpected EOF', 74653, 52603))
    try:
        rt.client(G, 'gemini-4-neon', 'high', {'agent': 'worker', 'contract': sl()})
    except rr.ProviderError as err:
        assert err.kind == 'transient' and err.tokens_out == 52603 and 'unexpected EOF' in err.text, err
    else:
        raise AssertionError('no ProviderError')


def test_agy_idle_stop_carries_the_transcript_tokens():
    # bug 1.0.246: a stopped neon worker read 1193534 tokens, tokens_by_provider counted them,
    # but its call row said 0 tokens and the summary called it silent with zero tokens
    proc = Proc()
    proc.fail[G] = [(124, '', 'no output and no file change for 600 s (timeout after 1800 s cap not reached)')]
    rt = runtime(proc, agy_stall=lambda cwd, since: rr.Stall('agy conversation c: 50 steps', 1190000, 3534))
    try:
        rt.client(G, 'gemini-4-neon', 'high', {'agent': 'worker', 'contract': sl()})
    except rr.ProviderError as err:
        assert err.tokens_in == 1190000 and err.tokens_out == 3534, (err.tokens_in, err.tokens_out)
    else:
        raise AssertionError('no ProviderError')


def test_run_proc_counts_new_agy_steps_as_progress():
    # bug 1.0.246: neon read and planned for 10 min (50 steps, the last 58 s before the stop)
    # with no output and no file change; the idle watch stopped it as silent
    with tempfile.TemporaryDirectory() as tree:
        started = time.time()
        tick = lambda: int((time.time() - started) / 0.3)      # a new transcript step every 0.3 s
        code, out, err = rr.run_proc(['sh', '-c', 'sleep 3; echo done'], None, None, tree, 20, idle=1,
                                     progress=tick)
        assert code == 0 and 'done' in out, (code, out, err)
        code, out, err = rr.run_proc(['sh', '-c', 'sleep 30'], None, None, tree, 20, idle=1, progress=lambda: 7)
        assert code == 124 and 'no new agy step either' in err, (code, err)


def test_agy_progress_is_the_transcript_time_of_the_call():
    with tempfile.TemporaryDirectory() as home:
        logs = os.path.join(home, '.gemini', 'antigravity-cli', 'brain', 'cid-3', '.system_generated', 'logs')
        os.makedirs(logs)
        path = os.path.join(logs, 'transcript.jsonl')
        with open(path, 'w') as f:
            f.write(json.dumps({'step_index': 0, 'source': 'USER', 'type': 'USER_INPUT', 'content': '/wt/B-3'}) + '\n')
        now = time.time()
        os.utime(path, (now, now))
        assert abs(rr.agy_progress('/wt/B-3', now - 60, home=home) - now) < 1
        assert rr.agy_progress('/other/tree', now - 60, home=home) == 0


def test_worker_prompt_asks_for_small_edits():
    assert 'never rewrite a whole existing file' in rr.INSTRUCTIONS['worker']


def test_summary_names_a_repeated_stream_error_not_a_harness_bug():
    report = {'calls': [{'agent': 'worker', 'model': 'neon', 'tokens': 9, 'error': 'transient no output and no file '
                         'change for 600 s; step 22 failed: stream reading error: unexpected EOF'}],
              'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.0, 'astra_calls': 0, 'luna_calls': 0,
              'free_requests_today': 0}
    text = rr._summary({'run': 'r1', 'status': 'failed', 'unavailable': {}, 'slices': [], 'report': report,
                        'report_path': 'p'})
    assert 'PROVIDER STREAM ERROR' in text and 'HARNESS BUG CANDIDATE' not in text, text


def test_summary_names_a_zero_token_stall_as_a_harness_bug_candidate():
    # owner 2026-11-23: a project session filed no ticket for a silent worker until told to
    report = {'calls': [{'agent': 'worker', 'model': 'neon', 'tokens': 0, 'error': 'other no output and no file '
                         'change for 600 s; agy conversation c: 24 steps'}], 'substitutions': [],
              'tokens_by_provider': {}, 'fable_share': 0.0, 'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    text = rr._summary({'run': 'r1', 'status': 'failed', 'unavailable': {}, 'slices': [], 'report': report,
                        'report_path': 'p'})
    line = [x for x in text.splitlines() if 'HARNESS BUG CANDIDATE' in x]
    assert len(line) == 1 and './hx harness-bug "route run: neon worker silent' in line[0] and 'run r1' in line[0], text
    report['calls'][0].update(tokens=50)
    assert 'HARNESS BUG CANDIDATE' not in rr._summary({'run': 'r1', 'status': 'failed', 'unavailable': {},
                                                       'slices': [], 'report': report, 'report_path': 'p'})


def test_brief_check_marks_a_cut_owned_file_truncated():
    # bug 1.0.129 (s9 here): the brief check called a test block absent that lay past the cut
    root = repo()
    open(os.path.join(root, 'big.js'), 'w').write('x' * (route.BRIEF_FILE_CHARS + 10))
    files = rr.owned_files(root, {'files_owned': ['big.js', 'a.txt', 'new.py']})
    assert files[0].get('truncated') is True and len(files[0]['text']) == route.BRIEF_FILE_CHARS, files[0]
    assert 'truncated' not in files[1] and files[1]['text'] == 'one\n'
    assert files[2] == {'path': 'new.py', 'text': '(new file)'}
    assert 'never report something absent from it' in rr.INSTRUCTIONS['brief_check']


def test_a_failed_worker_call_keeps_its_diff_and_reason_at_once():
    # bug 1.0.131: the next call dropped the failed tree with no diff or reason in the run dir
    proc = Proc()
    rt = runtime(proc)
    rt.evidence_dir = tempfile.mkdtemp(prefix='route_ev_')
    write = writer({'a.txt': 'half done\n'})

    def failing(cmd, stdin, env, cwd, timeout):
        proc(cmd, stdin, env, cwd, timeout)
        write({'contract': sl()}, cwd)
        return 1, '', 'agent stream broke'
    rt.run = failing
    try:
        rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
        assert False, 'no ProviderError'
    except rr.ProviderError:
        pass
    name = os.path.basename(rt.worktree('s1'))
    assert '+half done' in open(os.path.join(rt.evidence_dir, name + '.diff')).read()
    assert 'stream broke' in open(os.path.join(rt.evidence_dir, name + '.reason')).read()
    rt.run = proc
    proc.replies['worker'] = writer({'b.txt': 'b\n'})
    rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert os.path.exists(os.path.join(rt.evidence_dir, name + '.diff'))


def test_a_tree_replaced_before_its_diff_is_kept_first():
    proc = Proc()
    rt = runtime(proc)
    rt.evidence_dir = tempfile.mkdtemp(prefix='route_ev_')
    proc.replies['worker'] = writer({'a.txt': 'first try\n'})
    rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    name = os.path.basename(rt.worktree('s1'))
    rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert '+first try' in open(os.path.join(rt.evidence_dir, name + '.diff')).read()
    assert 'replaced' in open(os.path.join(rt.evidence_dir, name + '.reason')).read()


def test_attempt_after_a_stream_error_continues_the_cut_off_diff():
    # bug 20261123-053207: C-2 started from the clean base and rewrote what C-1 had written
    proc = Proc()
    rt = runtime(proc, agy_stall=lambda cwd, since: rr.Stall('agy conversation c: step 9 failed: stream reading '
                                                             'error: unexpected EOF', 10, 20))
    write = writer({'a.txt': 'half done\n', 'new/c.txt': 'c\n'})

    def cut_off(cmd, stdin, env, cwd, timeout, **kw):
        write({'contract': sl()}, cwd)
        return 124, '', 'no output and no file change for 600 s'
    rt.run = cut_off
    try:
        rt.client(G, 'gemini-4-neon', 'high', {'agent': 'worker', 'contract': sl()})
        assert False, 'no ProviderError'
    except rr.ProviderError as err:
        assert err.kind == 'transient', err
    seen = {}

    def resumed(cmd, stdin, env, cwd, timeout, **kw):
        seen['a'] = open(os.path.join(cwd, 'a.txt')).read()
        seen['c'] = os.path.exists(os.path.join(cwd, 'new', 'c.txt'))
        seen['prompt'] = stdin or ' '.join(cmd)
        open(os.path.join(cwd, 'a.txt'), 'a').write('finished\n')
        return 0, json.dumps({'slice_id': 's1', 'hypothesis': 'h', 'files_changed': ['a.txt'], 'notes': ''}), ''
    rt.run = resumed
    try:
        rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    except rr.ProviderError:
        pass
    assert seen['a'] == 'half done\n' and seen['c'], seen
    assert '"carried_over"' in seen['prompt'] and 'a.txt' in seen['prompt'], seen['prompt'][-400:]
    assert '+finished' in rt.diff(sl())['text'] and 's1' not in rt.carry


def test_other_failures_and_judged_attempts_still_start_clean():
    proc = Proc()
    rt = runtime(proc)
    write = writer({'a.txt': 'broken\n'})

    def failing(cmd, stdin, env, cwd, timeout, **kw):
        write({'contract': sl()}, cwd)
        return 1, '', 'some other failure'
    rt.run = failing
    try:
        rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    except rr.ProviderError as err:
        assert err.kind != 'transient', err
    assert 's1' not in rt.carry
    rt.run = proc
    proc.replies['worker'] = writer({'b.txt': 'b\n'})
    rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert rt.diff(sl())['files'] == ['b.txt']


def test_a_carry_that_does_not_apply_falls_back_to_a_clean_tree():
    proc = Proc()
    rt = runtime(proc)
    rt.carry['s1'] = 'diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-nothere\n+x\n'
    proc.replies['worker'] = writer({'b.txt': 'b\n'})
    rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert rt.diff(sl())['files'] == ['b.txt'] and 's1' not in rt.carry



def test_report_format_lines_are_not_judged():
    # bug 1.0.195: a contract line 'Report the changed function with line numbers'
    # became a slice goal and the judge failed a correct diff on it three times.
    assert 'report or reply' in rr.INSTRUCTIONS['judge'] and 'never fail a slice on it' in rr.INSTRUCTIONS['judge']
    assert 'leave it out of the slices' in rr.INSTRUCTIONS['planner']
    assert 'report or reply instruction no diff can meet' in rr.INSTRUCTIONS['fault']


def test_nested_or_ignored_target_is_refused_before_any_model_call():
    # a bug: a slice in the ignored nested repo sub-repo/ ran router, planner twice and a
    # worker on an empty tree, then asked the owner for a model fallback
    proc = Proc()
    rt = runtime(proc)
    nested = os.path.join(rt.root, 'subrepo')
    os.makedirs(os.path.join(nested, 'host'))
    sh(nested, 'git', 'init', '-q')
    open(os.path.join(nested, 'host', 'K.cs'), 'w').write('x\n')
    with open(os.path.join(rt.root, '.gitignore'), 'a') as f:
        f.write('/subrepo/\nbuild/\n')
    out = rr.drive(rt, 'edit subrepo/host/K.cs: add a method', test_cmd='true')
    assert out['status'] == 'out_of_tree' and rr.exit_code(out) == 6 and not proc.calls
    assert 'nested repository subrepo/' in out['errors'][0]
    abs_req = 'edit %s please' % os.path.join(rt.root, 'subrepo', 'host', 'K.cs')
    assert rr.drive(runtime(Proc(), root=rt.root), abs_req)['status'] == 'out_of_tree'
    # an owned file that is git-ignored: refused for a preset slice, re-asked for a planner slice
    preset = {'slices': [sl('s1', ['build/out.js'])], 'tag': 'edit'}
    out = rr.drive(runtime(Proc(), root=rt.root), 'r', preset=preset)
    assert out['status'] == 'out_of_tree' and 'git-ignored' in out['errors'][0]
    assert rr.plan_path_problems({'slices': [sl('s1', ['build/out.js'])]}, rt.root)
    # a request that only mentions an ignored path, and a normal slice, still run
    assert rr.out_of_tree(rt.root, ['read build/log.txt then edit a.txt'], ['a.txt']) == []
    assert rr.plan_path_problems({'slices': [sl('s1', ['a.txt'])]}, rt.root) == []
    # review 1.0.202: a trailing-slash dir name, an absolute owned path, the whole tree, a NUL byte from a planner
    assert rr.out_of_tree(rt.root, ['work in subrepo/ only'])
    assert rr.out_of_tree(rt.root, [], rr._owned_rel(rt.root, [os.path.join(rt.root, 'subrepo', 'host', 'K.cs')]))
    assert rr.plan_path_problems({'slices': [sl('s1', [os.path.join(rt.root, 'build', 'x.js')])]}, rt.root)
    assert rr.out_of_tree(rt.root, [], rr._owned_rel(rt.root, ['.', './'])) == []
    assert rr.plan_path_problems({'slices': [sl('s1', ['a\x00b'])]}, rt.root) == []
    # 2026-12-01: the test shell adds existing per-user tool dirs (cargo) to PATH; a tool it still
    # cannot find is refused at intake, before any model call
    home = tempfile.mkdtemp()
    os.makedirs(os.path.join(home, '.cargo', 'bin'))
    with mock.patch.dict(os.environ, {'HOME': home}):
        env = rr.test_env({'PATH': '/usr/bin:/bin'})
        assert env['PATH'] == '/usr/bin:/bin:' + os.path.join(home, '.cargo', 'bin')
        assert rr.test_env({'PATH': os.path.join(home, '.cargo', 'bin')})['PATH'].count('.cargo') == 1
        # bug 20261203-103857-VoiceCloner: a rustup-managed ~/.cargo/bin goes first, also when PATH has it late
        open(os.path.join(home, '.cargo', 'bin', 'rustup'), 'w').close()
        cargo = os.path.join(home, '.cargo', 'bin')
        assert rr.test_env({'PATH': '/usr/bin:/bin'})['PATH'] == cargo + ':/usr/bin:/bin'
        assert rr.test_env({'PATH': '/usr/bin:' + cargo + ':/bin'})['PATH'] == cargo + ':/usr/bin:/bin'
    assert rr.missing_commands('cd native && no-such-tool-xyz test -q 2>&1 | tail -n 40 && true') == ['no-such-tool-xyz']
    assert rr.missing_commands('FOO=1 timeout 60 python3 -c 1; test -f a.txt') == []
    assert rr.missing_commands('source .venv/bin/activate && no-such-tool-xyz') == []
    assert rr.missing_commands('./run.sh && $X') == []
    assert rr.missing_commands('cd web && for t in *_test.mjs; do node $t || exit 1; done') == []
    assert rr.missing_commands('for t in a b; do no-such-tool-xyz $t; done') == ['no-such-tool-xyz']
    # 2026-12-03: operands after $( ... ) are not commands; a command inside $( ) still is
    assert rr.missing_commands('cd a && test $(true 2>&1 | grep -c warning) -eq 0') == []
    assert rr.missing_commands('test $(no-such-tool-xyz | wc -l) -eq 0 && (true) && true') == ['no-such-tool-xyz']
    assert rr.missing_commands('[ -n "$(echo x)" ] || -eq') == []
    proc = Proc()
    out = rr.drive(runtime(proc, root=rt.root), 'edit a.txt', test_cmd='no-such-tool-xyz test')
    assert out['status'] in ('brief_defect', 'refusal_hold') and not proc.calls
    assert 'no-such-tool-xyz' in json.dumps(out)
    # 2026-12-01: a contract with an Owned files line cites a nested-repo doc only for reference
    contract = ('Add a hold (D-310, subrepo/host/K.cs section 5.3)\nOwned files: a.txt only\nTest: true\n')
    assert rr.out_of_tree(rt.root, [contract]) == []
    assert rr.out_of_tree(rt.root, ['ref subrepo/host/K.cs\n- **Owned files:** subrepo/host/K.cs, a.txt'])
    assert rr.out_of_tree(rt.root, ['see build/x.js\nfiles_owned: a.txt']) == []
    # bug 20261210-061328: prose with no Owned line cites a nested-repo doc as context for an in-tree target
    ctx = 'Context (see subrepo/host/K.cs). Create tools/x.py printing ok.'
    assert rr.out_of_tree(rt.root, [ctx]) == []
    assert rr.out_of_tree(rt.root, ['Context (D-322, %s): edit lib/a.rs' % os.path.join(rt.root, 'subrepo', 'host', 'K.cs')]) == []
    assert rr.out_of_tree(rt.root, [ctx], ['tools/x.py']) == []
    assert rr.out_of_tree(rt.root, ['edit subrepo/host/K.cs'], ['tools/x.py']) == []    # preset owned files decide
    assert rr.out_of_tree(rt.root, ['edit subrepo/host/K.cs'], ['subrepo/host/K.cs'])
    assert rr.out_of_tree(rt.root, ['fix subrepo/host/K.cs and subrepo/host/L.cs'])      # only nested paths: refused
    proc = Proc()
    assert rr.drive(runtime(proc, root=rt.root), ctx, test_cmd='true')['status'] != 'out_of_tree'


def test_a_contract_that_names_its_slice_keeps_that_id_in_every_run():
    # bug 20261124-220317: "Slice s6 (...)" was s6 in one run and s1 in the next; report id was null
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    out = rr.drive(rt, 'Slice s6 (Phase 2 D, box): change a.txt', test_cmd='test -f a.txt')
    assert out['status'] == 'done', out
    assert [(s['slice_id'], s['id']) for s in out['slices']] == [('s6', 's6')]
    assert '+changed by s6' in open(out['patch']).read()
    two = {'slices': [{'id': 's1', 'depends_on': []}, {'id': 's2', 'depends_on': ['s1']}]}
    rr.contract_ids(two, 'slice S12: x')
    assert [(s['id'], s['depends_on']) for s in two['slices']] == [('S12-s1', []), ('S12-s2', ['S12-s1'])]
    for request in ('Slice the parser in two', 'change a.txt', '', None):
        same = {'slices': [{'id': 's1', 'depends_on': []}]}
        assert rr.contract_ids(same, request)['slices'][0]['id'] == 's1', request
    proc = Proc()
    scripted(proc)
    rows = rr.drive(runtime(proc), 'change both files', test_cmd='test -f a.txt')['slices']
    assert all(r['id'] == r['slice_id'] for r in rows) and len(rows) == 2


def test_budget_stop_has_its_exit_code_and_report_line():
    # bug 1.0.208: the run's Claude cap stopped a slice; the report names the cap and the owner
    budget = {'agent': 'worker', 'model': 'sonnet', 'used': 260000, 'next': 184000, 'cap': 300000}
    out = {'run': 'r', 'status': 'budget_stop', 'budget': budget, 'report_path': 'r.json', 'dir': 'd', 'unavailable': {}, 'report': route.Engine(None).report(),
           'slices': [{'slice_id': 's1', 'status': 'budget_stop', 'budget': budget, 'models': ['sonnet']}]}
    text = rr._summary(out)
    assert rr.exit_code(out) == 8 and 'CLAUDE TOKEN CAP' in text and '260000' in text and '300000' in text, text
    assert rr.Runtime(state=tempfile.mkdtemp()).claude_cap == route.CLAUDE_CAP == 300000


def test_summary_names_partial_diff():
    # fix 4 (owner 2026-12-01): an in-call cap stop keeps the partial diff; the summary names it once
    kept = {'path': 'd/r-s1-1.diff', 'files': ['a.py', 'b.py'], 'sha1': 'abc123', 'lines': 42}
    budget = {'agent': 'worker', 'model': 'opus', 'used': 290000, 'cap': 300000, 'in_call': True,
              'partial_diff': kept}
    out = {'run': 'r', 'status': 'budget_stop', 'budget': budget, 'report_path': 'r.json', 'dir': 'd',
           'unavailable': {}, 'report': route.Engine(None).report(),
           'slices': [{'slice_id': 's1', 'status': 'budget_stop', 'budget': budget, 'models': ['opus']}]}
    lines = [l for l in rr._summary(out).splitlines() if 'PARTIAL DIFF KEPT' in l]
    assert lines == ['  PARTIAL DIFF KEPT: d/r-s1-1.diff (2 files, 42 lines, sha1 abc123); not tested, not judged, '
                     'not applied. Review it, then `git apply d/r-s1-1.diff` or discard.'], lines
    del budget['partial_diff']
    assert 'PARTIAL DIFF KEPT' not in rr._summary(out)


def test_week_high_reads_only_a_fresh_cache_above_the_line():
    # bug 1.0.207: the router never looked at the week allowance
    import json, tempfile, spend_guard
    d = tempfile.mkdtemp()
    cache, now = os.path.join(d, 'q.json'), 1_800_000_000.0
    g = spend_guard.Guard(d, config={'usage_cache': cache, 'week_percent': 90}, clock=lambda: now)
    assert g.week_high() is False                      # no cache file
    for data, want in (({'ts': now - 60, 'week_all_pct': 92}, True), ({'ts': now - 60, 'week_all_pct': 90}, False),
                       ({'ts': now - 60, 'seven_day': {'utilization': 95}}, True),
                       ({'week_all_pct': 99}, False), ({'ts': now + 3600, 'week_all_pct': 99}, False),
                       ({'ts': now - 10 ** 7, 'week_all_pct': 99}, False), ([92], False)):
        with open(cache, 'w') as f:
            json.dump(data, f)
        assert g.week_high() is want, data
    assert spend_guard.Guard(d, config={'usage_cache': None}, clock=lambda: now).week_high() is False


def test_engine_passes_claude_shared_and_creates_state_dir():
    root = repo()
    state = os.path.join(root, '.state_missing')
    rt = runtime(root=root, state=state)
    shutil.rmtree(state)
    assert not os.path.exists(state)
    seen = {}
    orig_engine = route.Engine

    def spy_engine(*args, **kwargs):
        seen.update(kwargs)
        return orig_engine(*args, **kwargs)
    route.Engine = spy_engine
    try:
        rt.engine()
    finally:
        route.Engine = orig_engine
    assert os.path.isdir(state)
    assert seen.get('claude_shared') == os.path.join(state, 'claude_runs.json'), seen


def test_claude_command_json_without_claude_left():
    rt = runtime()
    rt.no_edit_turns = 0     # the no-edit watch (owner 2026-12-01) reads the stream too; off here
    for payload in (
        {'agent': 'worker', 'contract': sl()},
        {'agent': 'worker', 'contract': sl(), 'claude_left': None},
        {'agent': 'worker', 'contract': sl(), 'claude_left': True},
        {'agent': 'worker', 'contract': sl(), 'claude_left': False},
    ):
        cmd, _ = rt.command(A, 'claude-sonnet-5-5', 'high', payload, rt.root)
        assert cmd[cmd.index('--output-format') + 1] == 'json', cmd
        assert 'stream-json' not in cmd and '--verbose' not in cmd, cmd
    for left in (500, 0, 123.5):
        cmd, _ = rt.command(A, 'claude-sonnet-5-5', 'high',
                            {'agent': 'worker', 'contract': sl(), 'claude_left': left}, rt.root)
        assert cmd[cmd.index('--output-format') + 1] == 'stream-json', cmd
        assert '--verbose' in cmd, cmd
    rt.no_edit_turns = 12    # no cap, but the no-edit watch is on: an edit call streams
    cmd, _ = rt.command(A, 'claude-sonnet-5-5', 'high', {'agent': 'worker', 'contract': sl()}, rt.root)
    assert cmd[cmd.index('--output-format') + 1] == 'stream-json' and '--verbose' in cmd, cmd


def test_claude_stream_result_line_parses_like_json():
    obj = {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': '{"ok": true}',
           'usage': {'input_tokens': 12, 'cache_read_input_tokens': 300,
                     'cache_creation_input_tokens': 45, 'output_tokens': 19}}
    plain = json.dumps(obj)
    stream = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init'}),
        json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 10, 'output_tokens': 5}}}),
        json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'earlier',
                    'usage': {'input_tokens': 1, 'output_tokens': 1}}),
        plain,
    ])
    got_plain = rr.parse(A, 'claude-sonnet-5-5', 0, plain, '')
    got_stream = rr.parse(A, 'claude-sonnet-5-5', 0, stream, '')
    assert got_stream == got_plain == {'text': '{"ok": true}', 'tokens_in': 357, 'tokens_cached': 300,
                                       'tokens_out': 19}, (got_stream, got_plain)


def _write_fake_claude(path, pidfile, events, router_reply=None):
    script = (
        '#!%s\n'
        'import json, os, sys, time\n'
        'stdin = sys.stdin.read()\n'
        'if %r and "ROLE: router" in stdin:\n'
        '    print(json.dumps({"type": "result", "is_error": False, "num_turns": 1, "result": %r,\n'
        '                      "usage": {"input_tokens": 0, "output_tokens": 0}}))\n'
        '    sys.exit(0)\n'
        'with open(%r, "w") as f:\n'
        '    f.write(str(os.getpid()))\n'
        'for ev in %r:\n'
        '    sys.stdout.write(json.dumps(ev) + "\\n")\n'
        'sys.stdout.write("{incomplete json\\n")\n'
        'sys.stdout.flush()\n'
        'time.sleep(60)\n'
    ) % (sys.executable, bool(router_reply), router_reply or '', pidfile, events)
    with open(path, 'w') as f:
        f.write(script)
    os.chmod(path, 0o755)


def test_claude_stream_over_cap_killed_budget_stop():
    events = [
        {'type': 'system', 'subtype': 'init'},
        {'type': 'assistant', 'message': {'id': 'msg_1', 'usage': {
            'input_tokens': 100, 'cache_read_input_tokens': 200,
            'cache_creation_input_tokens': 50, 'output_tokens': 30}}},
        {'type': 'assistant', 'message': {'id': 'msg_1', 'usage': {
            'input_tokens': 100, 'cache_read_input_tokens': 200,
            'cache_creation_input_tokens': 50, 'output_tokens': 30}}},
        {'type': 'assistant', 'message': {'id': 'msg_2', 'usage': {
            'input_tokens': 150, 'output_tokens': 70}}},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, 'claude')
        pidfile = os.path.join(tmp, 'claude.pid')
        _write_fake_claude(fake, pidfile, events)
        left = 400   # msg_1 counts 200 (cache reads at 0.1), msg_2 220: 420 is over
        rt = runtime(run=rr.run_proc, which=lambda name: fake if name == 'claude' else None,
                     free_key=lambda: None, claude_cap=left, environ=dict(os.environ))
        orig_client = rt.client

        def client_with_left(provider, model_id, effort, payload):
            if provider == A and 'claude_left' not in payload:
                payload = dict(payload, claude_left=left)
            return orig_client(provider, model_id, effort, payload)
        rt.client = client_with_left
        preset = {'invariants': ['i'], 'non_goals': [], 'slices': [sl('s1', ['a.txt'], tag='long_job')],
                  'tag': 'long_job'}
        started = time.time()
        out = rr.drive(rt, 'r', preset=preset)
        elapsed = time.time() - started
        assert elapsed < 15, elapsed
        pid = int(open(pidfile).read().strip())
        assert not rr._alive(pid), 'fake claude process %d was not killed' % pid
        assert out['status'] == 'budget_stop' and rr.exit_code(out) == 8, out
        info = out.get('budget') or {}
        assert info.get('used') == 420, info
        assert info.get('in_call') is True and info.get('cap') == left and info.get('next') == 0, info
        # bug 20261219-120511-AnonGit: a cap stop is no model failure; its tried row must carry cap_stop
        src = open(os.path.join(os.path.dirname(os.path.abspath(rr.__file__)), 'route.py')).read()
        assert "'Claude cap stop: %s' % stop, kept, cap_stop=True)" in src


def test_claude_planner_over_cap_budget_stop():
    events = [
        {'type': 'assistant', 'message': {'id': 'p1', 'usage': {'input_tokens': 300, 'output_tokens': 50}}},
        {'type': 'assistant', 'message': {'id': 'p1', 'usage': {'input_tokens': 300, 'output_tokens': 50}}},
        {'type': 'assistant', 'message': {'id': 'p2', 'usage': {'input_tokens': 250}}},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, 'claude')
        pidfile = os.path.join(tmp, 'planner.pid')
        router_reply = json.dumps({'lane': 'scoped', 'tag': 'edit', 'needs_plan': True, 'why': 'w'})
        _write_fake_claude(fake, pidfile, events, router_reply=router_reply)
        left = 500
        rt = runtime(run=rr.run_proc, which=lambda name: fake if name == 'claude' else None,
                     free_key=lambda: None, claude_cap=left, environ=dict(os.environ))
        orig_client = rt.client

        def client_with_left(provider, model_id, effort, payload):
            if provider == A and payload.get('agent') == 'planner' and 'claude_left' not in payload:
                payload = dict(payload, claude_left=left)
            return orig_client(provider, model_id, effort, payload)
        rt.client = client_with_left
        out = rr.drive(rt, 'change a.txt')
        pid = int(open(pidfile).read().strip())
        assert not rr._alive(pid), 'fake planner process %d was not killed' % pid
        assert out['status'] == 'budget_stop' and rr.exit_code(out) == 8, out
        info = out.get('budget') or {}
        assert info.get('used') == 600 and info.get('in_call') is True, info
        assert info.get('cap') == left and info.get('next') == 0, info


def test_cap_counts_cache_reads_at_a_tenth():
    assert rr._claude_cap_tokens({'input_tokens': 10, 'cache_read_input_tokens': 1000,
                                  'cache_creation_input_tokens': 50, 'output_tokens': 5}) == 165
    assert rr._claude_cap_tokens({'cache_read_input_tokens': None}) == 0


def test_stream_tokens_max_per_id():
    stream = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init'}),
        json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'usage': {
            'input_tokens': 100, 'output_tokens': 10}}}),
        json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'usage': {
            'input_tokens': 100, 'cache_read_input_tokens': 50, 'output_tokens': 80}}}),
        json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'usage': {
            'input_tokens': 100, 'output_tokens': 40}}}),
        json.dumps({'type': 'assistant', 'message': {'id': 'm2', 'usage': {
            'input_tokens': 60, 'cache_creation_input_tokens': 15, 'output_tokens': 5}}}),
        json.dumps({'type': 'assistant', 'message': {'usage': {
            'input_tokens': 20, 'output_tokens': 5}}}),
        json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed'}}),
        json.dumps({'type': 'result', 'is_error': False, 'result': 'ok', 'usage': {'input_tokens': 999}}),
        '{not valid json',
    ])
    got = rr._claude_stream_tokens(stream)
    # cache reads count 0.1 (owner 2026-11-29): m1 max is 100 + 5 + 80 = 185, m2 80, anonymous 25
    assert got == 290 and type(got) is int, (got, type(got))


def test_over_incremental_offset():
    over = rr._make_claude_over({'agent': 'worker', 'claude_left': 1000}, 'claude-sonnet-5-5')
    reads = []
    orig_pread = os.pread

    with tempfile.TemporaryFile('w+') as fo:
        target_fd = fo.fileno()

        def spy_pread(fd, count, offset):
            data = orig_pread(fd, count, offset)
            if fd == target_fd:
                reads.append((offset, len(data)))
            return data

        os.pread = spy_pread
        try:
            line1 = json.dumps({'type': 'assistant', 'message': {
                'id': 'm1', 'usage': {'input_tokens': 100, 'output_tokens': 10}}}) + '\n'
            n1 = len(line1.encode('utf-8'))
            fo.write(line1)
            fo.flush()
            over(fo)
            assert reads and reads[0][0] == 0, reads
            assert sum(n for _, n in reads) == n1, (reads, n1)
            assert over._state['offset'] == n1 and over._state['tokens'] == 110, over._state

            reads.clear()
            line2 = (
                json.dumps({'type': 'assistant', 'message': {
                    'id': 'm1', 'usage': {'input_tokens': 100, 'output_tokens': 90}}}) + '\n' +
                json.dumps({'type': 'assistant', 'message': {
                    'id': 'm2', 'usage': {'input_tokens': 50, 'output_tokens': 10}}}) + '\n'
            )
            n2 = len(line2.encode('utf-8'))
            fo.write(line2)
            fo.flush()
            over(fo)
            assert reads and reads[0][0] == n1, (reads, n1)
            assert sum(n for _, n in reads) == n2, (reads, n2)
            assert over._state['offset'] == n1 + n2 and over._state['tokens'] == 250, over._state

            reads.clear()
            over(fo)
            assert reads == [], reads
        finally:
            os.pread = orig_pread


def test_over_partial_line_held():
    over = rr._make_claude_over({'agent': 'worker', 'claude_left': 100}, 'claude-sonnet-5-5')
    line1 = json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 50}}}) + '\n'
    line2 = json.dumps({'type': 'assistant', 'message': {'id': 'm2', 'usage': {'input_tokens': 120}}}) + '\n'
    head, tail = line2[:35], line2[35:]
    with tempfile.TemporaryFile('w+') as fo:
        fo.write(line1 + head)
        fo.flush()
        over(fo)
        assert over._state['tokens'] == 50, over._state

        fo.write(tail[:-1])
        fo.flush()
        over(fo)
        assert over._state['tokens'] == 50, over._state

        fo.write('\n')
        fo.flush()
        try:
            over(fo)
            raise AssertionError('expected BudgetStop once partial line completed')
        except route.BudgetStop as stop:
            assert stop.info['used'] == 170 and stop.info['claude_tokens'] == 170, stop.info


def test_over_publishes_at_most_every_2s():
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, 'claude_runs.json')
        now = [100.0]
        payload = {'agent': 'worker', 'claude_cap': 1000, 'claude_base': 200,
                   'claude_shared_path': shared, 'claude_run_id': 'run-a', 'claude_left': 800}
        over = rr._make_claude_over(payload, 'claude-sonnet-5-5', clock=lambda: now[0])
        published = []
        orig_shared = route.claude_shared_used

        def spy_shared(path, run_id, used=None, now=None):
            published.append((path, run_id, used))
            return orig_shared(path, run_id, used=used, now=now)

        route.claude_shared_used = spy_shared
        try:
            with tempfile.TemporaryFile('w+') as fo:
                fo.write(json.dumps({'type': 'assistant', 'message': {
                    'id': 'm1', 'usage': {'input_tokens': 50}}}) + '\n')
                fo.flush()
                over(fo)
                assert published == [(shared, 'run-a', 250)], published

                fo.write(json.dumps({'type': 'assistant', 'message': {
                    'id': 'm2', 'usage': {'input_tokens': 30}}}) + '\n')
                fo.flush()
                now[0] = 100.5
                over(fo)
                now[0] = 101.9
                over(fo)
                assert len(published) == 1, published

                now[0] = 102.0
                over(fo)
                assert published == [(shared, 'run-a', 250), (shared, 'run-a', 280)], published

                fo.write(json.dumps({'type': 'assistant', 'message': {
                    'id': 'm3', 'usage': {'input_tokens': 20}}}) + '\n')
                fo.flush()
                now[0] = 103.5
                over(fo)
                assert len(published) == 2, published

                now[0] = 104.0
                over(fo)
                assert published[-1] == (shared, 'run-a', 300) and len(published) == 3, published
        finally:
            route.claude_shared_used = orig_shared
        data = json.load(open(shared))
        assert data['run-a']['used'] == 300, data


def test_over_stops_on_own_plus_others_over_cap():
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, 'claude_runs.json')
        route.claude_shared_used(shared, 'other-run', used=350)
        now = [50.0]
        payload = {'agent': 'worker', 'claude_cap': 500, 'claude_base': 100,
                   'claude_shared_path': shared, 'claude_run_id': 'this-run', 'claude_left': 50}
        over = rr._make_claude_over(payload, 'claude-sonnet-5-5', clock=lambda: now[0])
        with tempfile.TemporaryFile('w+') as fo:
            fo.write(json.dumps({'type': 'assistant', 'message': {
                'id': 'm1', 'usage': {'input_tokens': 40}}}) + '\n')
            fo.flush()
            over(fo)

            fo.write(json.dumps({'type': 'assistant', 'message': {
                'id': 'm2', 'usage': {'input_tokens': 20}}}) + '\n')
            fo.flush()
            now[0] = 50.5
            try:
                over(fo)
                raise AssertionError('expected BudgetStop when own + others exceeds claude_cap')
            except route.BudgetStop as stop:
                assert stop.info['used'] == 160 and stop.info['others'] == 350, stop.info
                assert stop.info['cap'] == 500 and stop.info['in_call'] is True, stop.info
                assert stop.info['claude_tokens'] == 60 and type(stop.info['claude_tokens']) is int, stop.info


def test_over_claude_left_fallback():
    shared_calls = []
    orig_shared = route.claude_shared_used

    def spy_shared(*args, **kwargs):
        shared_calls.append((args, kwargs))
        return orig_shared(*args, **kwargs)

    route.claude_shared_used = spy_shared
    try:
        over = rr._make_claude_over({'agent': 'worker', 'claude_left': 200}, 'claude-sonnet-5-5')
        with tempfile.TemporaryFile('w+') as fo:
            fo.write(json.dumps({'type': 'assistant', 'message': {
                'id': 'm1', 'usage': {'input_tokens': 150}}}) + '\n')
            fo.flush()
            over(fo)

            fo.write(json.dumps({'type': 'assistant', 'message': {
                'id': 'm2', 'usage': {'input_tokens': 60}}}) + '\n')
            fo.flush()
            try:
                over(fo)
                raise AssertionError('expected BudgetStop from claude_left fallback')
            except route.BudgetStop as stop:
                assert stop.info['used'] == 210 and stop.info['cap'] == 200, stop.info
                assert stop.info['in_call'] is True and stop.info['claude_tokens'] == 210, stop.info
                assert 'others' not in stop.info, stop.info
        assert shared_calls == [], shared_calls
    finally:
        route.claude_shared_used = orig_shared


def test_final_over_after_exit():
    with tempfile.TemporaryDirectory() as tmp:
        shared = os.path.join(tmp, 'claude_runs.json')
        ok_script = (
            'import json, sys\n'
            'print(json.dumps({"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 120}}}))\n'
            'print(json.dumps({"type": "result", "is_error": False, "result": "ok", "usage": {"input_tokens": 120}}))\n'
        )
        payload = {'agent': 'worker', 'claude_cap': 500, 'claude_base': 100,
                   'claude_shared_path': shared, 'claude_run_id': 'fast-ok', 'claude_left': 400}
        over = rr._make_claude_over(payload, 'claude-sonnet-5-5')
        code, out, _ = rr._run_watched([sys.executable, '-c', ok_script], None, 10, None, None, poll=10.0, over=over)
        assert code == 0 and '"result": "ok"' in out, (code, out)
        assert over._state['tokens'] == 120, over._state
        data = json.load(open(shared))
        assert data['fast-ok']['used'] == 220, data

        over_script = (
            'import json\n'
            'print(json.dumps({"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 450}}}))\n'
            'print(json.dumps({"type": "result", "is_error": False, "result": "ok", "usage": {"input_tokens": 450}}))\n'
        )
        payload2 = {'agent': 'worker', 'claude_cap': 500, 'claude_base': 100,
                    'claude_shared_path': shared, 'claude_run_id': 'fast-over', 'claude_left': 400}
        over2 = rr._make_claude_over(payload2, 'claude-sonnet-5-5')
        try:
            rr._run_watched([sys.executable, '-c', over_script], None, 10, None, None, poll=10.0, over=over2)
            raise AssertionError('expected final over(fo) after exit to raise BudgetStop')
        except route.BudgetStop as stop:
            assert stop.info['used'] == 550 and stop.info['claude_tokens'] == 450, stop.info


def test_timeout_124_reports_claude_tokens():
    events = [
        {'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 100, 'output_tokens': 20}}},
        {'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 100, 'output_tokens': 90}}},
        {'type': 'assistant', 'message': {'id': 'm2', 'usage': {'input_tokens': 120, 'output_tokens': 30}}},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, 'claude')
        pidfile = os.path.join(tmp, 'claude.pid')
        _write_fake_claude(fake, pidfile, events)
        rt = runtime(run=rr.run_proc, which=lambda name: fake if name == 'claude' else None,
                     timeouts=(1, 1), idle=0, environ=dict(os.environ))
        try:
            rt.client(A, 'claude-sonnet-5-5', 'high', {'agent': 'planner', 'request': 'r', 'claude_left': 10000})
            raise AssertionError('expected ProviderError on timeout')
        except route.ProviderError as err:
            assert 'timeout' in err.text.lower(), err.text
            assert err.info.get('claude_tokens') == 340 and type(err.info['claude_tokens']) is int, err.info
        pid = int(open(pidfile).read().strip())
        assert not rr._alive(pid), 'timed out fake claude %d was not killed' % pid


def test_idle_kill_reports_claude_tokens():
    events = [
        {'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 200, 'output_tokens': 25}}},
        {'type': 'assistant', 'message': {'id': 'm2', 'usage': {'input_tokens': 40, 'output_tokens': 10}}},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, 'claude')
        pidfile = os.path.join(tmp, 'claude.pid')
        _write_fake_claude(fake, pidfile, events)
        rt = runtime(run=rr.run_proc, which=lambda name: fake if name == 'claude' else None,
                     timeouts=(30, 30), idle=1, environ=dict(os.environ))
        try:
            try:
                rt.client(A, 'claude-sonnet-5-5', 'high',
                          {'agent': 'worker', 'contract': sl(), 'claude_left': 10000})
                raise AssertionError('expected ProviderError on idle kill')
            except route.ProviderError as err:
                assert 'no output and no file change' in err.text, err.text
                assert err.info.get('claude_tokens') == 275 and type(err.info['claude_tokens']) is int, err.info
        finally:
            rt.cleanup()
        pid = int(open(pidfile).read().strip())
        assert not rr._alive(pid), 'idle-killed fake claude %d was not killed' % pid


def test_budgetstop_kill_reports_claude_tokens():
    events = [
        {'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 100, 'output_tokens': 50}}},
        {'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 100, 'output_tokens': 250}}},
        {'type': 'assistant', 'message': {'id': 'm2', 'usage': {'input_tokens': 200, 'output_tokens': 50}}},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        fake = os.path.join(tmp, 'claude')
        pidfile = os.path.join(tmp, 'claude.pid')
        shared = os.path.join(tmp, 'claude_runs.json')
        _write_fake_claude(fake, pidfile, events)
        rt = runtime(run=rr.run_proc, which=lambda name: fake if name == 'claude' else None,
                     timeouts=(30, 30), idle=0, environ=dict(os.environ))
        payload = {'agent': 'planner', 'request': 'r', 'claude_left': 400, 'claude_cap': 500,
                   'claude_base': 100, 'claude_shared_path': shared, 'claude_run_id': 'bs-run'}
        try:
            rt.client(A, 'claude-sonnet-5-5', 'high', payload)
            raise AssertionError('expected BudgetStop kill')
        except route.BudgetStop as stop:
            assert stop.info.get('claude_tokens') == 600 and type(stop.info['claude_tokens']) is int, stop.info
            assert stop.info.get('used') == 700 and stop.info.get('cap') == 500 and stop.info.get('in_call') is True, stop.info
        pid = int(open(pidfile).read().strip())
        assert not rr._alive(pid), 'BudgetStop-killed fake claude %d was not killed' % pid


def test_rate_limit_event_not_classified():
    stream = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init'}),
        json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'content': [
            {'type': 'text', 'text': 'Error 429 rate limit exceeded and quota exceeded in logs'}],
            'usage': {'input_tokens': 10}}}),
        json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {
            'status': 'allowed', 'rateLimitType': 'five_hour'}}),
    ])
    err = kind_of(A, 'claude-sonnet-5-5', 1, stream, '')
    assert err.kind == 'other', (err.kind, err.text)

    only_rl = json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed'}})
    err2 = kind_of(A, 'claude-sonnet-5-5', 1, only_rl, 'process exited unexpectedly')
    assert err2.kind == 'other' and 'process exited unexpectedly' in err2.text, (err2.kind, err2.text)

    with_err_result = '\n'.join([
        only_rl,
        json.dumps({'type': 'result', 'is_error': True, 'result': 'internal failure'}),
    ])
    err3 = kind_of(A, 'claude-sonnet-5-5', 1, with_err_result, '')
    assert err3.kind == 'other' and 'internal failure' in err3.text, (err3.kind, err3.text)


def test_last_error_event_classified():
    stream_rate = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init'}),
        json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed'}}),
        json.dumps({'type': 'error', 'error': {'message': 'minor glitch'}}),
        json.dumps({'type': 'error', 'error': {'type': 'rate_limit_error', 'message': 'Error 429: too many requests'}}),
    ])
    err1 = kind_of(A, 'claude-sonnet-5-5', 1, stream_rate, '')
    assert err1.kind == 'rate', (err1.kind, err1.text)

    stream_last_other = '\n'.join([
        json.dumps({'type': 'error', 'error': {'type': 'rate_limit_error', 'message': 'Error 429: too many requests'}}),
        json.dumps({'type': 'error', 'error': {'type': 'server_error', 'message': 'internal boom'}}),
    ])
    err2 = kind_of(A, 'claude-sonnet-5-5', 1, stream_last_other, '')
    assert err2.kind == 'other', (err2.kind, err2.text)

    stream_quota = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init'}),
        json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed'}}),
        json.dumps({'type': 'error', 'error': {'message': 'Claude usage limit reached. Try again in 2 hours.'}}),
    ])
    err3 = kind_of(A, 'claude-sonnet-5-5', 1, stream_quota, '')
    assert err3.kind == 'quota', (err3.kind, err3.text)

    stream_stderr = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init'}),
        json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed'}}),
    ])
    err4 = kind_of(A, 'claude-sonnet-5-5', 1, stream_stderr, 'Error 429: too many requests')
    assert err4.kind == 'rate', (err4.kind, err4.text)


def test_run_end_drops_shared_claude_entry_and_prompt_hides_budget():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'claude_runs.json')
        route.claude_shared_used(path, 'mine', used=500)
        route.claude_shared_used(path, 'other', used=7)
        eng = type('E', (), {'claude_shared': path, 'run_id': 'mine'})()
        rr._drop_claude_shared(eng)
        with open(path) as f:
            left = json.load(f)
        assert 'mine' not in left and 'other' in left, left
        rr._drop_claude_shared(type('E', (), {'claude_shared': None, 'run_id': 'x'})())   # no file: no error
    text = rr.prompt_for({'agent': 'worker', 'claude_left': 9, 'claude_shared_path': '/x', 'slice': 's'})
    assert 'claude_left' not in text and 'claude_shared_path' not in text and '"slice"' in text, text


def test_slice_file_bytes():
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.realpath(tmp)
        with open(os.path.join(root, 'a.txt'), 'wb') as f:
            f.write(b'x' * 10)
        with open(os.path.join(root, 'b.txt'), 'wb') as f:
            f.write(b'y' * 25)
        os.makedirs(os.path.join(root, 'sub'))
        assert rr.slice_file_bytes(root, ['a.txt', 'b.txt', 'missing.txt']) == 35
        assert rr.slice_file_bytes(root, ['a.txt', 'sub']) == 10
        assert rr.slice_file_bytes(root, ['sub']) == 0
        assert rr.slice_file_bytes(root, None) == 0


def test_engine_gets_estimate():
    rt = runtime(claude_cap=300000)
    with open(os.path.join(rt.root, 'big.txt'), 'wb') as f:
        f.write(b'z' * 100)
    item = sl('s1', ['big.txt'])
    est = rt.engine().estimate
    assert callable(est)
    want = route.estimate_tokens(len(json.dumps(item, ensure_ascii=False)), 100, 'edit')
    want['new_files'] = 0      # RES-36 size tiers: owned files that do not exist yet
    assert est(item) == want, (est(item), want)
    rt.cleanup()
    off = runtime(claude_cap=0)
    assert off.engine().estimate is None
    off.cleanup()


def test_summary_estimate_lines():
    report = {'calls': [], 'substitutions': [], 'tokens_by_provider': {}, 'fable_share': 0.0,
              'astra_calls': 0, 'luna_calls': 0, 'free_requests_today': 0}
    est = {'raw': 300000, 'weighted': 75000, 'turns': 6}
    routed = {'slice_id': 's1', 'status': 'passed', 'attempts': 1, 'models': [], 'review': None,
              'route_reason': 'estimate_over_cap', 'estimate': est}
    text = rr._summary({'run': 'r', 'status': 'passed', 'unavailable': {}, 'slices': [routed],
                        'report': report, 'report_path': 'p'})
    assert 'routed: estimate_over_cap (estimate 75000 weighted / 300000 raw' in text, text

    def stop(budget):
        return rr._summary({'run': 'r', 'status': 'budget_stop', 'unavailable': {}, 'slices': [],
                            'report': report, 'report_path': 'p', 'budget': budget})
    base = {'used': 1, 'agent': 'worker', 'next': 2, 'cap': 3}
    with_est = stop(dict(base, estimate=est))
    assert 'was 75000 weighted (300000 raw)' in with_est, with_est
    plain = [ln for ln in stop(base).splitlines() if 'CLAUDE TOKEN CAP' in ln]
    assert len(plain) == 1 and 'estimate' not in plain[0], plain
    assert plain[0].endswith('Ask the owner before any rerun on Claude.'), plain
    assert with_est.replace(' The no-LLM estimate for this slice was 75000 weighted (300000 raw) Claude tokens.',
                            '') == stop(base), with_est
    # bug 1.0.265: an in-call stop counted other live runs; the line names them and the shared total
    shared = [ln for ln in stop({'used': 168011, 'agent': 'worker', 'next': 0, 'cap': 300000, 'others': 137896,
                                 'in_call': True}).splitlines() if 'CLAUDE TOKEN CAP' in ln][0]
    assert 'this run used 168011' in shared and 'other live runs of this project 137896' in shared, shared
    assert 'shared total 305907' in shared and 'stopped during its worker call' in shared, shared
    assert '(about 0)' not in shared and 'wait for the other runs to end' in shared, shared


def _read_jsonl(path):
    with open(path) as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


@legacy_route
def test_route_log_events_in_order():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    verdicts = [
        json.dumps({'verdict': 'fail', 'defects': [{'defect': 'bad', 'where': 'a.txt:1', 'to_pass': 'good', 'quote': 'works as asked'}]}),
        '{"verdict":"pass","defects":[]}',
    ]
    proc.replies['judge'] = lambda payload, cwd: verdicts.pop(0)
    out = rr.drive(rt, 'fix a.txt')
    assert out['status'] == 'done' and out['slices'][0]['attempts'] == 2, out
    events = _read_jsonl(rt.log_path)
    assert [e['event'] for e in events] == ['run_start', 'attempt', 'attempt', 'run_end'], events
    for ev in events:
        assert ev['run'] == out['run'] and ev['v'] == 1 and isinstance(ev['ts'], (int, float)), ev
    assert [e['attempt'] for e in events if e['event'] == 'attempt'] == [1, 2]
    assert events[-1]['status'] == 'done' and events[-1]['slices_done'] == 1
    assert set(events[-1]['tokens']) == {'fresh', 'cached', 'out'}


def test_route_log_appends_second_run():
    root = repo()
    proc1 = Proc()
    scripted(proc1)
    proc1.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt1 = runtime(proc1, root=root)
    rt1.run_id = 'run-1'
    out1 = rr.drive(rt1, 'first run')
    assert out1['status'] == 'done'
    before = open(rt1.log_path, 'rb').read()
    lines1 = before.splitlines()
    assert len(lines1) == 3

    proc2 = Proc()
    scripted(proc2)
    proc2.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt2 = runtime(proc2, root=root)
    rt2.run_id = 'run-2'
    out2 = rr.drive(rt2, 'second run')
    assert out2['status'] == 'done'
    after = open(rt2.log_path, 'rb').read()
    lines2 = after.splitlines()
    assert len(lines2) > len(lines1)
    assert after.startswith(before)
    assert lines2[:len(lines1)] == lines1


@legacy_route
def test_partial_report_then_final():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    verdicts = [
        json.dumps({'verdict': 'fail', 'defects': [{'defect': 'bad', 'where': 'a.txt:1', 'to_pass': 'good', 'quote': 'works as asked'}]}),
        '{"verdict":"pass","defects":[]}',
    ]
    proc.replies['judge'] = lambda payload, cwd: verdicts.pop(0)
    seen, calls = [], [0]

    def worker_reply(payload, cwd):
        calls[0] += 1
        if calls[0] == 2:
            rpath = os.path.join(rt.state, 'runs', rt.run_id, 'report.json')
            assert os.path.isfile(rpath), 'expected partial report before attempt 2'
            assert not os.path.exists(rpath + '.tmp')
            seen.append(json.load(open(rpath)))
        return writer({'a.txt': 'v%d\n' % calls[0]})(payload, cwd)

    proc.replies['worker'] = worker_reply
    out = rr.drive(rt, 'two attempts')
    assert out['status'] == 'done' and len(seen) == 1
    assert seen[0].get('partial') is True and seen[0].get('status') == 'running', seen[0]
    assert 'report' in seen[0] and isinstance(seen[0]['slices'], list)
    final = json.load(open(out['report_path']))
    assert not final.get('partial') and 'partial' not in final, final
    assert final['status'] == 'done'
    assert not os.path.exists(out['report_path'] + '.tmp')


@legacy_route
def test_attempts_for_brief():
    root = repo()
    goal1 = 'Update  Widget\nLogic'
    goal1_variant = '  update widget   logic '

    def run_once(run_id, goal, fail_first=False):
        proc = Proc()
        scripted(proc)
        s = sl('s1', ['a.txt'])
        s['goal'] = goal
        proc.replies['planner'] = plan_json(s)
        if fail_first:
            verdicts = [
                json.dumps({'verdict': 'fail', 'defects': [{'defect': 'bad', 'where': 'a.txt:1', 'to_pass': 'good', 'quote': 'works as asked'}]}),
                '{"verdict":"pass","defects":[]}',
            ]
            proc.replies['judge'] = lambda payload, cwd: verdicts.pop(0)
        rt = runtime(proc, root=root)
        rt.run_id = run_id
        out = rr.drive(rt, 'req ' + run_id)
        assert out['status'] == 'done'
        return rt.log_path

    log_path = run_once('b1', goal1, fail_first=True)
    run_once('b2', goal1_variant, fail_first=False)
    assert rr.attempts_for_brief(log_path, 'update widget logic') == 3
    assert rr.attempts_for_brief(log_path, 'some other goal') == 0
    assert rr.attempts_for_brief(os.path.join(root, '.state', 'missing.jsonl'), goal1) == 0
    with open(log_path, 'a') as fh:
        fh.write('{corrupt json line\n')
    assert rr.attempts_for_brief(log_path, goal1) == 3


def test_crlf_patch_keeps_cr_and_applied_refuses_an_unapplied_patch():
    import contextlib
    import io
    root = repo()
    path = os.path.join(root, 'crlf.txt')
    open(path, 'wb').write(b'one\r\n')
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-q', '-m', 'crlf')
    open(path, 'wb').write(b'one\r\ntwo\r\n')
    patch = runtime(root=root).git('diff', '--binary', 'HEAD')
    assert '+two\r\n' in patch, repr(patch)
    sh(root, 'git', 'checkout', '-q', 'crlf.txt')
    here = os.path.join(root, '.state', 'harness')
    rdir = os.path.join(here, 'state', 'route', 'runs', 'r1')
    os.makedirs(rdir)
    with open(os.path.join(rdir, 'final.patch'), 'w', newline='') as fh:
        fh.write(patch)
    rr.write_json_atomic(os.path.join(rdir, 'report.json'), {'run': 'r1', 'applied': False})
    orig_here = rr.HERE
    try:
        rr.HERE = os.path.join(root, '.claude', 'harness')
        shutil.copytree(here, rr.HERE)
        rdir = os.path.join(rr.HERE, 'state', 'route', 'runs', 'r1')
        with contextlib.redirect_stdout(io.StringIO()):
            assert rr.main(['applied', 'r1']) == 2
            sh(root, 'git', 'apply', os.path.join(rdir, 'final.patch'))
            assert open(path, 'rb').read() == b'one\r\ntwo\r\n'
            assert rr.main(['applied', 'r1']) == 0
    finally:
        rr.HERE = orig_here


def test_applied_subcommand():
    import contextlib
    import glob
    import io
    with tempfile.TemporaryDirectory(prefix='route_applied_') as tmp:
        state = os.path.join(tmp, 'state', 'route')
        run_id = '20261130-000001-99'
        rdir = os.path.join(state, 'runs', run_id)
        os.makedirs(rdir, exist_ok=True)
        rpath = os.path.join(rdir, 'report.json')
        rr.write_json_atomic(rpath, {'status': 'done', 'run': run_id, 'applied': False})
        orig_here = rr.HERE
        try:
            rr.HERE = tmp
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = rr.main(['applied', run_id])
            assert rc == 0, (rc, buf.getvalue())
            data = json.load(open(rpath))
            assert data['applied'] is True and not os.path.exists(rpath + '.tmp')
            events = _read_jsonl(os.path.join(state, 'route_log.jsonl'))
            assert len(events) == 1
            ev = events[0]
            assert ev['event'] == 'applied' and ev['run'] == run_id and ev['how'] == 'manual'
            assert ev['v'] == 1 and isinstance(ev['ts'], (int, float))

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = rr.main(['applied', 'unknown-run-id'])
            assert rc2 == 2 and len(buf2.getvalue().strip().splitlines()) == 1
            assert len(_read_jsonl(os.path.join(state, 'route_log.jsonl'))) == 1
        finally:
            rr.HERE = orig_here


def test_drive_apply_logs_applied():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    out = rr.drive(rt, 'apply me', apply=True)
    assert out['status'] == 'done' and out['applied'] is True
    events = _read_jsonl(rt.log_path)
    applied = [e for e in events if e['event'] == 'applied']
    assert len(applied) == 1, events
    assert applied[0]['run'] == out['run'] and applied[0]['how'] == 'auto'
    assert applied[0]['v'] == 1 and isinstance(applied[0]['ts'], (int, float))


def test_run_start_file_sizes():
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt', 'src/m.py', 'missing_new.py'], tag='ui'))
    req = '\n  First Title Line  \nsecond line\n'
    out = rr.drive(rt, req)
    assert out['status'] == 'done'
    events = _read_jsonl(rt.log_path)
    start = events[0]
    assert start['event'] == 'run_start' and start['run'] == out['run']
    assert start['project'] == os.path.basename(rt.root)
    assert start['request_sha1'] == rr.brief_hash(req)
    assert start['title_sha1'] == rr.brief_hash('First Title Line')
    assert start['lane'] == 'scoped'
    assert start['slices'] == [{
        'id': 's1',
        'tag': 'ui',
        'files_owned': [
            {'path': 'a.txt', 'size': len('one\n')},
            {'path': 'src/m.py', 'size': len('x = 1\n')},
            {'path': 'missing_new.py', 'size': None},
        ],
    }], start['slices']


def test_learn_collect_sources_dedup_and_bad_lines():
    with tempfile.TemporaryDirectory(prefix='route_learn_') as tmp:
        alpha_dir = os.path.join(tmp, 'proj_alpha', '.claude', 'harness', 'state', 'route')
        beta_dir = os.path.join(tmp, 'proj_beta', '.claude', 'harness', 'state', 'route')
        os.makedirs(alpha_dir, exist_ok=True)
        os.makedirs(beta_dir, exist_ok=True)
        alpha_log = os.path.join(alpha_dir, 'route_log.jsonl')
        alpha_tried = os.path.join(alpha_dir, 'tried.jsonl')
        beta_log = os.path.join(beta_dir, 'route_log.jsonl')

        with open(alpha_log, 'w') as fh:
            for line in (
                json.dumps({'event': 'run_start', 'run': 'r1', 'ts': 100, 'project': 'proj_alpha'}),
                json.dumps({'event': 'attempt', 'run': 'r1', 'slice': 's1', 'attempt': 1, 'ts': 105}),
                json.dumps({'event': 'run_end', 'run': 'r1', 'ts': 110, 'status': 'done'}),
                json.dumps({'event': 'applied', 'run': 'r1', 'ts': 120, 'how': 'manual'}),
                '',
                '{bad json line',
                '[1, 2, 3]',
            ):
                fh.write(line + '\n')
        with open(alpha_tried, 'w') as fh:
            fh.write(json.dumps({'run': 'r1', 'slice': 's1', 'attempt': 1, 'writer': 'm1', 'reason': 'failed'}) + '\n')
        with open(beta_log, 'w') as fh:
            for rec in (
                {'event': 'run_start', 'run': 'r2', 'ts': 50, 'project': 'custom_beta'},
                {'event': 'attempt', 'run': 'r2', 'slice': 's1', 'attempt': 1, 'ts': 55},
                {'event': 'attempt', 'run': 'r2', 'slice': 's1', 'attempt': 1, 'ts': 56},
                {'event': 'run_end', 'run': 'r2', 'ts': 60, 'status': 'done'},
                {'event': 'applied', 'run': 'r2', 'ts': 65, 'how': 'auto'},
            ):
                fh.write(json.dumps(rec) + '\n')

        orig_bytes = {p: open(p, 'rb').read() for p in (alpha_log, alpha_tried, beta_log)}
        pattern = os.path.join(tmp, '*', '.claude', 'harness', 'state', 'route', 'route_log.jsonl')
        sources = rr.learn_sources(pattern)
        assert sources == sorted([
            ('proj_alpha', alpha_log),
            ('proj_alpha', alpha_tried),
            ('proj_beta', beta_log),
        ]), sources

        out_path = os.path.join(tmp, 'missing', 'parent', 'outcomes.jsonl')
        res1 = rr.collect(sources, out_path)
        assert os.path.isfile(out_path)
        assert res1 == {'new': 9, 'dup': 1, 'bad': 2, 'logs': 3, 'projects': 2, 'out': out_path}, res1

        rows = _read_jsonl(out_path)
        assert len(rows) == 9
        assert [r.get('ts', 0) for r in rows] == [0, 50, 55, 60, 65, 100, 105, 110, 120]
        assert rows[0]['event'] == 'tried' and rows[0]['project'] == 'proj_alpha' and rows[0]['source'] == 'tried'
        by_run_event = {(r['run'], r['event']): r for r in rows}
        assert by_run_event[('r2', 'run_start')]['project'] == 'custom_beta'
        assert by_run_event[('r2', 'attempt')]['project'] == 'proj_beta'
        assert by_run_event[('r2', 'applied')]['source'] == 'route_log'
        assert by_run_event[('r1', 'attempt')]['project'] == 'proj_alpha'
        assert by_run_event[('r1', 'applied')]['project'] == 'proj_alpha'

        for p, raw in orig_bytes.items():
            assert open(p, 'rb').read() == raw, p

        before_lines = open(out_path).readlines()
        res2 = rr.collect(sources, out_path)
        assert res2 == {'new': 0, 'dup': 10, 'bad': 2, 'logs': 3, 'projects': 2, 'out': out_path}, res2
        assert open(out_path).readlines() == before_lines

        with open(out_path, 'a') as fh:
            fh.write('{corrupt out line\n')
        with open(beta_log, 'a') as fh:
            fh.write(json.dumps({'event': 'applied', 'run': 'r3', 'ts': 200, 'how': 'manual'}) + '\n')
        res3 = rr.collect(sources, out_path)
        assert res3['new'] == 1 and res3['dup'] == 10, res3
        raw_lines = open(out_path).read().splitlines()
        assert len(raw_lines) == 11
        assert raw_lines[9] == '{corrupt out line'
        assert json.loads(raw_lines[10])['run'] == 'r3'


def test_learn_main_dispatch():
    import contextlib
    import glob
    import io

    def run_main(argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = rr.main(argv)
        return rc, buf.getvalue()

    usage = 'usage: ./hx route learn collect [--glob PATTERN] [--out FILE]'
    for bad_argv in (
        ['learn'],
        ['learn', 'x'],
        ['learn', 'collect', '--glob'],
        ['learn', 'collect', '--out'],
        ['learn', 'collect', '--glob', '--out'],
        ['learn', 'collect', '--unknown', 'v'],
    ):
        rc, out = run_main(bad_argv)
        assert rc == 2 and out.strip() == usage, (bad_argv, rc, out)

    with tempfile.TemporaryDirectory(prefix='route_learn_cli_') as tmp:
        p1_dir = os.path.join(tmp, 'p1', '.claude', 'harness', 'state', 'route')
        p2_dir = os.path.join(tmp, 'p2', '.claude', 'harness', 'state', 'route')
        os.makedirs(p1_dir, exist_ok=True)
        os.makedirs(p2_dir, exist_ok=True)
        with open(os.path.join(p1_dir, 'route_log.jsonl'), 'w') as fh:
            fh.write(json.dumps({'event': 'run_start', 'run': 'r1', 'ts': 10}) + '\n')
        with open(os.path.join(p1_dir, 'tried.jsonl'), 'w') as fh:
            fh.write(json.dumps({'run': 'r1', 'slice': 's1', 'attempt': 1}) + '\n')
        with open(os.path.join(p2_dir, 'route_log.jsonl'), 'w') as fh:
            fh.write(json.dumps({'event': 'run_start', 'run': 'r2', 'ts': 20}) + '\n')

        pat = os.path.join(tmp, '*', '.claude', 'harness', 'state', 'route', 'route_log.jsonl')
        out_file = os.path.join(tmp, 'out', 'outcomes.jsonl')
        rc, out = run_main(['learn', 'collect', '--glob', pat, '--out', out_file])
        assert rc == 0, (rc, out)
        lines = out.splitlines()
        assert len(lines) == 1, lines
        assert lines[0] == 'learn collect: 3 new rows (0 dup, 0 bad) from 3 logs in 2 projects -> %s' % out_file

        orig_here = rr.HERE
        try:
            rr.HERE = tmp
            cfg_out = os.path.join(tmp, 'cfg_out', 'outcomes.jsonl')
            with open(os.path.join(tmp, 'config.json'), 'w') as fh:
                json.dump({'learn_out': cfg_out}, fh)
            rc2, out2 = run_main(['learn', 'collect', '--glob', pat])
            assert rc2 == 0 and os.path.isfile(cfg_out), (rc2, out2)
            assert out2.strip() == 'learn collect: 3 new rows (0 dup, 0 bad) from 3 logs in 2 projects -> %s' % cfg_out

            fallback = os.path.join(os.path.expanduser('~'), '.claude', 'harness-learn', 'outcomes.jsonl')
            with open(os.path.join(tmp, 'config.json'), 'w') as fh:
                fh.write('{bad json')
            assert rr._default_learn_out() == fallback
            os.unlink(os.path.join(tmp, 'config.json'))
            assert rr._default_learn_out() == fallback
        finally:
            rr.HERE = orig_here

        rc3, out3 = run_main(['learn', 'collect', '--glob', pat, '--out', tmp])
        assert rc3 == 2 and out3.strip().startswith('learn collect: cannot write %s: ' % tmp), (rc3, out3)


@legacy_route
def test_pick_cli_options_set_show_clear():
    import contextlib
    import glob
    import io

    def run_main(argv, stdin_text=None):
        buf = io.StringIO()
        orig_stdin = sys.stdin
        try:
            if stdin_text is not None:
                sys.stdin = io.StringIO(stdin_text)
            with contextlib.redirect_stdout(buf):
                rc = rr.main(argv)
        finally:
            sys.stdin = orig_stdin
        return rc, buf.getvalue()

    rc, out = run_main(['pick', 'options'])
    assert rc == 0, (rc, out)
    opts = json.loads(out)
    assert opts == route.pick_options() and opts['planner'] and opts['worker'] and opts['judge']

    rc, out = run_main(['pick', 'options', '--row', 'edit'])
    assert rc == 0, (rc, out)
    opts_edit = json.loads(out)
    assert opts_edit == route.pick_options('edit') and opts_edit['row'] == 'edit'

    for bad in (
        ['pick'],
        ['pick', 'bogus'],
        ['pick', 'options', '--row'],
        ['pick', 'options', '--bad', 'x'],
        ['pick', 'show', 'extra'],
        ['pick', 'set', 'extra'],
        ['pick', 'clear', 'extra'],
    ):
        rc, out = run_main(bad)
        assert rc == 2 and out.strip() == rr.PICK_USAGE, (bad, rc, out)

    with tempfile.TemporaryDirectory(prefix='route_pick_cli_') as tmp:
        state = os.path.join(tmp, 'state', 'route')
        pick_file = rr.pick_path(state)
        approval_file = os.path.join(state, 'fallback_approval.json')
        orig_here = rr.HERE
        try:
            rr.HERE = tmp
            rc, out = run_main(['pick', 'show'])
            assert rc == 0 and json.loads(out) is None, (rc, out)

            rc, out = run_main(['pick', 'set'], stdin_text='{bad json')
            assert rc == 2 and 'invalid pick JSON' in out and not os.path.exists(pick_file), (rc, out)

            # Off-table set without typed='fallback' exits 2 and writes nothing.
            for bad_typed in ('', 'FALLBACK', 'yes'):
                bad_payload = {
                    'row': 'edit',
                    'steps': {'planner': {'model': 'sol', 'effort': 'high'}},
                    'typed': bad_typed,
                }
                rc, out = run_main(['pick', 'set'], stdin_text=json.dumps(bad_payload))
                assert rc == 2 and 'typed="fallback"' in out, (bad_typed, rc, out)
                assert not os.path.exists(pick_file) and not os.path.exists(approval_file)

            # On-table effort pick succeeds without typed, then show returns it.
            on_payload = {
                'row': 'edit',
                'steps': {'worker': {'1': {'model': 'sonnet', 'effort': 'medium'}}},
                'typed': '',
            }
            before = time.time()
            rc, out = run_main(['pick', 'set'], stdin_text=json.dumps(on_payload))
            after = time.time()
            assert rc == 0 and os.path.isfile(pick_file) and not os.path.exists(pick_file + '.tmp'), (rc, out)
            assert not os.path.exists(approval_file)
            saved = json.loads(out)
            assert saved['v'] == 1 and before - 1 <= saved['at'] <= after + 1, saved
            assert saved['row'] == 'edit' and saved['typed'] == ''
            assert saved['steps'] == {'worker': {'1': {'model': 'sonnet', 'effort': 'medium'}}}

            rc, out = run_main(['pick', 'show'])
            assert rc == 0 and json.loads(out) == saved, (rc, out)

            # Off-table set with typed='fallback' succeeds and never writes fallback_approval.json.
            off_payload = {
                'row': 'edit',
                'steps': {'planner': {'model': 'sol', 'effort': 'high'}},
                'typed': 'fallback',
            }
            rc, out = run_main(['pick', 'set'], stdin_text=json.dumps(off_payload))
            assert rc == 0 and not os.path.exists(approval_file), (rc, out)
            saved_off = json.loads(out)
            assert saved_off['typed'] == 'fallback' and saved_off['steps']['planner'] == {'model': 'sol', 'effort': 'high'}
            rc, out = run_main(['pick', 'show'])
            assert rc == 0 and json.loads(out) == saved_off

            # Clear deletes the pending file and is idempotent.
            rc, out = run_main(['pick', 'clear'])
            assert rc == 0 and not os.path.exists(pick_file)
            rc, out = run_main(['pick', 'show'])
            assert rc == 0 and json.loads(out) is None
            rc, out = run_main(['pick', 'clear'])
            assert rc == 0
        finally:
            rr.HERE = orig_here


@legacy_route
def test_take_pick_and_drive_one_shot():
    with tempfile.TemporaryDirectory(prefix='route_take_pick_') as tmp:
        assert rr.take_pick(tmp) == (None, None)

        # Valid pick is read and deleted once.
        stored, errs = rr.pick_set(tmp, {
            'row': 'edit',
            'steps': {'worker': {'1': {'model': 'sonnet', 'effort': 'low'}}},
            'typed': '',
        }, now=1000.0)
        assert not errs and stored is not None and os.path.isfile(rr.pick_path(tmp))
        norm, dropped = rr.take_pick(tmp, now=1005.0)
        assert dropped is None and norm['row'] == 'edit' and norm['worker'][1]['effort'] == 'low'
        assert not os.path.exists(rr.pick_path(tmp))
        assert rr.take_pick(tmp, now=1010.0) == (None, None)

        # Expired file is deleted and noted as expired.
        rr.pick_set(tmp, {
            'row': 'edit',
            'steps': {'worker': {'1': {'model': 'sonnet', 'effort': 'low'}}},
            'typed': '',
        }, now=1000.0)
        norm_e, drop_e = rr.take_pick(tmp, now=1000.0 + route.PICK_MINUTES * 60 + 1)
        assert norm_e is None and drop_e is not None and drop_e['reason'] == 'expired', drop_e
        assert not os.path.exists(rr.pick_path(tmp))

        # Hand-forged off-table file without typed='fallback' is deleted and dropped.
        rr.write_json_atomic(rr.pick_path(tmp), {
            'v': 1, 'at': 2000.0, 'typed': '', 'row': 'edit',
            'steps': {'planner': {'model': 'sol', 'effort': 'high'}},
        })
        norm_f, drop_f = rr.take_pick(tmp, now=2001.0)
        assert norm_f is None and drop_f is not None and drop_f['reason'] == 'invalid', drop_f
        assert 'typed="fallback"' in drop_f['detail'] and not os.path.exists(rr.pick_path(tmp))

        # Corrupt JSON file is deleted and dropped.
        open(rr.pick_path(tmp), 'w').write('{not json')
        norm_c, drop_c = rr.take_pick(tmp, now=2001.0)
        assert norm_c is None and drop_c is not None and drop_c['reason'] == 'invalid', drop_c
        assert not os.path.exists(rr.pick_path(tmp))

    # One-shot through drive(): consumed and deleted by the first run, absent for the second.
    root = repo()
    proc1 = Proc()
    scripted(proc1)
    proc1.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt1 = runtime(proc1, root=root, fallback_ok=None)
    rt1.run_id = 'pick-run-1'
    _, errs = rr.pick_set(rt1.state, {
        'row': 'edit',
        'steps': {
            'planner': {'model': 'sol', 'effort': 'high'},
            'worker': {'1': {'model': 'neon', 'effort': 'medium'}},
        },
        'typed': 'fallback',
    })
    assert not errs and os.path.isfile(rr.pick_path(rt1.state))
    out1 = rr.drive(rt1, 'first run with pick')
    assert out1['status'] == 'done', out1
    assert not os.path.exists(rr.pick_path(rt1.state))
    assert not os.path.exists(os.path.join(rt1.state, 'fallback_approval.json'))
    assert proc1.of('planner')[0]['provider'] == O
    assert proc1.of('worker')[0]['provider'] == G
    rep1 = json.load(open(out1['report_path']))
    assert rep1['picks'] == out1['picks']
    assert rep1['picks']['typed'] is True and rep1['picks']['dropped'] == []
    assert {(p['step'], p['model'], p['effort']) for p in rep1['picks']['applied']} == {
        ('planner', 'sol', 'high'), ('worker.1', 'neon', 'medium')
    }, rep1['picks']
    events1 = _read_jsonl(rt1.log_path)
    pick_evs1 = [e for e in events1 if e['event'] == 'pick']
    assert len(pick_evs1) == 1 and pick_evs1[0]['run'] == 'pick-run-1' and pick_evs1[0]['typed'] is True
    summary1 = rr._summary(out1)
    pick_lines1 = [ln for ln in summary1.splitlines() if ln.startswith('  picks: ')]
    assert len(pick_lines1) == 1 and 'sol/high' in pick_lines1[0] and 'neon/medium' in pick_lines1[0]
    assert 'typed=fallback' in pick_lines1[0], pick_lines1

    # Second drive sees no pick file and uses default table models.
    proc2 = Proc()
    scripted(proc2)
    proc2.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt2 = runtime(proc2, root=root, fallback_ok=None)
    rt2.run_id = 'pick-run-2'
    out2 = rr.drive(rt2, 'second run without pick')
    assert out2['status'] == 'done', out2
    assert proc2.of('planner')[0]['provider'] == A
    assert proc2.of('worker')[0]['provider'] == A
    rep2 = json.load(open(out2['report_path']))
    assert rep2['picks'] == {'applied': [], 'dropped': [], 'typed': False}
    events2 = [e for e in _read_jsonl(rt2.log_path) if e['event'] == 'pick']
    assert len(events2) == 1
    assert not any(ln.startswith('  picks: ') for ln in rr._summary(out2).splitlines())


@legacy_route
def test_drive_drops_expired_forged_and_mismatched_picks_and_consumes_on_refusal():
    # Expired pick dropped in drive() and reported.
    proc_e = Proc()
    scripted(proc_e)
    proc_e.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt_e = runtime(proc_e)
    rr.pick_set(rt_e.state, {
        'row': 'edit',
        'steps': {'planner': {'model': 'sol', 'effort': 'high'}},
        'typed': 'fallback',
    }, now=time.time() - route.PICK_MINUTES * 60 - 10)
    out_e = rr.drive(rt_e, 'expired pick run')
    assert out_e['status'] == 'done' and not os.path.exists(rr.pick_path(rt_e.state))
    assert proc_e.of('planner')[0]['provider'] == A
    rep_e = json.load(open(out_e['report_path']))
    assert rep_e['picks']['applied'] == [] and rep_e['picks']['typed'] is False
    assert len(rep_e['picks']['dropped']) == 1 and rep_e['picks']['dropped'][0]['reason'] == 'expired'
    assert any(ln == '  picks: dropped file(expired)' for ln in rr._summary(out_e).splitlines())
    assert any(e['event'] == 'pick' and e['dropped'][0]['reason'] == 'expired' for e in _read_jsonl(rt_e.log_path))

    # Hand-forged pick (off-table without typed) dropped in drive() and reported.
    proc_f = Proc()
    scripted(proc_f)
    proc_f.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt_f = runtime(proc_f)
    rr.write_json_atomic(rr.pick_path(rt_f.state), {
        'v': 1, 'at': time.time(), 'typed': '', 'row': 'edit',
        'steps': {'planner': {'model': 'sol', 'effort': 'high'}},
    })
    out_f = rr.drive(rt_f, 'forged pick run')
    assert out_f['status'] == 'done' and not os.path.exists(rr.pick_path(rt_f.state))
    assert proc_f.of('planner')[0]['provider'] == A
    rep_f = json.load(open(out_f['report_path']))
    assert rep_f['picks']['applied'] == [] and rep_f['picks']['typed'] is False
    assert len(rep_f['picks']['dropped']) == 1 and rep_f['picks']['dropped'][0]['reason'] == 'invalid'
    assert any(ln == '  picks: dropped file(invalid)' for ln in rr._summary(out_f).splitlines())

    # Row-mismatched worker pick drops via Engine._drop_pick; _summary handles pick_dropped substitution cleanly.
    proc_m = Proc()
    scripted(proc_m)
    proc_m.replies['planner'] = plan_json(sl('s1', ['a.txt'], tag='edit'))
    rt_m = runtime(proc_m)
    rr.pick_set(rt_m.state, {
        'row': 'ui',
        'steps': {'worker': {'1': {'model': 'neon', 'effort': 'medium'}}},
        'typed': '',
    })
    out_m = rr.drive(rt_m, 'row mismatch pick run')
    assert out_m['status'] == 'done' and proc_m.of('worker')[0]['provider'] == A
    assert any(d['reason'] == 'row_mismatch' for d in out_m['picks']['dropped'])
    summary_m = rr._summary(out_m)
    assert any('worker.1(row_mismatch)' in ln for ln in summary_m.splitlines() if ln.startswith('  picks: '))

    # Refused run (out_of_tree) still consumes and deletes next_pick.json before any model call.
    proc_r = Proc()
    rt_r = runtime(proc_r)
    rr.pick_set(rt_r.state, {
        'row': 'edit',
        'steps': {'worker': {'1': {'model': 'sonnet', 'effort': 'low'}}},
        'typed': '',
    })
    out_r = rr.drive(rt_r, 'refused run', preset={'slices': [sl('s1', ['.state/ignored.txt'])], 'tag': 'edit'})
    assert out_r['status'] == 'out_of_tree' and proc_r.calls == []
    assert not os.path.exists(rr.pick_path(rt_r.state))
    assert 'picks' in json.load(open(out_r['report_path']))


def test_pick_leaves_run_args_unchanged():
    assert rr.run_args(['fix bug', '--test', 'pytest', '--root', '/tmp/r', '--apply', '--plan', 'p.json', '--slice', 's1']) == {
        'task': 'fix bug',
        'test_cmd': 'pytest',
        'apply': True,
        'root': '/tmp/r',
        'plan': 'p.json',
        'slice': 's1',
    }
    assert rr.run_args(['just task']) == {
        'task': 'just task',
        'test_cmd': None,
        'apply': False,
        'root': None,
        'plan': None,
        'slice': None,
    }


# ---- RES-36 token fixes (owner 2026-11-30): judge handoff (1.0.249), rejection forwarding, warm worktrees ----

def _one_slice(proc, files=('a.txt',)):
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', list(files)))


def _reject_then(verdicts):
    return lambda payload, cwd: verdicts.pop(0) if verdicts else '{"verdict":"pass","defects":[]}'


REJECT = json.dumps({'verdict': 'fail', 'defects': [{'defect': 'goal (a) not met', 'where': 'a.txt:1',
                                                      'to_pass': 'write the exact text', 'quote': 'works as asked'}]})


def _trees(rt):
    try:
        return [n for n in os.listdir(rt.worktree_dir) if n.startswith(rt.run_id)]
    except OSError:
        return []


def test_res36_judge_rejection_hands_off_to_neon_with_the_reasons():
    # fix 3 (owner 2026-11-30, 1.0.249): one Sol rejection hands the slice to the next model, it does not stop it
    proc = Proc()
    _one_slice(proc)
    proc.replies['judge'] = _reject_then([REJECT])
    rt = runtime(proc)
    rt.run_id = 'run-a'
    out = rr.drive(rt, 'fix a.txt')
    s1 = out['slices'][0]
    assert out['status'] == 'done' and s1['status'] == 'done' and s1['attempts'] == 2, (out['status'], s1)
    assert 'stop' not in s1 and s1['judge_rejects'] == 1 and s1['judge_handoffs'][0]['from'] == 'opus', s1
    assert [c['provider'] for c in proc.of('worker')] == [A, G], proc.of('worker')
    cmd = proc.of('worker')[0]['cmd']
    assert route.MODELS['opus'][1] in cmd and cmd[cmd.index('--effort') + 1] == 'medium', cmd   # Opus (the adopted pin, if any) at medium
    rej = proc.of('worker')[1]['payload']['previous']['rejection']
    assert rej['defects'][0] == {'where': 'a.txt:1', 'defect': 'goal (a) not met', 'to_pass': 'write the exact text'}
    assert '+changed by s1' in rej['diff_excerpt'] and rej['judge'] == 'sol', rej
    assert not [e for e in _read_jsonl(rt.log_path) if e['event'] == 'judge_reject']
    text = rr._summary(out)
    assert 'judge handoffs: 1' in text and 'JUDGE REJECT' not in text, text


def test_res36_a_slice_rejected_in_an_earlier_run_starts_on_neon_with_the_rejection():
    root = repo()
    proc = Proc()
    _one_slice(proc)
    proc.replies['judge'] = REJECT
    rt = runtime(proc, root=root)
    rt.run_id = 'run-a'
    out = rr.drive(rt, 'fix a.txt')
    s1 = out['slices'][0]
    assert out['status'] == 'refusal_hold' and s1['attempts'] == 3 and s1['judge_rejects'] == 3, s1
    assert not _trees(rt)                                   # run end: no warm tree left
    proc2 = Proc()
    _one_slice(proc2)
    rt2 = runtime(proc2, root=root)
    rt2.run_id = 'run-b'
    rr.drive(rt2, 'fix a.txt')
    assert [c['provider'] for c in proc2.of('worker')][0] == G     # Opus failed this slice before: Neon first
    tried = proc2.of('worker')[0]['payload']['tried']
    assert tried[0]['run'] == 'run-a' and tried[0]['rejection']['defects'][0]['where'] == 'a.txt:1', tried
    assert 'opus' in [t['writer'] for t in tried], tried


def test_judge_prompt_carries_fixes_10_11_and_both_rubric_tweaks():
    j = rr.INSTRUCTIONS['judge']
    assert 'cut off, elided, truncated or incomplete is never a fail reason' in j and 'fix 10' in j
    assert 'exit 0 in the frame means the test passed' in j
    assert 'never fail a slice on it; at most it is a nit' in j and 'fix 11' in j
    assert 'quotes the contract words it breaks' in j and 'the contract does not name is a nit' in j
    assert 'goes under "brief"' in j and '"brief":[string]' in j


def test_res36_warm_tree_is_reused_and_each_attempt_keeps_a_correct_diff():
    proc = Proc()
    _one_slice(proc)
    proc.replies['judge'] = _reject_then([REJECT])
    seen = []

    def worker(payload, cwd):
        seen.append((cwd, payload, open(os.path.join(cwd, 'a.txt')).read(), os.path.exists(os.path.join(cwd, 'junk.txt'))))
        text = 'line1\n' if len(seen) == 1 else seen[-1][2] + 'line2\n'
        return writer({'a.txt': text})(payload, cwd)
    proc.replies['worker'] = worker
    rt = runtime(proc)
    out = rr.drive(rt, 'fix a.txt', test_cmd='echo junk > junk.txt')
    assert out['status'] == 'done' and out['slices'][0]['attempts'] == 2, out
    (cwd1, p1, a1, _), (cwd2, p2, a2, junk2) = seen
    assert a1 == 'one\n' and 'warm_tree' not in p1
    assert a2 == 'line1\n' and not junk2, (a2, junk2)       # kept the edit, dropped what the test wrote
    assert p2['warm_tree'] == {'files': ['a.txt'], 'reset_outside_owned': []}, p2.get('warm_tree')
    assert p2['previous']['rejection']['defects'][0]['where'] == 'a.txt:1' and p2['rejection_rule']
    # 20261207-161556: the tree keeps its path (cargo's target/ bakes it in), only the attempt name moves on
    assert cwd1 == cwd2, (cwd1, cwd2)
    name1 = os.path.basename(cwd1)
    name2 = name1[:-1] + '3'
    assert name1.endswith('-2'), name1      # tree -1 ran the test on the untouched tree (route.test_baseline)
    d1 = open(os.path.join(out['dir'], name1 + '.diff')).read()
    d2 = open(os.path.join(out['dir'], name2 + '.diff')).read()
    logs = sorted(f for f in os.listdir(out['dir']) if '.test-' in f)
    assert any(f.startswith(name1 + '.test-') for f in logs) and any(f.startswith(name2 + '.test-') for f in logs), logs
    assert '+line1' in d1 and '+line2' not in d1 and 'junk' not in d1
    assert '-one' in d2 and '+line1' in d2 and '+line2' in d2 and 'junk' not in d2, d2   # against the base
    patch = open(out['patch']).read()
    assert '+line1' in patch and '+line2' in patch and 'junk' not in patch
    assert not _trees(rt) and name1 not in sh(rt.root, 'git', 'worktree', 'list')


def test_attempt_tree_gets_ignored_tool_links_and_godot_cache_copy():
    # 20261206-101603: a Godot slice test needs .tools/godot and game/.godot, both git-ignored
    root = repo()
    open(os.path.join(root, '.gitignore'), 'a').write('.tools/\n.godot/\nbig/\n')
    os.makedirs(os.path.join(root, 'game', '.godot'))
    open(os.path.join(root, 'game', 'project.godot'), 'w').write('config_version=5\n')
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-qm', 'godot')
    os.makedirs(os.path.join(root, '.tools'))
    open(os.path.join(root, '.tools', 'godot'), 'w').write('bin\n')
    open(os.path.join(root, 'game', '.godot', 'cache'), 'w').write('imported\n')
    os.makedirs(os.path.join(root, 'big'))
    open(os.path.join(root, 'big', 'x'), 'w').write('x\n')
    proc = Proc()
    _one_slice(proc)
    seen = []

    def worker(payload, cwd):
        seen.append((os.path.islink(os.path.join(cwd, '.tools')), os.path.islink(os.path.join(cwd, '.tools', 'godot')),
                     open(os.path.join(cwd, '.tools', 'godot')).read(),
                     os.path.islink(os.path.join(cwd, 'game', '.godot')),
                     open(os.path.join(cwd, 'game', '.godot', 'cache')).read(), os.path.exists(os.path.join(cwd, 'big'))))
        return writer({'a.txt': 'two\n'})(payload, cwd)
    proc.replies['worker'] = worker
    rt = runtime(proc, root=root)
    out = rr.drive(rt, 'fix a.txt', test_cmd='test -f .tools/godot && echo w >> game/.godot/cache')
    assert out['status'] == 'done', out
    assert seen == [(False, True, 'bin\n', False, 'imported\n', False)], seen
    patch = open(out['patch']).read()
    assert '+two' in patch and '.tools' not in patch and '.godot' not in patch, patch
    assert open(os.path.join(root, 'game', '.godot', 'cache')).read() == 'imported\n'   # the copy took the write
    assert open(os.path.join(root, '.tools', 'godot')).read() == 'bin\n'
    # an explicit list replaces the default; a path that is not ignored or escapes the root is skipped
    rt2 = runtime(Proc(), root=root, worktree_links=['big', 'src', '../x'], worktree_copies=[])
    rt2.head = sh(root, 'git', 'rev-parse', 'HEAD').strip()
    tree = rt2._fresh_tree('s9')
    try:
        assert os.path.islink(os.path.join(tree, 'big', 'x')) and not os.path.exists(os.path.join(tree, '.tools'))
        assert not os.path.exists(os.path.join(tree, 'game', '.godot')) and not os.path.islink(os.path.join(tree, 'src'))
    finally:
        rt2._drop('s9')
    assert open(os.path.join(root, 'big', 'x')).read() == 'x\n'


def test_attempt_tree_gets_the_installed_harness_without_its_state():
    # 20261207-103057: './hg test lint' loads .claude/harness/codex_delegate.py, ignored but for config.json
    for partly in (True, False):
        root = repo()
        h = os.path.join(root, '.claude', 'harness')
        os.makedirs(os.path.join(h, 'state'))
        os.makedirs(os.path.join(h, 'console'))
        open(os.path.join(root, '.claude', 'CLAUDE.md'), 'w').write('x\n')
        open(os.path.join(h, 'config.json'), 'w').write('{}\n')
        open(os.path.join(h, 'codex_delegate.py'), 'w').write('X = 1\n')
        open(os.path.join(h, 'console', 'b.py'), 'w').write('b\n')
        open(os.path.join(h, 'state', 'live.json'), 'w').write('live\n')
        open(os.path.join(root, '.gitignore'), 'a').write(
            '.claude/harness/*\n!.claude/harness/config.json\n' if partly else '.claude/harness/\n')
        sh(root, 'git', 'add', '-A')
        sh(root, 'git', 'commit', '-qm', 'harness')
        rt = runtime(Proc(), root=root)
        rt.head = sh(root, 'git', 'rev-parse', 'HEAD').strip()
        tree = rt._fresh_tree('s1')
        try:
            t = os.path.join(tree, '.claude', 'harness')
            assert os.path.isdir(t) and not os.path.islink(t), partly
            assert open(os.path.join(t, 'codex_delegate.py')).read() == 'X = 1\n'
            c = os.path.join(t, 'console')   # a link, or a real folder of links
            assert os.path.islink(c) or os.path.islink(os.path.join(c, 'b.py')), partly
            assert open(os.path.join(c, 'b.py')).read() == 'b\n' and not os.path.exists(os.path.join(t, 'state')), partly
            assert os.path.islink(os.path.join(t, 'config.json')) != partly       # tracked: the tree's own copy
            assert sh(tree, 'git', 'status', '--porcelain').strip() == '', partly
            os.makedirs(os.path.join(t, 'state'))                                # a test writes its own state
            open(os.path.join(t, 'state', 'live.json'), 'w').write('test\n')
        finally:
            rt._drop('s1')
        assert open(os.path.join(h, 'state', 'live.json')).read() == 'live\n'
        # an explicit list without .claude/harness replaces the default
        rt2 = runtime(Proc(), root=root, worktree_links=[], worktree_copies=[])
        rt2.head = rt.head
        tree = rt2._fresh_tree('s2')
        try:
            assert not os.path.exists(os.path.join(tree, '.claude', 'harness', 'codex_delegate.py'))
        finally:
            rt2._drop('s2')


def test_linked_harness_dirs_ignored_by_a_slash_line_stay_out_of_the_diff():
    # Acme 20261207-152327: '__pycache__/' and '.claude/harness/backup/' match only a directory; linked as
    # symlinks they entered the attempt diff and every attempt was refused as 'wrote outside files_owned'
    root = repo()
    h = os.path.join(root, '.claude', 'harness')
    for d in ('__pycache__', 'backup', 'state'):
        os.makedirs(os.path.join(h, d))
    open(os.path.join(h, 'config.json'), 'w').write('{}\n')
    open(os.path.join(h, '__pycache__', 'route.cpython-312.pyc'), 'w').write('pyc\n')
    open(os.path.join(h, 'backup', 'old.py'), 'w').write('old\n')
    open(os.path.join(root, '.gitignore'), 'a').write('.claude/harness/backup/\n__pycache__/\n.claude/harness/state/\n')
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-qm', 'harness')
    rt = runtime(Proc(), root=root)
    rt.head = sh(root, 'git', 'rev-parse', 'HEAD').strip()
    tree = rt._fresh_tree('s1')
    try:
        t = os.path.join(tree, '.claude', 'harness')
        for d in ('__pycache__', 'backup'):
            assert os.path.isdir(os.path.join(t, d)) and not os.path.islink(os.path.join(t, d)), d
        assert open(os.path.join(t, 'backup', 'old.py')).read() == 'old\n'
        assert open(os.path.join(t, '__pycache__', 'route.cpython-312.pyc')).read() == 'pyc\n'
        assert sh(tree, 'git', 'status', '--porcelain', '--untracked-files=all').strip() == ''
        open(os.path.join(tree, 'a.txt'), 'w').write('changed\n')
        change = rt.diff({'id': 's1'})
        assert change['files'] == ['a.txt'], change['files']
    finally:
        rt._drop('s1')


def test_attempt_tree_gets_gdextension_libs_and_lfs_content():
    # 20261206-112120: game/bin/libhgsim.so (git-ignored GDExtension output) and LFS .glb content
    if subprocess.run(['git', 'lfs', 'version'], capture_output=True).returncode:
        print('skip: git-lfs not installed')
        return
    root = repo()
    sh(root, 'git', 'lfs', 'install', '--local')
    open(os.path.join(root, '.gitattributes'), 'w').write('*.glb filter=lfs diff=lfs merge=lfs -text\n')
    open(os.path.join(root, '.gitignore'), 'a').write('game/bin/\n')
    os.makedirs(os.path.join(root, 'game', 'assets'))
    open(os.path.join(root, 'game', 'project.godot'), 'w').write('config_version=5\n')
    open(os.path.join(root, 'game', 'x.gdextension'), 'w').write(
        '[libraries]\nlinux.x86_64 = "res://bin/libx.so"\n')
    open(os.path.join(root, 'game', 'assets', 'npc.glb'), 'wb').write(b'glTF real mesh\n')
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-qm', 'lfs')
    assert b'git-lfs' in subprocess.run(['git', 'show', 'HEAD:game/assets/npc.glb'], cwd=root,
                                        capture_output=True).stdout
    os.makedirs(os.path.join(root, 'game', 'bin'))
    open(os.path.join(root, 'game', 'bin', 'libx.so'), 'w').write('elf\n')
    proc = Proc()
    _one_slice(proc)
    seen = []

    def worker(payload, cwd):
        seen.append((open(os.path.join(cwd, 'game', 'bin', 'libx.so')).read(),
                     open(os.path.join(cwd, 'game', 'assets', 'npc.glb'), 'rb').read()))
        return writer({'a.txt': 'two\n'})(payload, cwd)
    proc.replies['worker'] = worker
    out = rr.drive(runtime(proc, root=root), 'fix a.txt', test_cmd='test -f game/bin/libx.so')
    assert out['status'] == 'done', out
    assert seen == [('elf\n', b'glTF real mesh\n')], seen
    patch = open(out['patch']).read()
    assert '+two' in patch and 'npc.glb' not in patch and 'game/bin' not in patch, patch
    # route.worktree_lfs false: pointers stay
    rt2 = runtime(Proc(), root=root, worktree_lfs=False)
    rt2.head = sh(root, 'git', 'rev-parse', 'HEAD').strip()
    tree = rt2._fresh_tree('s9')
    try:
        assert b'git-lfs' in open(os.path.join(tree, 'game', 'assets', 'npc.glb'), 'rb').read()
        assert os.path.islink(os.path.join(tree, 'game', 'bin', 'libx.so'))
    finally:
        rt2._drop('s9')


def test_warm_tree_keeps_lfs_content():
    # 20261210-043812: the warm retry reset the tree with checkout-index, which wrote every LFS file back
    # as its pointer text, so attempts 2 and 3 failed 'Invalid GLB JSON chunk' before any rebuild ran
    if subprocess.run(['git', 'lfs', 'version'], capture_output=True).returncode:
        print('skip: git-lfs not installed')
        return
    root = repo()
    sh(root, 'git', 'lfs', 'install', '--local')
    open(os.path.join(root, '.gitattributes'), 'w').write('*.glb filter=lfs diff=lfs merge=lfs -text\n')
    os.makedirs(os.path.join(root, 'game', 'assets'))
    open(os.path.join(root, 'game', 'assets', 'npc.glb'), 'wb').write(b'glTF real mesh\n')
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-qm', 'lfs')
    open(os.path.join(root, 'game', 'assets', 'tree.glb'), 'wb').write(b'glTF generated tree\n')   # untracked
    proc = Proc()
    _one_slice(proc)
    proc.replies['judge'] = _reject_then([REJECT])
    seen = []

    def worker(payload, cwd):
        seen.append((cwd, open(os.path.join(cwd, 'game', 'assets', 'npc.glb'), 'rb').read(),
                     open(os.path.join(cwd, 'game', 'assets', 'tree.glb'), 'rb').read()))
        return writer({'a.txt': 'two\n' * len(seen)})(payload, cwd)
    proc.replies['worker'] = worker
    out = rr.drive(runtime(proc, root=root), 'fix a.txt',      # the test rebuilds both GLBs
                   test_cmd='printf x > game/assets/npc.glb; printf x > game/assets/tree.glb')
    assert out['status'] == 'done' and out['slices'][0]['attempts'] == 2, out
    assert seen[0][0] == seen[1][0], seen                     # the warm tree was reused
    for _, npc, tree in seen:
        assert npc == b'glTF real mesh\n' and tree == b'glTF generated tree\n', seen


def test_gpu_queue_wait_is_not_test_time():
    # 20261206-115504: the test's ./hx gpu run sat in the queue behind another project's lease; route
    # killed it at the test timeout and the fault model called it a brief_defect
    rt = runtime(timeouts=(60, 2))
    wait = 'echo queued 7 0 >> "$HX_GPU_QUEUE_FILE"; sleep 3; echo granted 7 0 >> "$HX_GPU_QUEUE_FILE"; '
    code, log = rt.shell(wait + 'echo ran')
    assert code == 0 and 'ran' in log, (code, log)
    code, log = rt.shell(wait + 'sleep 4')          # test time itself still counts
    assert code == 124 and 'timed out after 2 s (not counting' in log, log
    rt.gpu_queue_max = 1                             # never granted: the queue limit, then the timeout
    code, log = rt.shell('echo queued 7 0 >> "$HX_GPU_QUEUE_FILE"; sleep 30')
    assert code == 124 and log.startswith('GPU lease never granted'), log
    assert not [f for f in os.listdir(rt.state) if f.startswith('gpu-queue.')]
    kind, why = rt_engine_fault(log)
    assert kind == 'env', (kind, why)
    # gpu_lease writes the marks
    import gpu_lease
    mark = os.path.join(tempfile.mkdtemp(), 'q')
    os.environ['HX_GPU_QUEUE_FILE'] = mark
    try:
        gpu_lease._queue_mark('queued')
    finally:
        del os.environ['HX_GPU_QUEUE_FILE']
    assert open(mark).read().startswith('queued %d ' % os.getpid())


def test_disk_claim_refused_is_env_fault():
    # a test the disk pre-flight or ledger refused (exit 4, 'disk claim refused') is the environment's fault, like
    # 'CPU slot never granted': not a brief defect, not a worker failure, no judge
    refusal = 'disk claim refused: rsync 30.0 GiB to /mnt/e, free 103.0 GiB, other claims 60.0 GiB, warn 50 GiB'
    assert rr.disk_refused(4, refusal + '\n') is True
    assert rr.disk_refused(1, refusal) is False and rr.disk_refused(4, 'No such file') is False
    # the pre-flight hook's own text (a script's rsync inside the test) counts too
    assert rr.disk_refused(4, 'DISK PRE-FLIGHT: rsync of unknown size to /mnt/e/x refused. Drive /mnt/e: free 1') is True
    assert rr.disk_refused(0, 'DISK PRE-FLIGHT: rsync refused') is False
    rt = runtime()
    code, log = rt.shell("echo '%s' >&2; exit 4" % refusal)
    assert code == 4 and log.startswith(rr.DISK_NOTE) and refusal in log, (code, log)
    assert rr.DISK_NOTE.startswith('disk claim refused'), rr.DISK_NOTE
    code, log4 = rt.shell('echo other; exit 4')              # exit 4 without the refusal text: an ordinary failure
    assert code == 4 and rr.DISK_NOTE not in log4, log4
    code, log1 = rt.shell("echo '%s'; exit 1" % refusal)     # the text without exit 4: an ordinary failure
    assert code == 1 and rr.DISK_NOTE not in log1, log1
    asked = []

    def model_fault(item, defects, change, frame, log=None):
        asked.append(log)
        return 'brief', 'x'
    fault = rr.disk_fault(model_fault)
    kind, why = fault({}, ['tests: fail'], {}, None, log=log)
    assert kind == 'env' and why.startswith('disk claim refused') and not asked, (kind, why, asked)
    assert fault({}, ['tests: fail'], {}, rr.DISK_NOTE)[0] == 'env' and not asked
    assert fault({}, ['tests: fail'], {}, None, log=log4) == ('brief', 'x') and asked == [log4]
    # the whole run: refused on the untouched tree and after the change
    proc = Proc()
    _one_slice(proc)
    out = rr.drive(runtime(proc), 'fix a.txt', test_cmd="echo '%s' >&2; exit 4" % refusal)
    agents = [c['agent'] for c in proc.calls]
    assert 'judge' not in agents and 'fault' not in agents, agents
    s = out['slices'][0]
    assert out['status'] != 'done' and s.get('status') != 'brief_defect' and out['status'] != 'brief_defect', out
    assert s['defects'][0].startswith('tests: fail outside the slice twice: disk claim refused'), s
    assert str(s.get('fault') or rr.DISK_NOTE).startswith('disk claim refused'), s


def rt_engine_fault(log):
    m = route._ENV_FAULT.search(log)
    return ('env', m.group(0)) if m else ('other', '')


def test_res36_warm_tree_resets_writes_outside_files_owned():
    proc = Proc()
    _one_slice(proc)
    seen = []

    def worker(payload, cwd):
        seen.append((payload, open(os.path.join(cwd, 'a.txt')).read(), open(os.path.join(cwd, 'src', 'm.py')).read(),
                     os.path.exists(os.path.join(cwd, 'new_stray.txt'))))
        files = {'a.txt': 'mine\n'}
        if len(seen) == 1:
            files.update({'src/m.py': 'x = 2\n', 'new_stray.txt': 'n\n'})
        return writer(files)(payload, cwd)
    proc.replies['worker'] = worker
    rt = runtime(proc)
    out = rr.drive(rt, 'fix a.txt')
    assert out['status'] == 'done' and out['slices'][0]['attempts'] == 2, out
    p2, a2, m2, new2 = seen[1]
    assert a2 == 'mine\n' and m2 == 'x = 1\n' and not new2, seen[1][1:]
    assert p2['warm_tree']['files'] == ['a.txt'] and sorted(p2['warm_tree']['reset_outside_owned']) == \
        ['new_stray.txt', 'src/m.py'], p2['warm_tree']
    assert 'm.py' not in open(out['patch']).read()


def test_res36_warm_worktrees_off_gives_a_fresh_tree_per_attempt():
    proc = Proc()
    _one_slice(proc)
    proc.replies['judge'] = _reject_then([REJECT])
    seen = []

    def worker(payload, cwd):
        seen.append((payload, open(os.path.join(cwd, 'a.txt')).read()))
        return writer({'a.txt': 'v%d\n' % len(seen)})(payload, cwd)
    proc.replies['worker'] = worker
    rt = runtime(proc, warm_worktrees=False)
    out = rr.drive(rt, 'fix a.txt')
    assert out['status'] == 'done' and seen[1][1] == 'one\n' and 'warm_tree' not in seen[1][0], seen


def test_res36_warm_tree_not_reused_after_a_failed_call_or_a_moved_head():
    rt = runtime()
    item = sl()
    rt.head = rt.base = rt.snapshot()
    path = rt._fresh_tree('s1')
    open(os.path.join(path, 'a.txt'), 'w').write('w\n')
    rt.diff(item)
    rt.call_failed['s1'] = 'timeout'                 # a stall or timeout left a half-written tree
    assert rt._warm_tree('s1', ['a.txt']) is None
    rt.call_failed['s1'] = None
    other = sh(rt.root, 'git', 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'moved').strip()
    saved, rt.head = rt.head, other                    # a slice was accepted since: the base moved
    assert rt._warm_tree('s1', ['a.txt']) is None
    rt.head = saved
    got = rt._warm_tree('s1', ['a.txt'])
    assert got and open(os.path.join(got[0], 'a.txt')).read() == 'w\n' and got[1]['files'] == ['a.txt']
    rt.warm = False
    assert rt._warm_tree('s1', ['a.txt']) is None
    rt.cleanup()
    assert not os.path.exists(got[0])


def test_res36_accepted_slice_drops_its_tree_before_the_next_slice():
    proc = Proc()
    scripted(proc)
    others = []

    def worker(payload, cwd):
        others.append(sorted(n for n in os.listdir(os.path.dirname(cwd)) if n != os.path.basename(cwd)))
        return writer({payload['contract']['files_owned'][0]: 'changed\n'})(payload, cwd)
    proc.replies['worker'] = worker
    rt = runtime(proc)
    out = rr.drive(rt, 'change both files')
    assert out['status'] == 'done' and others == [[], []], others
    assert not _trees(rt)


def test_res36_sweep_removes_old_trees_of_a_live_pid_and_stays_in_the_tree_dir():
    rt = runtime()
    os.makedirs(rt.worktree_dir, exist_ok=True)
    old_live = os.path.join(rt.worktree_dir, '20261119-010101-%d-s1-1' % os.getppid())
    sh(rt.root, 'git', 'worktree', 'add', '--detach', old_live, 'HEAD')
    outside = tempfile.mkdtemp()
    os.symlink(outside, os.path.join(rt.worktree_dir, '20261119-010101-1-s9-1'))
    rt.sweep()
    assert not os.path.exists(old_live) and os.path.isdir(outside), os.listdir(rt.worktree_dir)
    rt.sweep_hours = 0                                   # 0: age bound off, a live pid's tree is kept
    sh(rt.root, 'git', 'worktree', 'add', '--detach', old_live, 'HEAD')
    rt.sweep()
    assert os.path.exists(old_live)
    # owner 2026-12-02 (task stoppage): an old tree whose pid is still the run that made it is never swept
    rt.sweep_hours = 12
    with mock.patch.object(rr, '_started_before', lambda pid, epoch: True):
        rt.sweep()
    assert os.path.exists(old_live)
    assert rr._started_before(os.getpid(), time.time()) and not rr._started_before(os.getpid(), time.time() - 86400)


def test_idle_watch_counts_cpu_of_a_silent_child_as_progress():
    # owner 2026-12-02 (task stoppage): a long silent test the worker runs is not idle; a sleeping one is
    busy = ['bash', '-c', "python3 -c 'import time\nt=time.time()\nwhile time.time()-t<3: pass'; true"]
    with mock.patch.object(rr, 'IDLE_CPU_STEP', 0.2):
        rr.run_group(busy, '', 30, idle=1.5)
        try:
            rr.run_group(['bash', '-c', 'sleep 3; true'], '', 30, idle=1.5)
            assert False, 'a silent sleeping child must still hit the idle stop'
        except rr.IdleStop:
            pass


def test_res36_sigterm_and_exit_clean_up_the_trees():
    import signal as sig
    rt = runtime()
    calls = []
    rt.cleanup = lambda: calls.append(1)
    before = sig.getsignal(sig.SIGTERM)
    restore = rr._cleanup_on_exit(rt)
    handler = sig.getsignal(sig.SIGTERM)
    try:
        handler(sig.SIGTERM, None)
        assert False, 'SIGTERM must unwind'
    except SystemExit as e:
        assert e.code == 128 + sig.SIGTERM
    restore()
    assert sig.getsignal(sig.SIGTERM) == before


def test_res36_config_keys_reach_the_engine():
    rt = runtime(self_check=True)
    eng = rt.engine()
    assert eng.self_check_on is True and not hasattr(eng, 'judge_retries') and runtime().warm is True
    assert 'self_check' in rr.INSTRUCTIONS and '"checklist"' in rr.INSTRUCTIONS['worker']
    assert 'warm_tree' in rr.INSTRUCTIONS['worker'] and 'previous.rejection' in rr.INSTRUCTIONS['worker']


def test_test_log_file_keeps_the_whole_output():
    # RES-36 (owner 2026-11-30): the saved .test-N.log was cut to its last 200 lines; it now keeps the whole output
    rt = runtime()
    rt.evidence_dir = tempfile.mkdtemp()
    code, log = rt.shell('for i in $(seq 1 450); do echo line $i; done; echo 100% tests passed')
    assert code == 0 and log.count('\n') == 451
    name = [n for n in rt.evidence if '.test-' in n][0]
    text = open(os.path.join(rt.evidence_dir, name)).read()
    assert text.startswith('exit 0: for i') and '\nline 1\n' in text and text.rstrip().endswith('100% tests passed')

def test_res36_size_estimate_is_in_report_and_route_log_and_estimates_reads_old_reports():
    import contextlib
    import glob
    import io
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    out = rr.drive(rt, 'change both files', test_cmd='test -f a.txt')
    rep = json.load(open(out['report_path']))
    for s in rep['slices']:
        for key in ('estimate_lines', 'estimate_confidence', 'estimate_basis', 'size_tier', 'routed_row',
                    'attempt_lines', 'actual_lines'):
            assert key in s, (key, s)
        assert s['attempt_lines'][0]['attempt'] == 1 and s['actual_lines'] == s['attempt_lines'][-1]['actual_lines']
        assert s['actual_lines'] == route.count_diff_lines(open(os.path.join(out['dir'], [
            n for n in os.listdir(out['dir']) if re.search(r'-%s-\d+\.diff$' % s['id'], n)][0])).read())
    logs = glob.glob(os.path.join(os.path.dirname(os.path.dirname(out['dir'])), 'route_log.jsonl'))
    events = [json.loads(ln) for ln in open(logs[0])]
    att = [e for e in events if e.get('event') == 'attempt']
    assert att and all('estimate_lines' in e and 'actual_lines' in e and 'size_tier' in e for e in att), att[:1]
    runs = os.path.dirname(out['dir'])
    os.makedirs(os.path.join(runs, 'old-run'))
    with open(os.path.join(runs, 'old-run', 'report.json'), 'w') as fh:     # a report from before the size tiers
        json.dump({'status': 'done', 'slices': [{'slice_id': 's1', 'status': 'done', 'attempts': 1}]}, fh)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = rr.main(['estimates', runs])
    text = buf.getvalue()
    assert rc == 0 and 'slices 2 (skipped, no estimate or no first diff: 1)' in text, text
    assert 'Sonnet gate (< 30 lines)' in text and 'mean absolute error' in text

def test_res36_full_test_command_in_report_route_log_and_test_log():
    import glob
    proc = Proc()
    rt = runtime(proc)
    scripted(proc)
    cmd = 'test -f a.txt && echo "' + 'z' * 300 + '"'
    out = rr.drive(rt, 'change both files', test_cmd=cmd)
    rep = json.load(open(out['report_path']))
    tests = [s['tests'] for s in rep['slices'] if (s.get('tests') or {}).get('cmd')]
    assert tests and all(t['cmd'] == cmd and isinstance(t['exit'], int) for t in tests), tests
    log = glob.glob(os.path.join(os.path.dirname(os.path.dirname(out['dir'])), 'route_log.jsonl'))[0]
    att = [json.loads(ln) for ln in open(log) if '"attempt"' in ln]
    assert any(e.get('test_cmd') == cmd and 'test_exit' in e for e in att), att[:1]
    heads = [open(os.path.join(out['dir'], n)).readline() for n in os.listdir(out['dir']) if '.test-' in n]
    assert all(h.rstrip('\n').endswith(': ' + cmd) for h in heads), heads
    judge = [c for c in proc.calls if c['agent'] == 'judge']
    frames = [str(c['payload'].get('test_frame') or '').split('\n') for c in judge]
    assert any(f[0].startswith('exit ') and f[1:2] == ['command: ' + cmd] for f in frames), frames

def _answer_when_paused(state, decisions, timeout=20):
    """A thread that answers each pause.json that turns 'paused' with the next decision, as the owner would."""
    import glob
    import threading
    done = []

    def run():
        t0 = time.time()
        while decisions and time.time() - t0 < timeout:
            for path in glob.glob(os.path.join(state, 'runs', '*', 'pause.json')):
                try:
                    rec = json.load(open(path))
                except (OSError, ValueError):
                    continue
                answer = os.path.join(os.path.dirname(path), 'pause-decision.json')
                if rec.get('status') == 'paused' and rec.get('asked_at') not in done and not os.path.exists(answer):
                    done.append(rec.get('asked_at'))
                    d = decisions.pop(0)
                    assert rr.pause_answer(state, rec['run'], *d) is None
            time.sleep(0.02)
    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


def test_res36_token_pause_decline_stops_the_run_cleanly_and_logs_it():
    proc = Proc()
    rt = runtime(proc, attempt_pause=1, pause_poll=0.02)
    scripted(proc)
    th = _answer_when_paused(rt.state, [('decline',)])
    out = rr.drive(rt, 'change both files', test_cmd='test -f a.txt')
    th.join(5)
    assert out['status'] == 'declined' and rr.exit_code(out) == 10, out['status']
    first = out['slices'][0]
    assert first['status'] == 'declined' and first['pause']['decision'] == 'decline'
    assert out['slices'][1]['status'] == 'blocked'           # nothing ran after the decline
    rec = json.load(open(os.path.join(out['dir'], 'pause.json')))
    assert rec['status'] == 'declined' and rec['slice'] == first['id'] and rec['threshold'] == 1
    assert rec['approve'].startswith('./hx route approve ') and rec['worktree'] and rec['tokens'] >= 1
    assert not os.path.exists(os.path.join(out['dir'], 'pause-decision.json'))
    events = [json.loads(ln) for ln in open(rt.log_path)]
    kinds = [e.get('kind') for e in events if e.get('event') == 'token_pause']
    assert kinds == ['paused', 'declined'], kinds
    assert json.load(open(out['report_path']))['status'] == 'declined'
    assert not [t for t in rt.trees.values() if os.path.exists(t)]      # the run's worktrees are gone
    assert 'TOKEN PAUSE DECLINED' in rr._summary(out)


def test_res36_token_pause_approve_resumes_the_same_run():
    proc = Proc()
    rt = runtime(proc, attempt_pause=1, pause_poll=0.02)
    scripted(proc)
    th = _answer_when_paused(rt.state, [('approve', 10 ** 9), ('approve',)])
    out = rr.drive(rt, 'change both files', test_cmd='test -f a.txt')
    th.join(5)
    assert out['status'] == 'done' and [s['status'] for s in out['slices']] == ['done', 'done'], out['status']
    assert json.load(open(os.path.join(out['dir'], 'pause.json')))['status'] == 'approved'
    assert rt.pause_gate.limit(out['slices'][0]['id']) == 10 ** 9


def test_res36_token_pause_no_answer_is_a_decline_and_the_cli_checks_the_state():
    rt = runtime(Proc(), attempt_pause=1, pause_poll=0.02, pause_wait=0.2)
    rt.evidence_dir = os.path.join(rt.state, 'runs', 'r-1')
    ans = rt.ask_pause({'slice': 's1', 'attempt': 1, 'tokens': 5, 'threshold': 1, 'phase': 'x', 'model': 'neon'})
    assert ans['decision'] == 'decline' and 'no answer' in ans['why']
    assert 'not paused (pause.json status declined)' in rr.pause_answer(rt.state, 'r-1', 'approve')
    assert 'no pause.json' in rr.pause_answer(rt.state, 'nope', 'approve')
    text = rr.pause_prompt(json.load(open(os.path.join(rt.evidence_dir, 'pause.json'))))
    assert 'PAUSED run r-1: slice s1 attempt 1 (neon' in text and '5 tokens, the pause is at 1' in text


def test_a_cap_pause_goes_on_when_another_run_raised_the_shared_cap():
    # bug 20261204-043458 (owner: keep the cap shared): two parallel runs paused on the same 302,951
    # shared total; the owner's approve of one raises the shared cap, so the other goes on with no second ask
    rt = runtime(Proc(), attempt_pause=1, pause_poll=0.02, pause_wait=0.3)
    rt.evidence_dir = os.path.join(rt.state, 'runs', 'r-2')
    shared = os.path.join(rt.state, 'claude_runs.json')
    info = {'slice': 's7', 'attempt': 1, 'tokens': 302951, 'threshold': 300000, 'cap_stop': True,
            'used': 33295, 'others': 269656, 'phase': 'x', 'model': 'opus'}
    route.claude_cap_raise(shared, 600000, 'r-1')
    ans = rt.ask_pause(dict(info))
    assert ans['decision'] == 'approve' and ans['threshold'] == 600000 and 'another run' in ans['why'], ans
    route.claude_cap_raise(shared, 200000, 'r-1')          # a raise never lowers the shared cap
    assert route.claude_cap_raised(shared) == 600000
    os.remove(os.path.join(rt.state, 'claude_cap.json'))   # no raise: an ordinary token pause still waits
    assert rt.ask_pause(dict(info))['decision'] == 'decline'
    assert rt.ask_pause(dict(info, cap_stop=False, tokens=5, threshold=1))['decision'] == 'decline'
    rec = json.load(open(os.path.join(rt.state, 'claude_cap.json'))) if os.path.exists(
        os.path.join(rt.state, 'claude_cap.json')) else None
    assert rec is None
    route.claude_cap_raise(shared, 600000, 'r-1')
    with open(os.path.join(rt.state, 'claude_cap.json')) as fh:
        rec = json.load(fh)
    rec['pids'] = [2 ** 22 + 12345]                         # every run of that raise ended: it no longer holds
    with open(os.path.join(rt.state, 'claude_cap.json'), 'w') as fh:
        json.dump(rec, fh)
    assert route.claude_cap_raised(shared) is None
    text = rr.pause_prompt(dict(info, run='r-2', wait_s=60))
    assert 'shared Claude cap' in text and 'this run 33,295, other runs 269,656' in text, text


def test_res36_attempt_pause_setting_env_config_and_off():
    assert rr.attempt_pause_setting({}, {}) == route.ATTEMPT_TOKEN_PAUSE
    assert rr.attempt_pause_setting({'attempt_token_pause': 500000}, {}) == 500000
    assert rr.attempt_pause_setting({'attempt_token_pause': 500000}, {'HX_ATTEMPT_TOKEN_PAUSE': '200000'}) == 200000
    assert rr.attempt_pause_setting({}, {'HX_ATTEMPT_TOKEN_PAUSE': '0'}) is None
    assert rr.attempt_pause_setting({'attempt_token_pause': 0}, {}) is None
    assert rr.attempt_pause_setting({}, {'HX_ATTEMPT_TOKEN_PAUSE': 'junk'}) == route.ATTEMPT_TOKEN_PAUSE
    assert runtime(Proc()).engine().pause_gate is None              # off unless set (the real runtime sets it)
    assert runtime(Proc(), attempt_pause=7).engine().pause_gate.limit('s') == 7


def test_res36_in_call_pause_freezes_the_worker_and_resumes_or_kills_it():
    script = 'import time\nfor i in range(6):\n    print(i, flush=True)\n    time.sleep(0.1)\nprint("end")\n'
    states = []

    def over(fo):
        fo.flush()
        fo.seek(0)
        return {'pause': {'slice': 's1'}} if '2' in fo.read() and not states else None

    def approve(info):
        pid = proc_pid[0]
        time.sleep(0.4)
        states.append(open('/proc/%d/stat' % pid).read().split()[2])     # T: stopped while the owner decides
        return 10 ** 9
    proc_pid = []
    real_popen = subprocess.Popen

    def spy(*a, **k):
        p = real_popen(*a, **k)
        proc_pid.append(p.pid)
        return p
    subprocess.Popen = spy
    try:
        code, out, err = rr._run_watched([sys.executable, '-c', script], None, 30, 0.3, None, over=over,
                                         pause=approve)
    finally:
        subprocess.Popen = real_popen
    assert code == 0 and out.split()[-1] == 'end' and states == ['T'], (code, out, states)   # 0.4 s held, idle 0.3

    def decline(info):
        raise route.PauseDeclined(dict(info, tokens=9, threshold=1))
    states.clear()
    t0 = time.time()
    try:
        rr._run_watched([sys.executable, '-c', script.replace('range(6)', 'range(100)')], None, 30, None, None,
                        over=lambda fo: {'pause': {'slice': 's1'}}, pause=decline)
        raise AssertionError('no PauseDeclined')
    except route.PauseDeclined as stop:
        assert stop.info['slice'] == 's1' and time.time() - t0 < 5
    over2 = rr._make_claude_over({'agent': 'worker', 'claude_pause_left': 100,
                                  'claude_pause_info': {'slice': 's1', 'attempt': 2}}, 'claude-opus-5-5')
    with tempfile.TemporaryFile('w+') as fo:
        fo.write(json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 90,
                                                                                     'output_tokens': 5}}}) + '\n')
        fo.flush()
        assert over2(fo) is None
        fo.write(json.dumps({'type': 'assistant', 'message': {'id': 'm2', 'usage': {'input_tokens': 10,
                                                                                     'output_tokens': 0}}}) + '\n')
        fo.flush()
        asked = over2(fo)
        assert asked['pause']['slice'] == 's1' and asked['pause']['attempt'] == 2 and asked['pause']['tokens'] >= 100
        over2._state['pause_left'] = 10 ** 6
        assert over2(fo) is None


def test_in_call_run_cap_pauses_when_the_token_pause_is_on():
    # bug 20261202-064431: the in-call cap raised BudgetStop before the equal token pause could ask
    line = json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 90, 'output_tokens': 0}}})
    payload = {'agent': 'worker', 'claude_cap': 100, 'claude_base': 20, 'claude_pause_left': 100,
               'claude_pause_info': {'slice': 's2', 'attempt': 2}}
    over = rr._make_claude_over(payload, 'claude-opus-5-5')
    with tempfile.TemporaryFile('w+') as fo:
        fo.write(line + '\n')
        fo.flush()
        asked = over(fo)['pause']
        assert asked['cap_stop'] and asked['slice'] == 's2' and asked['used'] == 110 and asked['cap'] == 100
        over._state.update({'cap': 1000})                     # approved: the new run cap
        assert over(fo) is None
    over = rr._make_claude_over(dict(payload, claude_pause_left=None), 'claude-opus-5-5')
    with tempfile.TemporaryFile('w+') as fo:
        fo.write(line + '\n')
        fo.flush()
        try:
            over(fo)
            raise AssertionError('no BudgetStop')
        except route.BudgetStop as stop:                       # no pause: the cap stops as before
            assert stop.info['in_call'] and stop.info['used'] == 110
    run = rr.Runtime.__new__(rr.Runtime)
    gate = route.PauseGate(10 ** 6, ask=lambda info: {'decision': 'approve', 'threshold': 5000})
    seen = []
    gate.cap_hook = seen.append
    run.pause_gate = gate
    assert run._pause_in_call(dict(asked)) == {'cap': 5000} and seen == [5000]
    gate._ask = lambda info: {'decision': 'decline'}
    try:
        run._pause_in_call(dict(asked))
        raise AssertionError('no BudgetStop')
    except route.BudgetStop as stop:
        assert stop.info['in_call'] and stop.info['cap'] == 100
    assert 'shared Claude cap' in rr.pause_prompt(dict(gate.asked[0], run='r', wait_s=60))


def _turn_line(mid, tools=('Read',), tokens=10):
    content = [{'type': 'text', 'text': 'x'}] + [{'type': 'tool_use', 'id': 't%d' % i, 'name': name, 'input': {}}
                                                 for i, name in enumerate(tools)]
    return json.dumps({'type': 'assistant', 'message': {'id': mid, 'content': content,
                                                        'usage': {'input_tokens': tokens, 'output_tokens': 0}}})


def _no_edit_stream(ids, extra=()):
    fo = tempfile.TemporaryFile('w+')
    for i in range(ids):
        fo.write(_turn_line('m%d' % i) + '\n')
    for line in extra:
        fo.write(line + '\n')
    fo.flush()
    return fo


def test_stream_turns_and_edits_counted():
    lines = [
        '', 'not json',
        json.dumps({'type': 'system', 'subtype': 'init'}),
        json.dumps({'type': 'user', 'message': {'id': 'u1', 'content': [
            {'type': 'tool_use', 'name': 'Edit'}]}}),
        _turn_line('a1', ('Read',)),
        _turn_line('a1', ('Edit',)),
        _turn_line('a2', ('Write', 'Grep')),
        _turn_line('a3', ('MultiEdit', 'NotebookEdit', 'Bash', 'Read')),
        json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Edit'}]}}),
    ]
    state = {'turn_ids': set(), 'edits': 0}
    rr._claude_stream_turns_edits(lines, state)
    assert state['turn_ids'] == {'a1', 'a2', 'a3'}, state
    assert state['edits'] == 5, state     # Bash counts (moves and removals only)
    state2 = {'turn_ids': set(), 'edits': 0}
    rr._claude_stream_turns_edits([_turn_line('r%d' % i, ('Read', 'Glob')) for i in range(3)], state2)
    assert len(state2['turn_ids']) == 3 and state2['edits'] == 0, state2


def test_no_edit_over_stops_at_limit():
    over = rr._make_no_edit_over(12, lambda: False)
    with _no_edit_stream(11) as fo:
        assert not over(fo)
        assert not over(fo)
    over = rr._make_no_edit_over(12, lambda: False)
    with _no_edit_stream(12) as fo:
        try:
            over(fo)
            raise AssertionError('no NoEditStop')
        except rr.NoEditStop as stop:
            assert stop.info['turns'] == 12 and stop.info['limit'] == 12, stop.info
            assert stop.info['claude_tokens'] == 120, stop.info


def test_no_edit_limit_grows_with_files_read():
    # bug 20261202-070751: a worker read 2,000+ lines the contract did not name and was stopped at 15
    d = tempfile.mkdtemp()
    with open(os.path.join(d, 'big.py'), 'w') as f:
        f.write('x = 1\n' * 1400)          # 4 extra turns at 350 lines per turn
    with open(os.path.join(d, 'named.py'), 'w') as f:
        f.write('y = 1\n' * 1400)          # already counted by _no_edit_limit: no extra
    read = lambda mid, path: json.dumps({'type': 'assistant', 'message': {'id': mid, 'content': [  # noqa: E731
        {'type': 'tool_use', 'id': 'r', 'name': 'Read', 'input': {'file_path': path}}]}})
    lines = [read('m0', os.path.join(d, 'big.py')), read('m1', 'named.py'), read('m2', '/etc/hostname')]
    lines += [_turn_line('m%d' % i) for i in range(3, 15)]
    over = rr._make_no_edit_over(15, lambda: False, read_turns=rr._read_turns_fn(d, {'named.py'}))
    with _no_edit_stream(0, lines) as fo:
        assert not over(fo)                 # 15 turns, limit 15 + 4 = 19
    more = [_turn_line('n%d' % i) for i in range(4)]
    over = rr._make_no_edit_over(15, lambda: False, read_turns=rr._read_turns_fn(d, {'named.py'}))
    with _no_edit_stream(0, lines + more) as fo:
        try:
            over(fo)
            raise AssertionError('no NoEditStop')
        except rr.NoEditStop as stop:
            assert stop.info['limit'] == 19 and stop.info['turns'] == 19, stop.info


def test_no_edit_stop_ignores_edits_outside_the_worktree():
    # bug 20261202-074747: Write/Edit of the cache notes.md kept the no-edit stop quiet for 25 turns
    wt = tempfile.mkdtemp()
    cache = os.path.join(tempfile.mkdtemp(), 'cache', 's2', 'notes.md')
    edit = lambda mid, name, path: json.dumps({'type': 'assistant', 'message': {'id': mid, 'content': [  # noqa: E731
        {'type': 'tool_use', 'id': 'e', 'name': name, 'input': {'file_path': path}}]}})
    lines = [edit('c1', 'Write', cache), edit('c2', 'Edit', cache)] + [_turn_line('m%d' % i) for i in range(10)]
    over = rr._make_no_edit_over(12, lambda: False, root=wt)
    with _no_edit_stream(0, lines) as fo:
        try:
            over(fo)
            raise AssertionError('no NoEditStop')
        except rr.NoEditStop as stop:
            assert stop.info['turns'] == 12, stop.info
    over = rr._make_no_edit_over(12, lambda: False, root=wt)
    with _no_edit_stream(0, lines + [edit('s1', 'Edit', 'src/a.py')]) as fo:
        assert not over(fo)                 # a relative path resolves inside the worktree: a source edit
    over = rr._make_no_edit_over(12, lambda: False)
    with _no_edit_stream(0, lines) as fo:
        assert not over(fo)                 # no root: every edit counts (old behaviour)


def test_no_edit_over_quiet_after_edit_or_tree_change():
    over = rr._make_no_edit_over(12, lambda: False)
    with _no_edit_stream(14, extra=[_turn_line('w1', ('Write',))]) as fo:
        assert not over(fo)
        assert not over(fo)
    asked = []

    def changed():
        asked.append(1)
        return True
    over = rr._make_no_edit_over(12, changed)
    with _no_edit_stream(13) as fo:
        assert not over(fo)
        assert asked, 'tree_changed was not asked'
    over = rr._make_no_edit_over(12, lambda: False)
    with _no_edit_stream(12) as fo:
        assert not over(fo, final=True)


def test_no_edit_turns_config_zero_is_off():
    assert rr.NO_EDIT_TURNS == 12
    assert runtime().no_edit_turns == rr.NO_EDIT_TURNS == 12
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, 'config.json'), 'w') as f:
            json.dump({'route': {'no_edit_turns': 0}}, f)
        with mock.patch.object(rr, 'HERE', tmp):
            rt_off = rr._real_runtime(root=tmp)
        assert rt_off.no_edit_turns == 0
        with open(os.path.join(tmp, 'config.json'), 'w') as f:
            json.dump({'route': {}}, f)
        with mock.patch.object(rr, 'HERE', tmp):
            assert rr._real_runtime(root=tmp).no_edit_turns == rr.NO_EDIT_TURNS
        built = []
        sentinel = object()
        with mock.patch.object(rr, '_make_no_edit_over', lambda *a, **kw: built.append((a, kw)) or 'watch'):
            assert rr._no_edit_watch(None, rt_off.no_edit_turns, A, True, tmp) is None
            assert rr._no_edit_watch(sentinel, rt_off.no_edit_turns, A, True, tmp) is sentinel
            assert built == []
            assert rr._no_edit_watch(None, 12, O, True, tmp) is None
            assert rr._no_edit_watch(None, 12, A, False, tmp) is None
            assert built == []
            assert rr._no_edit_watch(sentinel, 12, A, True, tmp) == 'watch'
            assert len(built) == 1 and built[0][0][0] == 12 and built[0][1]['inner'] is sentinel


def test_no_edit_limit_scales_with_slice_files():
    # bug 1.0.273: a slice owning a 1082-line file plus named files gets more read turns, capped below
    # WORKER_MAX_TURNS (which stays 25); base 0 stays off; a missing, outside or huge file is not counted
    assert rr.WORKER_MAX_TURNS == 25
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, 'cli'))
        with open(os.path.join(tmp, 'rooms.py'), 'w') as f:
            f.write('x\n' * 1082)
        with open(os.path.join(tmp, 'cli', 'mobcrypto.py'), 'w') as f:
            f.write('y\n' * 300)
        with open(os.path.join(tmp, 'small.py'), 'w') as f:
            f.write('z\n' * 40)
        contract = {'id': 's1', 'files_owned': ['rooms.py', 'new_file.py', '../etc/passwd'],
                    'goal': 'call cli/mobcrypto.py from rooms.py', 'acceptance': ['see /etc/hosts']}
        limit, lines, files = rr._no_edit_limit(12, contract, tmp)
        assert files == ['cli/mobcrypto.py', 'rooms.py'] and lines == 1382
        assert limit == 12 + 4
        assert rr._no_edit_limit(12, {'files_owned': ['small.py']}, tmp)[0] == 13
        assert rr._no_edit_limit(12, {'files_owned': []}, tmp)[0] == 12
        assert rr._no_edit_limit(12, None, tmp)[0] == 12
        assert rr._no_edit_limit(0, contract, tmp)[0] == 0
        with open(os.path.join(tmp, 'big.py'), 'w') as f:
            f.write('b\n' * 20000)
        assert rr._no_edit_limit(12, {'files_owned': ['big.py']}, tmp)[0] == rr.WORKER_MAX_TURNS - 3
        assert rr._no_edit_limit(24, {'files_owned': ['big.py']}, tmp)[0] == 24
        with mock.patch.object(rr, 'NO_EDIT_FILE_MAX_BYTES', 10):
            assert rr._no_edit_limit(12, {'files_owned': ['big.py']}, tmp)[0] == 12


def _tool_turn(mid, calls, usage=None):
    content = [{'type': 'tool_use', 'id': tid, 'name': name, 'input': args} for tid, name, args in calls]
    return json.dumps({'type': 'assistant', 'message': {'id': mid, 'content': content, 'usage': usage or {
        'input_tokens': 5, 'cache_creation_input_tokens': 100, 'cache_read_input_tokens': 1000, 'output_tokens': 20}}})


def _tool_error(tid, text):
    return json.dumps({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': tid, 'is_error': True, 'content': [{'type': 'text', 'text': text}]}]}})


def test_failed_claude_worker_log_names_its_tool_calls():
    # bug 1.0.272: a no_edit stop or a turn cap left no record of what the turns did
    stream = '\n'.join([
        json.dumps({'type': 'system', 'subtype': 'init'}),
        _tool_turn('m1', [('t1', 'Read', {'file_path': 'acme/rooms.py', 'offset': 1})]),
        _tool_turn('m1', [('t1', 'Read', {'file_path': 'acme/rooms.py', 'offset': 1})]),
        _tool_turn('m2', [('t2', 'Grep', {'pattern': 'def join_room'}),
                          ('t3', 'Edit', {'file_path': 'acme/rooms.py', 'old_string': 'x' * 500})]),
        _tool_error('t3', 'String to replace not found in file.'),
        _tool_turn('m3', [('t4', 'Bash', {'command': 'python3 -m pytest ' + 'y' * 400})]),
    ])
    trace = rr._claude_stream_trace(stream)
    assert trace.startswith('tool calls (3 turns):\n'), trace
    assert 'turn 1: Read acme/rooms.py' in trace and trace.count('Read') == 1, trace
    assert 'turn 2: Grep def join_room' in trace, trace
    assert "turn 2: Edit acme/rooms.py old='xxx" in trace and '(error: String to replace not found' in trace
    assert max(len(line) for line in trace.splitlines()) < 400, trace
    assert rr._claude_stream_trace('not json\n' + _turn_line('a1', ())) == ''
    capped = rr._claude_stream_trace('\n'.join(_tool_turn('c%d' % i, [('k%d' % i, 'Read', {'path': 'f'})])
                                               for i in range(5)), cap=3)
    assert capped.count('Read') == 3 and '... 2 more tool calls' in capped, capped
    split = rr._claude_stream_split(stream)
    assert split == {'fresh': 315, 'cached': 3000, 'out': 60}, split
    # the no_edit stop reaches the engine as a ProviderError carrying the trace and a split that is not 0/0/0
    rt = runtime()

    def stopped(cmd, stdin, env, cwd, timeout):
        raise rr.NoEditStop({'turns': 12, 'limit': 12, 'claude_tokens': 3375, 'trace': trace, 'split': split})
    rt.run = stopped
    try:
        rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
        raise AssertionError('no ProviderError')
    except rr.ProviderError as err:
        assert err.kind == 'no_edit' and err.info['trace'] == trace and err.info['split'] == split, err.info
        assert err.tokens_in == 3315 and err.tokens_out == 60
    # a turn cap answer keeps the tool calls beside its stop line
    capped_out = stream + '\n' + json.dumps({'type': 'result', 'subtype': 'error_max_turns', 'num_turns': 26,
                                             'usage': {'input_tokens': 5, 'output_tokens': 60}})
    rt.run = lambda cmd, stdin, env, cwd, timeout: (0, capped_out, '')
    result = rt.client(A, 'claude-opus-5-5', 'high', {'agent': 'worker', 'contract': sl()})
    assert result['text'].startswith('stopped: turn cap reached.') and result.get('trace') == trace, result
    log = route._worker_log(result['text'], result['trace'])
    assert log.startswith('stopped: turn cap reached.') and 'turn 2: Grep def join_room' in log, log
    assert route._worker_log('done', None) == 'done' and route._worker_log('', 'tool calls') == 'tool calls'


def test_judge_prompt_asks_for_contract_quote():
    j = rr.INSTRUCTIONS['judge']
    assert '"quote"' in j and 'copied verbatim' in j, j
    assert 'quote is not in the contract, the invariants or the non_goals does not count' in j, j
    assert 'fail a diff that breaks an invariant or does a non_goal' in j, j
    assert '{"defect":string,"where":string,"to_pass":string,"quote":string}' in j, j


def test_plan_slice_run_uses_the_slice_test_command_when_no_test_flag():
    d = tempfile.mkdtemp()
    p = os.path.join(d, 'plan.json')
    json.dump({'slices': [{'id': 's1', 'test_command': ' make t1 '}, {'id': 's2'}]}, open(p, 'w'))
    assert rr.slice_test_cmd(None, rr._preset(p, 's1')) == 'make t1'
    assert rr.slice_test_cmd('pytest -q', rr._preset(p, 's1')) == 'pytest -q'   # --test wins
    assert rr.slice_test_cmd(None, rr._preset(p, 's2')) is None
    assert rr.slice_test_cmd(None, rr._preset(p)) is None                        # whole plan: unchanged
    assert rr.slice_test_cmd(None, None) is None


def test_worker_prompt_ends_with_acceptance_file_line_list():
    w = rr.INSTRUCTIONS['worker']
    assert 'one entry per acceptance item and per contract-named test' in w, w
    assert 'where = file:line' in w, w
    assert 'contract-named test missing from the diff is refused before any review' in w, w
    assert w.rstrip().endswith('"checklist":[{"line":string,"where":"file:line"}]}'), w


def test_planner_and_brief_prompts_cap_tests_at_five():
    p = rr.INSTRUCTIONS['planner']
    b = rr.INSTRUCTIONS['brief_check']
    assert 'at most 5 tests' in p and 'exact function name' in p, p
    assert 'tests-only slice' in p and 'new test file' in p and 'depends_on' in p, p
    assert 'more than 5 tests' in b and 'tests-only slice' in b and 'depends_on' in b, b


def test_default_balance_lower_week_use_and_pause():
    import provider_week
    import spend_guard
    with tempfile.TemporaryDirectory() as tmp:
        plan_path = os.path.join(tmp, 'gemini', 'plan.tsv')
        codex_home = os.path.join(tmp, 'codex')
        session_file = os.path.join(codex_home, 'sessions', '2026', '12', '01', 'rollout.jsonl')
        env = {'HARNESS_GEMINI_PLAN_CACHE': plan_path, 'CODEX_HOME': codex_home, 'HARNESS_QUOTA_DIR': tmp}
        with mock.patch.dict(os.environ, env), mock.patch.object(spend_guard, '_default', spend_guard.Guard(tmp)):
            missing = rr.default_balance()
            assert missing == {'first': 'neon', 'neon_paused': False, 'neon': None, 'sol': None}, missing

            os.makedirs(os.path.dirname(plan_path), exist_ok=True)
            os.makedirs(os.path.dirname(session_file), exist_ok=True)
            with open(plan_path, 'w', encoding='utf-8') as fh:
                fh.write('Gemini Pro\tWeekly limit\t40%\tMon\n')
            with open(session_file, 'w', encoding='utf-8') as fh:
                fh.write(json.dumps({
                    'timestamp': time.time(),
                    'payload': {'rate_limits': {
                        'primary': {'used_percent': 80, 'window_minutes': 300},
                        'secondary': {'used_percent': 25, 'window_minutes': 10080},
                    }},
                }) + '\n')
            sol_lower = rr.default_balance()
            assert sol_lower == {'first': 'sol', 'neon_paused': False, 'neon': 60.0, 'sol': 25.0}, sol_lower

            with open(plan_path, 'w', encoding='utf-8') as fh:
                fh.write('Gemini Pro\tWeekly limit\t85%\tMon\n')
            neon_lower = rr.default_balance()
            assert neon_lower == {'first': 'neon', 'neon_paused': False, 'neon': 15.0, 'sol': 25.0}, neon_lower

            with open(plan_path, 'w', encoding='utf-8') as fh:
                fh.write('Gemini Pro\tWeekly limit\t5%\tMon\n')
            paused = rr.default_balance()
            assert paused == {'first': 'sol', 'neon_paused': True, 'neon': 95.0, 'sol': 25.0}, paused

            with mock.patch.object(provider_week, 'gemini_week', side_effect=RuntimeError('boom')):
                err = rr.default_balance()
                assert err == {'first': 'neon', 'neon_paused': False}, err


def test_engine_receives_balance():
    assert inspect.signature(rr.Runtime.__init__).parameters['balance'].default is rr.default_balance
    with tempfile.TemporaryDirectory() as tmp:
        assert rr.Runtime(state=tmp).balance is rr.default_balance
    bal = lambda: {'first': 'sol', 'neon_paused': False}  # noqa: E731
    rt = runtime(balance=bal)
    assert rt.balance is bal
    seen = {}
    orig_engine = route.Engine

    def spy_engine(*args, **kwargs):
        seen.update(kwargs)
        return orig_engine(*args, **kwargs)
    route.Engine = spy_engine
    try:
        eng = rt.engine()
    finally:
        route.Engine = orig_engine
    assert seen.get('balance') is bal, seen
    assert eng.balance is bal


def _health_rt(saved):
    rt = runtime()
    os.makedirs(rt.state, exist_ok=True)
    json.dump(saved, open(rt.health_path, 'w'))
    return rt


def test_stale_disk_mark_is_probed_and_not_resaved():
    now = time.time()
    rt = _health_rt({'exhausted': {O: now + 86400}, 'exhausted_at': {O: now - 7200}, 'saved': now - 7200})
    assert rt.engine().health.up(O) is True
    rt.save_health()
    data = json.load(open(rt.health_path))
    assert O not in data['exhausted'] and O not in data['exhausted_at'], data


def test_fresh_disk_mark_still_blocks():
    import contextlib
    import io
    now = time.time()
    rt = _health_rt({'exhausted': {O: now + 86400}, 'exhausted_at': {O: now - 600}, 'saved': now - 600})
    assert rt.engine().health.up(O) is False
    buf = io.StringIO()
    with mock.patch.object(rr, '_real_runtime', lambda root=None: rt), contextlib.redirect_stdout(buf):
        assert rr.main(['status']) == 0
    line = next(ln for ln in buf.getvalue().splitlines() if ln.startswith(O + ' '))
    assert ', probed again from ' in line, line


def test_legacy_file_without_exhausted_at_uses_saved():
    now = time.time()
    rt = _health_rt({'exhausted': {O: now + 86400}, 'saved': now - 7200})
    assert rt.engine().health.up(O) is True


def test_reset_openai_clears_mark_and_queue_limit():
    import contextlib
    import io
    now = time.time()
    with tempfile.TemporaryDirectory(prefix='route_reset_') as tmp:
        hpath = os.path.join(tmp, 'state', 'route', 'health.json')
        qpath = os.path.join(tmp, 'state', 'codex', 'queue.json')
        os.makedirs(os.path.dirname(hpath))
        os.makedirs(os.path.dirname(qpath))
        json.dump({'exhausted': {O: now + 3600, A: now + 3600}, 'exhausted_at': {O: now - 60, A: now - 60},
                   'saved': now - 60}, open(hpath, 'w'))
        json.dump({'limit': {'at': now - 60, 'until': now + 3600}, 'tasks': {'t1': {'id': 'cx-7'}}}, open(qpath, 'w'))
        orig_here = rr.HERE
        try:
            rr.HERE = tmp
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = rr.main(['reset', 'openai'])
            assert rc == 0, (rc, buf.getvalue())
            assert buf.getvalue().strip() == 'route: openai marked up; the next call probes it', buf.getvalue()
            data = json.load(open(hpath))
            assert O not in data['exhausted'] and O not in data['exhausted_at'], data
            assert A in data['exhausted'] and A in data['exhausted_at'], data
            queue = json.load(open(qpath))
            assert queue['limit'] is None and queue['tasks'] == {'t1': {'id': 'cx-7'}}, queue
            with contextlib.redirect_stdout(io.StringIO()):
                assert rr.main(['reset']) == 2
                assert rr.main(['reset', 'bogus']) == 2
        finally:
            rr.HERE = orig_here


def test_default_codex_limit_stale_is_none():
    now = time.time()
    with tempfile.TemporaryDirectory(prefix='route_codex_limit_') as tmp:
        qpath = os.path.join(tmp, 'state', 'codex', 'queue.json')
        os.makedirs(os.path.dirname(qpath))
        orig_here = rr.HERE
        try:
            rr.HERE = tmp
            json.dump({'limit': {'at': now - 7200, 'until': now + 3600}}, open(qpath, 'w'))
            assert rr.default_codex_limit() is None
            json.dump({'limit': {'at': now - 600, 'until': now + 3600}}, open(qpath, 'w'))
            assert rr.default_codex_limit() == now + 3600
        finally:
            rr.HERE = orig_here


def test_negated_grep_hits_lists_every_hit_and_the_lines_the_goal_changes():
    # bug 20261203-011227: the free brief check invented a README hit the goal does not remove
    root = repo()
    open(os.path.join(root, 'README.md'), 'w').write('# x\n' * 78 + '- login, upgrade, and keygen\n')
    open(os.path.join(root, 'src', 'm.py'), 'w').write('x = 1\ny = "upgrade"\n')
    sh(root, 'git', 'add', '-A')
    sh(root, 'git', 'commit', '-q', '-m', 'r')
    item = {'goal': 'README.md line 79: drop upgrade. src/m.py: delete y (line 2).',
            'acceptance': ['pytest -q', '! git grep -Ii -e password -e upgrade -- src README.md']}
    got = rr.negated_grep_hits(root, item)
    assert len(got) == 1 and got[0]['patterns'] == ['password', 'upgrade'], got
    assert got[0]['paths'] == ['src', 'README.md'], got
    assert [(h['path'], h['line'], h['goal_changes_it']) for h in got[0]['hits']] == [
        ('README.md', 79, True), ('src/m.py', 2, True)], got
    item['goal'] = 'README.md line 79: drop upgrade.'
    hits = rr.negated_grep_hits(root, item)[0]['hits']
    assert [h['goal_changes_it'] for h in hits] == [True, False], hits
    assert rr.negated_grep_hits(root, {'acceptance': ['! git grep x | wc -l']}) == []


def test_summary_names_the_table_cell_and_each_worker_attempt():
    rep = {'calls': [{'agent': 'worker', 'model': 'opus'}, {'agent': 'worker', 'model': 'opus'}],
           'substitutions': [{'agent': 'worker', 'from': 'neon', 'to': 'sol', 'cell': 2, 'first': 'opus',
                              'reason': 'provider_off', 'wrote': False}],
           'worker_runs': [{'slice': 's1', 'attempt': 1, 'model': 'opus', 'why': 'table cell 1'},
                           {'slice': 's1', 'attempt': 2, 'model': 'opus',
                            'why': 'same-model retry: attempt 1 stopped at the turn cap'}]}
    lines = rr.substitution_lines(rep)
    joined = '\n'.join(lines)
    assert 'substitution: worker table cell 2 neon -> sol (provider_off); cell 1 stays opus; sol did not write' \
        in joined, joined
    assert 'worker attempts: s1#1 opus (table cell 1), s1#2 opus (same-model retry: attempt 1 stopped at the turn cap)' \
        in joined, joined


def test_token_pause_wakes_the_conductor_pane_and_only_with_a_pane_and_installed_guard():
    # 2026-12-03: a paused run kept its process alive, so the background waiter never ended
    import tempfile as _tf
    root = _tf.mkdtemp()
    rec = {'run': 'r1', 'slice': 's1'}
    old = {k: os.environ.get(k) for k in ('TMUX_PANE', 'HARNESS_NO_WAKE')}
    try:
        os.environ.pop('HARNESS_NO_WAKE', None)
        os.environ['TMUX_PANE'] = '%99'
        assert rr.wake_conductor(root, rec, '/x/pause.json') is False      # no installed ctx_guard.py
        hd = os.path.join(root, '.claude', 'harness')
        os.makedirs(hd)
        out = os.path.join(root, 'argv.json')
        with open(os.path.join(hd, 'ctx_guard.py'), 'w') as fh:
            fh.write('import json, sys\nargv = sys.argv[1:]\nargv.append(open(argv[2]).read())\n'
                     'json.dump(argv, open(%r, "w"))\n' % out)
        os.environ['TMUX_PANE'] = ''
        assert rr.wake_conductor(root, rec, '/x/pause.json') is False      # no pane
        os.environ['TMUX_PANE'] = '%99'
        assert rr.wake_conductor(root, rec, '/x/pause.json') is True
        for _ in range(100):
            if os.path.exists(out):
                break
            time.sleep(0.05)
        argv = json.load(open(out))
        assert argv[:2] == ['nudge', '%99'] and argv[3] == 'route pause r1' and argv[4] == '/x/pause.json', argv
        assert './hx route approve r1' in argv[5] and './hx route decline r1' in argv[5] and '/x/pause.json' in argv[5]
        os.environ['HARNESS_NO_WAKE'] = '1'
        assert rr.wake_conductor(root, rec, '/x/pause.json') is False
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_lock_diff_takes_the_diff_again_only_when_the_test_changed_lockfiles():
    # bug 20261203-053111-VoiceCloner: the test step regenerated Cargo.lock; the judge saw the diff without it
    import types
    d = tempfile.mkdtemp()
    run = lambda *a: subprocess.run(['git'] + list(a), cwd=d, capture_output=True, text=True, check=True).stdout
    run('init', '-q'); run('config', 'user.email', 't@t'); run('config', 'user.name', 't')
    for name in ('Cargo.toml', 'Cargo.lock'):
        open(os.path.join(d, name), 'w').write('a\n')
    run('add', '-A'); run('commit', '-qm', 'base')
    open(os.path.join(d, 'Cargo.toml'), 'w').write('a\nrtrb\n')
    run('add', '-A')
    rt = types.SimpleNamespace(trees={'s6': d}, git=lambda *a, cwd=None: run(*a), diff=lambda item: 'again')
    change = {'files': ['Cargo.toml']}
    assert rr.Runtime.lock_diff(rt, {'id': 's6'}, change) is None           # the test changed nothing
    open(os.path.join(d, 'Cargo.lock'), 'w').write('a\nrtrb 0.3\n')
    assert rr.Runtime.lock_diff(rt, {'id': 's6'}, change) == 'again'
    open(os.path.join(d, 'junk.o'), 'w').write('x')
    assert rr.Runtime.lock_diff(rt, {'id': 's6'}, change) is None           # not only lockfiles
    assert rr.Runtime.lock_diff(rt, {'id': 'none'}, change) is None


def test_lock_diff_takes_owned_outputs_the_test_step_generated():
    # bug 20261205-072154: the worker cannot run bake_shells.py; the test step does, and the owned
    # .hsp outputs it writes join the slice diff. An unowned file the test writes still leaves the diff as it was.
    import types
    d = tempfile.mkdtemp()
    run = lambda *a: subprocess.run(['git'] + list(a), cwd=d, capture_output=True, text=True, check=True).stdout
    run('init', '-q'); run('config', 'user.email', 't@t'); run('config', 'user.name', 't')
    open(os.path.join(d, 'README'), 'w').write('a\n')
    run('add', '-A'); run('commit', '-qm', 'base')
    os.makedirs(os.path.join(d, 'tools', 'parton')); os.makedirs(os.path.join(d, 'data'))
    open(os.path.join(d, 'tools', 'parton', 'bake_shells.py'), 'w').write('# gen\n')
    run('add', '-A')
    rt = types.SimpleNamespace(trees={'s1': d}, git=lambda *a, cwd=None: run(*a), diff=lambda item: 'again')
    item = {'id': 's1', 'files_owned': ['tools/parton/bake_shells.py', 'data/shell_a.hsp', 'data/*.hsp']}
    change = {'files': ['tools/parton/bake_shells.py']}
    open(os.path.join(d, 'data', 'shell_a.hsp'), 'wb').write(b'\x00\x01')
    open(os.path.join(d, 'data', 'shell_b.hsp'), 'wb').write(b'\x00\x02')
    assert rr.Runtime.lock_diff(rt, item, change) == 'again'
    open(os.path.join(d, 'junk.o'), 'w').write('x')
    assert rr.Runtime.lock_diff(rt, item, change) is None

def test_a_detached_run_wakes_the_conductor_with_route_done_and_a_watched_run_does_not():
    # Acme 2026-12-04 201939: a nohup run ended with no waiter armed and the session sat idle
    import tempfile as _tf
    from unittest import mock as _mock
    root = _tf.mkdtemp()
    hd = os.path.join(root, '.claude', 'harness')
    os.makedirs(hd)
    argv_out = os.path.join(root, 'argv.json')
    with open(os.path.join(hd, 'ctx_guard.py'), 'w') as fh:
        fh.write('import json, sys\nargv = sys.argv[1:]\nargv.append(open(argv[2]).read())\n'
                 'json.dump(argv, open(%r, "w"))\n' % argv_out)
    run_dir = os.path.join(root, 'runs', 'r7')
    out = {'run': 'r7', 'status': 'done', 'dir': run_dir, 'patch': run_dir + '/final.patch', 'applied': False,
           'slices': [{'slice_id': 's9f', 'status': 'done', 'review': 'pass'}]}
    text = rr.done_text(out)
    assert text.startswith('ROUTE DONE: run r7 done; slices: s9f done, review pass; patch %s/final.patch' % run_dir)
    assert 'summary.txt' in text and 'Next step' in text, text
    old = {k: os.environ.get(k) for k in ('TMUX_PANE', 'HARNESS_NO_WAKE', 'CLAUDECODE')}
    try:
        os.environ.pop('HARNESS_NO_WAKE', None)
        os.environ['TMUX_PANE'] = '%98'
        os.environ['CLAUDECODE'] = '1'
        with _mock.patch.object(rr, 'watched_by_claude', return_value=True):
            assert rr.wake_done(root, out, 'route r7: done') is False          # a tool call still holds it
        os.environ.pop('CLAUDECODE')
        with _mock.patch.object(rr, 'watched_by_claude', return_value=False):
            assert rr.wake_done(root, out, 'route r7: done') is False          # not started from a session
        os.environ['CLAUDECODE'] = '1'
        with _mock.patch.object(rr, 'watched_by_claude', return_value=False):
            assert rr.wake_done(root, out, 'route r7: done') is True
        for _ in range(100):
            if os.path.exists(argv_out):
                break
            time.sleep(0.05)
        argv = json.load(open(argv_out))
        assert argv[:2] == ['routedone', '%98'] and argv[3] == 'route done r7', argv
        assert abs(float(argv[4]) - time.time()) < 30 and argv[6] == text, argv
        assert argv[5] == os.path.join(run_dir, 'report.json'), argv     # 20261210-102912
        assert open(os.path.join(run_dir, 'summary.txt')).read() == 'route r7: done\n'
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert rr.watched_by_claude(1) is False


def test_a_second_run_with_the_same_test_or_request_as_a_live_run_is_refused():
    # bug 20261204-204547: two runs of slice s30 built in one test dir at once
    state = tempfile.mkdtemp()
    d = os.path.join(state, 'runs', '20261204-203503-2223247')
    os.makedirs(d)
    import hashlib
    with open(os.path.join(d, 'live.json'), 'w') as fh:
        json.dump({'pid': 2223247, 'test': 'tools/winbuild.sh -n cond_s30',
                   'request_sha1': hashlib.sha1(b'slice s30').hexdigest()}, fh)
    live = lambda pid: True
    assert rr.live_twin(state, 'tools/winbuild.sh -n cond_s30', 'other', alive=live) == ('20261204-203503-2223247', 2223247)
    assert rr.live_twin(state, None, 'slice s30', alive=live)
    assert rr.live_twin(state, 'tools/winbuild.sh -n cond_s31', 'other', alive=live) is None
    assert rr.live_twin(state, 'tools/winbuild.sh -n cond_s30', 'slice s30', alive=lambda pid: False) is None
    assert rr.live_twin(os.path.join(state, 'nothing'), 't', 'r') is None
    assert not rr._route_alive(os.getpid()) or 'route_run' in open('/proc/self/cmdline').read()


def test_worker_prompt_asks_for_a_cited_brief_defect_and_the_citation_is_checked_in_the_tree():
    # owner 2026-12-10 (TPR-Bench premise check): the line sits before the prompt's last instruction
    text = rr.prompt_for({'agent': 'worker', 'contract': {}})
    assert 'BRIEF DEFECT: "<that contract line, copied exactly>" refuted by <file:line>' in text, text
    assert text.index('BRIEF DEFECT') < text.index('End with one JSON'), text
    tree = tempfile.mkdtemp()
    os.makedirs(os.path.join(tree, 'src'))
    with open(os.path.join(tree, 'src', 'a.py'), 'w') as fh:
        fh.write('x = 1\ny = 2\n')
    rt = type('R', (), {'trees': {'s1': tree}})()
    item = {'id': 's1'}
    assert rr.Runtime.cite_line(rt, item, 'src/a.py', 2)
    assert not rr.Runtime.cite_line(rt, item, 'src/a.py', 3)
    assert not rr.Runtime.cite_line(rt, item, 'src/b.py', 1)
    assert not rr.Runtime.cite_line(rt, item, '../a.py', 1)
    assert not rr.Runtime.cite_line(rt, item, os.path.join(tree, 'src', 'a.py'), 1)
    assert not rr.Runtime.cite_line(rt, {'id': 's2'}, 'src/a.py', 1)


def test_classify_transient_503_reset_and_403_rule():
    model = route.MODELS['neon'][1]
    for text in (
        'HTTP 503',
        'HTTP/1.1 504',
        'status 502',
        'error 504',
        'code 503',
        '502 error',
        'service unavailable',
        'bad gateway',
        'gateway timeout',
        'ECONNRESET',
        'connection reset by peer',
        'ETIMEDOUT',
        'socket hang up',
        'deadline exceeded',
        'request timed out',
        '403 overloaded',
        'HTTP 403: rate limit',
    ):
        assert rr.classify(G, model, text).kind == 'transient', text
    for permanent in ('403', 'HTTP 403 Forbidden', '503', 'failed at line 503', '502 items', 'error in test 504'):
        err = rr.classify(G, model, permanent)
        assert err.kind != 'transient' and err.kind == 'other', (permanent, err.kind)


def test_classify_worker_kill_timeout_stays_other():
    assert rr.classify(A, route.MODELS['opus'][1], 'timeout after 600 s').kind == 'other'
    assert rr.classify(G, route.MODELS['neon'][1], 'timeout after 1800 s').kind == 'other'
    assert rr.classify(F, 'gemini-2.5-flash', 'Error 429: too many requests').kind == 'quota'
    assert rr.classify(F, 'gemini-2.5-flash', '429').kind == 'quota'


def test_run_args_check_flag_and_config():
    with tempfile.TemporaryDirectory(prefix='rr_check_') as tmp:
        def build_eng(argv, route_cfg):
            with open(os.path.join(tmp, 'config.json'), 'w') as fh:
                json.dump({'route': route_cfg}, fh)
            a = rr.run_args(argv)
            with mock.patch.object(rr, 'HERE', tmp), \
                    mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': os.path.join(tmp, 'state')}):
                rt = rr._real_runtime(root=tmp, check_cmd=a.get('check_cmd'))
            rt.which = BINS.get
            rt.codex_limit = lambda: None
            rt.free_key = lambda: 'K'
            rt.gemini_login = lambda: True
            rt.providers_off = lambda: {}
            rt.week_high = lambda: False
            rt.balance = lambda: {'first': 'neon', 'neon_paused': False}
            return a, rt.engine()

        a, eng = build_eng(['fix', '--check', 'ruff check'], {})
        assert a['check_cmd'] == 'ruff check' and eng.check_cmd == 'ruff check', (a, eng.check_cmd)
        a, eng = build_eng(['fix'], {'check_cmd': 'mypy .', 'retry_budget': 4})
        assert a.get('check_cmd') is None and eng.check_cmd == 'mypy .' and eng.retry_budget == 4
        a, eng = build_eng(['fix', '--check', 'ruff check'], {'check_cmd': 'mypy .'})
        assert eng.check_cmd == 'ruff check', eng.check_cmd
        a, eng = build_eng(['fix'], {})
        assert eng.check_cmd is None and eng.retry_budget == 6


def test_drive_writes_events_jsonl_start_to_done():
    root = repo()
    state = tempfile.mkdtemp(prefix='rr_events_')
    proc = Proc()
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt = runtime(proc, root=root, state=state)
    out = rr.drive(rt, 'fix a.txt')
    assert out['status'] == 'done', out
    ev_path = os.path.join(out['dir'], 'events.jsonl')
    assert os.path.isfile(ev_path), ev_path
    lines = [ln for ln in open(ev_path, encoding='utf-8').read().splitlines() if ln.strip()]
    assert len(lines) >= 2, lines
    recs = [json.loads(ln) for ln in lines]
    for rec in recs:
        assert isinstance(rec, dict) and rec.get('v') == 1 and isinstance(rec.get('seq'), int), rec
    assert [r['seq'] for r in recs] == list(range(1, len(recs) + 1)), recs
    assert recs[0]['type'] == 'start' and recs[-1]['type'] == 'done', recs
    rlog = _read_jsonl(rt.log_path)
    assert rlog[0]['event'] == 'run_start' and rlog[-1]['event'] == 'run_end', rlog


def test_steer_cli_and_clear_on_discard_and_finish():
    import contextlib
    import io
    import route_steer

    tmp = tempfile.mkdtemp(prefix='rr_steer_cli_')
    state = os.path.join(tmp, 'state', 'route')
    run_dir = os.path.join(state, 'runs', 'run-steer-1')
    os.makedirs(run_dir)
    buf = io.StringIO()
    with mock.patch.object(rr, 'HERE', tmp), contextlib.redirect_stdout(buf):
        rc = rr.main(['steer', 'run-steer-1', 'keep existing API'])
        rc_missing = rr.main(['steer', 'no-such-run', 'hi'])
    assert rc == 0 and rc_missing == 2, (rc, rc_missing, buf.getvalue())
    steer_file = os.path.join(run_dir, 'steer.jsonl')
    assert os.path.isfile(steer_file)
    assert 'keep existing API' in open(steer_file, encoding='utf-8').read()

    assert rr.discard(state, ['run-steer-1', '--defect', 'bad', '--where', 'a.py:1', '--to-pass', 'fix']) is None
    assert route_steer.take(run_dir) == [] and not os.path.exists(steer_file)

    root = repo()
    dstate = tempfile.mkdtemp(prefix='rr_steer_drive_')
    proc = Proc()
    scripted(proc)
    proc.replies['planner'] = plan_json(sl('s1', ['a.txt']))
    rt = runtime(proc, root=root, state=dstate)
    drun_dir = os.path.join(dstate, 'runs', rt.run_id)
    os.makedirs(drun_dir, exist_ok=True)
    ok, _ = route_steer.add(drun_dir, 'use small edit')
    assert ok
    orig_worker = proc.replies['worker']

    def worker_and_requeue(payload, cwd):
        route_steer.add(drun_dir, 'leftover pending steer')
        return orig_worker(payload, cwd)

    proc.replies['worker'] = worker_and_requeue
    out = rr.drive(rt, 'fix a.txt')
    assert out['status'] == 'done', out
    assert proc.of('worker')[0]['payload'].get('owner_steer') == ['use small edit'], proc.of('worker')[0]['payload']
    assert route_steer.take(out['dir']) == [] and not os.path.exists(os.path.join(out['dir'], 'steer.jsonl'))

    proc_err = Proc()

    def crash_router(payload, cwd):
        raise ValueError('boom')

    proc_err.replies['router'] = crash_router
    rt_err = runtime(proc_err, root=root, state=dstate)
    rt_err.run_id = rt.run_id + '-err'
    err_dir = os.path.join(dstate, 'runs', rt_err.run_id)
    os.makedirs(err_dir, exist_ok=True)
    ok, _ = route_steer.add(err_dir, 'pending before error')
    assert ok
    out_err = rr.drive(rt_err, 'fix a.txt')
    assert out_err['status'] == 'crashed', out_err
    assert route_steer.take(out_err['dir']) == [] and not os.path.exists(os.path.join(out_err['dir'], 'steer.jsonl'))


def _guard_says(root, tool, inp, cwd=None):
    import shlex
    cmd = rr.tree_guard(root)
    p = subprocess.run(cmd, shell=True, input=json.dumps({'tool_name': tool, 'tool_input': inp, 'cwd': cwd or root}),
                       capture_output=True, text=True)
    out = p.stdout.strip()
    return 'allow' if not out else json.loads(out)['hookSpecificOutput']['permissionDecision']


def test_a_claude_writer_may_move_and_delete_files_in_its_worktree_only():
    # bug 20261210-162648: the writer had Read/Glob/Write only, so a git mv / rm slice could never pass
    assert 'Bash' in rr.EDIT_TOOLS.split(',') and 'Bash' in rr._EDIT_TOOLS
    assert 'git mv' in rr.INSTRUCTIONS['worker'] and 'deletions and renames are part of the diff' in rr.INSTRUCTIONS['worker']
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, 'a'))
    for cmd in ('git mv a/x.txt b/x.txt', 'git rm -r -q a', 'rm -rf a', 'mv a/x.txt b/', 'mkdir -p b/c', 'rmdir a',
                'git mv vendor/* third_party/'):
        assert _guard_says(root, 'Bash', {'command': cmd}) == 'allow', cmd
    for cmd in ('rm -rf ..', 'rm -rf .', 'rm -rf /tmp/x', 'git mv a/x ../x', 'rm a; rm b', 'cat a.txt', 'git status',
                'git -C / rm x', 'rm $HOME/x', 'rm `pwd`', 'mv a > b', 'rm -rf .git', 'rm ~/x', 'python3 -c 1', '',
                'git commit -m x', 'rm -rf', 'mv a/x\nrm b'):
        assert _guard_says(root, 'Bash', {'command': cmd}) == 'deny', cmd
    assert _guard_says(root, 'Write', {'file_path': os.path.join(root, 'b.txt')}) == 'allow'
    assert _guard_says(root, 'Write', {'file_path': '/tmp/outside.txt'}) == 'deny'
    shutil.rmtree(root)


def test_a_claude_writer_may_copy_files_into_its_worktree_only():
    # bug 20261211-005206: no cp, so ~30 upstream files could not be vendored byte for byte
    assert 'cp SRC... DEST' in rr.INSTRUCTIONS['worker']
    root = tempfile.mkdtemp()
    src = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, 'a'))
    for cmd in ('cp %s/Include/x.h a/' % src, 'cp -r %s/Source a/src' % src, 'cp -a %s/Include/*.h %s/y.cpp a/' % (src, src),
                'cp a/x.txt a/y.txt', 'cp --preserve=mode %s/z a/z' % src, 'cp -rp %s a/vendor' % src):
        assert _guard_says(root, 'Bash', {'command': cmd}) == 'allow', cmd
    for cmd in ('cp a/x.txt /tmp/x', 'cp a/x.txt ..', 'cp %s/x' % src, 'cp %s/.env a/' % src, 'cp /home/u/.ssh/id a/',
                'cp -s %s/x a/x' % src, 'cp -l %s/x a/x' % src, 'cp -t a %s/x' % src, 'cp --link %s/x a/' % src,
                'cp %s/.git/config a/' % src, 'cp a/x .git/hooks/pre-commit', 'cp a/x .', 'cp %s/x a/; rm b' % src,
                'cp $HOME/x a/', 'cp ~/x a/'):
        assert _guard_says(root, 'Bash', {'command': cmd}) == 'deny', cmd
    shutil.rmtree(root)
    shutil.rmtree(src)


def test_a_rename_in_the_worktree_lists_both_paths_and_the_patch_carries_it():
    rt = runtime(Proc())
    root = rt.root
    rt.head = sh(root, 'git', 'rev-parse', 'HEAD').strip()
    tree = rt._fresh_tree('s1')
    try:
        os.makedirs(os.path.join(tree, 'lib'))
        sh(tree, 'git', 'mv', 'src/m.py', 'lib/m.py')
        sh(tree, 'git', 'rm', '-q', 'a.txt')
        change = rt.diff({'id': 's1'})
        assert sorted(change['files']) == ['a.txt', 'lib/m.py', 'src/m.py'], change['files']
        assert 'rename from src/m.py' in change['text'] and 'deleted file' in change['text'], change['text']
    finally:
        rt._drop('s1')
    shutil.rmtree(root)


def test_contract_starting_with_dash_is_not_an_option():
    """bug 20261218-112507-DeviceHostLab: '- **s1** ...' printed only the usage; an option-like first word says why."""
    from unittest import mock
    import freeze
    a = rr.run_args(['- **s1** (edit) fix it', '--test', 'true'])
    assert a['task'] == '- **s1** (edit) fix it' and a['test_cmd'] == 'true', a
    with mock.patch.object(freeze, 'guard'):
        try:
            rr.main(['run', '--test', 'true'])
        except SystemExit as e:
            assert 'taken as an option' in str(e) and '--test' in str(e), e
        else:
            raise AssertionError('no error for an option-like first argument')
        with mock.patch.object(rr, 'run_args', side_effect=RuntimeError('parsed')):
            try:
                rr.main(['run', '- foo', '--test', 'true'])
            except RuntimeError as e:
                assert str(e) == 'parsed', e
            else:
                raise AssertionError("'- foo' was not parsed as the contract")


def test_old_cap_stop_row_without_flag_is_read_as_cap_stop():
    # bug 20261219-121734-AnonGit: rows written before 1.0.445 carry only the reason text
    import route as _r
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'tried.jsonl')
        item = {'goal': 'g', 'files': ['a.txt']}
        with open(path, 'w') as fh:
            for reason in ('Claude cap stop: Claude token cap: 1 used', 'declined at the token pause: x', 'tests failed'):
                fh.write(json.dumps({'run': 'r1', 'attempt': 1, 'writer': 'opus', 'reason': reason, 'goal_sha': _r.sonnet_keys(item)[0]}) + '\n')
        rows = _r.tried_load(path, item, exclude_run='r2')
        flags = {r['reason'][:6]: bool(r.get('cap_stop')) for r in rows}
        assert flags == {'Claude': True, 'declin': True, 'tests ': False}, flags


def test_fault_prompt_blames_worker_fixture():
    # bug 20261222-130504: a failure caused by the worker's own test fixture is a model fault
    import route_run as rr
    text = rr.INSTRUCTIONS['fault']
    assert 'fixture the worker itself wrote' in text and 'answer model' in text, text[:200]


def test_repo_path_leaves_out_frames_outside_the_repo():
    # T-0233: a stdlib traceback frame is no repo file
    rt = types.SimpleNamespace(root='/r', worktree_dir='/cache/wt')
    got = [rr.Runtime.repo_path(rt, p) for p in
           ('tests/t.py', '/r/a.py', '/cache/wt/run-s1-1/a.py', '/usr/lib/python3.14/unittest/loader.py')]
    assert got == [True, True, True, False], got



if __name__ == '__main__':
    tests =[(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('route_run tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)


def test_missing_test_check_finds_a_js_registration():
    # bug CP722: "check('test_x', ...)" in an .mjs file was never searched, so the existence check missed it
    import subprocess, tempfile, pathlib
    src = pathlib.Path(rr.__file__).read_text()
    assert "'*.js' '*.mjs'" in src
    with tempfile.TemporaryDirectory() as d:
        run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, text=True)
        run('git', 'init', '-q')
        pathlib.Path(d, 't.mjs').write_text("await check('test_a',async()=>{});\n  test(\"test_b\", () => {});\n// test_c\n")
        run('git', 'add', 't.mjs')
        for name, want in (('test_a', 0), ('test_b', 0), ('test_c', 1)):
            pat = '^[[:space:]]*(await[[:space:]]+)?(check|test|it)[[:space:]]*[(][[:space:]]*.%s.[[:space:]]*,' % name
            got = run('git', 'grep', '-q', '-E', pat, '--', '*.mjs').returncode
            assert got == want, (name, got)


def test_missing_test_check_finds_a_bash_test_function():
    # bug 20261219-112125-AnonGit: 'name() {' in tests/*.sh was never searched, so every bash slice was refused
    import subprocess, tempfile, pathlib
    src = pathlib.Path(rr.__file__).read_text()
    assert "'*.sh' '*.bash'" in src and "[[:space:]]*[(][[:space:]]*[)]" in src
    with tempfile.TemporaryDirectory() as d:
        run = lambda *a: subprocess.run(a, cwd=d, capture_output=True, text=True)
        run('git', 'init', '-q')
        pathlib.Path(d, 't.sh').write_text('#!/bin/bash\ntest_default_is_dry_run() {\n  true\n}\ntest_two ()\n{\n  :\n}\n')
        run('git', 'add', 't.sh')
        for name, want in (('test_default_is_dry_run', 0), ('test_two', 0), ('test_absent', 1)):
            pat = '^[[:space:]]*%s[[:space:]]*[(][[:space:]]*[)]' % name
            got = run('git', 'grep', '-q', '-E', pat, '--', '*.sh', '*.bash', '*.zsh', '*.ksh').returncode
            assert got == want, (name, got)

