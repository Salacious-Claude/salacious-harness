#!/usr/bin/env python3
"""Tests for the hook guards (ctx_guard.py, spend_guard.py). No network, no live state.
Run: python3 .claude/harness/tests/test_guards.py"""
import contextlib
import io
import json
import os
import time
import re
import subprocess
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
# The live Gemini week reading must never reach these fixtures (a real 91% turned 'ok' checks into 'warn').
os.environ['HARNESS_GEMINI_PLAN_CACHE'] = os.path.join(tempfile.gettempdir(), 'harness-test-no-gemini-plan.tsv')
from pathlib import Path
from unittest import mock

os.environ['HARNESS_STATE_DIR'] = tempfile.mkdtemp()   # never the live state
os.environ['HARNESS_ANNOUNCE_DIR'] = tempfile.mkdtemp()  # never the live archived list ('%9' can be a real pane)
os.environ['HARNESS_QUOTA_DIR'] = tempfile.mkdtemp()   # never the live quota forecast
os.environ['HX_TICKETS_DIR'] = tempfile.mkdtemp()  # never the real ticket store

HARNESS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, HARNESS)
import codex_delegate  # noqa: E402
import crash_recovery  # noqa: E402
import ctx_guard  # noqa: E402
import disk_guard  # noqa: E402
import park_override  # noqa: E402
import proposer_daemon  # noqa: E402
import proposer_inbox  # noqa: E402
import providers  # noqa: E402
import quota_note  # noqa: E402
import spend_guard  # noqa: E402
spend_guard._run_gemini_usage = lambda *a, **k: ''  # never the real `agy -p /usage` from a test


def tree():
    root = tempfile.mkdtemp()
    os.mkdir(os.path.join(root, 'src'))
    return root


def test_fd_dup_does_not_hide_the_cap_of_a_recursive_grep():
    assert not spend_guard.uncapped_tree('grep -rn foo . 2>&1 | head -20', tree())
    assert spend_guard.uncapped_tree('grep -rn foo . 2>&1', tree())


def test_find_parens_do_not_hide_the_cap():
    # bug 20261217-060414-DeviceHostLab: escaped or quoted find parens split the pipeline
    root = tree()
    assert not spend_guard.uncapped_tree(
        "cd %s && find . -path ./.claude -prune -o \\( -iname '*fb*' -o -iname 'c.sh' \\) -print 2>/dev/null | head -20"
        % root, root)
    assert not spend_guard.uncapped_tree("find . '(' -iname x ')' -print | head", root)
    assert spend_guard.uncapped_tree("find . \\( -iname x \\) -print", root)


def test_stdout_redirect_to_a_file_is_a_cap():
    root = tree()
    assert not spend_guard.uncapped_tree('grep -rn foo . > /tmp/x', root)
    assert not spend_guard.uncapped_tree('find . -name "*.py" >>/tmp/x 2>&1', root)
    assert not spend_guard.uncapped_tree('rg foo &> /tmp/x', root)
    # A bug: a heredoc body is data, not a command.
    body = "cat >> notes.md <<'EOF'\nreview copy; " + "fi" + "nd . -name x\ngrep -r foo .\nEOF\necho ok"
    assert not spend_guard.uncapped_tree(body, root)
    assert not spend_guard.uncapped_tree(body.replace("<<'EOF'", '<<-EOF').replace('\nEOF', '\n\tEOF'), root)
    assert spend_guard.uncapped_tree(body + '; grep -r foo .', root)


def test_stderr_redirect_or_a_quoted_bracket_is_not_a_cap():
    root = tree()
    assert spend_guard.uncapped_tree('grep -rn foo . 2>/tmp/err', root)
    assert spend_guard.uncapped_tree("grep -rn '> x' .", root)
    assert spend_guard.uncapped_tree('grep -rn "a > b" .', root)
    assert spend_guard.uncapped_tree('grep -rn foo . >&2', root)


def test_bracket_inside_quotes_is_not_work():
    assert not ctx_guard.bash_writes('python3 -c "print(1>0)"')
    assert not ctx_guard.bash_writes("grep -n 'a => b' file.py | head")


def test_redirect_outside_quotes_or_inside_a_shell_string_is_work():
    assert ctx_guard.bash_writes('echo "a" > out.txt')
    assert ctx_guard.bash_writes('bash -c "echo a > out.txt"')
    assert ctx_guard.bash_writes('printf "%s" x >> log')


def test_bad_context_variable_does_not_crash_the_hook():
    env = dict(os.environ, HARNESS_CTX_WINDOW='abc', HARNESS_CTX_CEILING='x', HARNESS_CTX_SOFT='', HARNESS_CTX_HARD='?')
    run = subprocess.run([sys.executable, os.path.join(HARNESS, 'ctx_guard.py'), 'iswork'], input='ls',
                         capture_output=True, text=True, env=env)
    assert run.returncode == 0 and run.stdout.strip() == 'no', (run.returncode, run.stderr[-200:])


def test_corrupt_accounting_is_moved_aside_and_the_guard_keeps_working():
    root = tempfile.mkdtemp()
    # Own allowance cache and alerts folder: the defaults are this machine's real files under ~,
    # whose week allowance can be over the threshold and turn 'ok' into 'warn'.
    guard = spend_guard.Guard(root, config={'usage_cache': os.path.join(root, 'no-cache.json'),
                                            'alerts_dir': os.path.join(root, 'alerts')},
                              transcripts=os.path.join(root, 'none'))
    guard.directory.mkdir(parents=True)
    (guard.directory / 'accounting.json').write_text('{"files": {')
    result = guard.check('test')
    assert 'accounting unavailable' not in result['reason'], result
    assert [p for p in os.listdir(guard.directory) if p.startswith('accounting.json.corrupt-')]
    assert guard.check('test')['status'] == 'ok'


def _payload_with_unsaved_work():
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    line = {'type': 'assistant', 'timestamp': '2099-01-01T00:00:00Z',
            'message': {'usage': {'input_tokens': 5}, 'content': [
                {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'mkdir x'}}]}}
    open(t, 'w').write(json.dumps(line, separators=(',', ':')) + '\n')
    return t


def test_refused_manual_compact_does_not_mark_the_turn_busy():
    state = tempfile.mkdtemp()
    open(os.path.join(state, 'turn_state'), 'w').write('idle 1\n')
    r = subprocess.run([sys.executable, os.path.join(HARNESS, 'ctx_guard.py'), 'precompact'],
                       input=json.dumps({'transcript_path': _payload_with_unsaved_work(), 'trigger': 'manual',
                                         'session_id': 'fixture'}),
                       capture_output=True, text=True, env=dict(os.environ, HARNESS_STATE_DIR=state))
    assert r.returncode == 2, (r.returncode, r.stderr[-200:])
    assert open(os.path.join(state, 'turn_state')).read().split()[0] == 'idle'


def test_park_that_cannot_type_clear_does_not_stay_parked():
    with mock.patch.object(ctx_guard, 'type_when_idle', return_value=False), mock.patch.object(ctx_guard, 'clog'):
        assert ctx_guard.send_park('%9', 'park') == 1
    assert not os.path.exists(ctx_guard.PARKED)


def test_slow_compaction_that_started_is_not_typed_again():
    typed, sleeps = [], []

    def typer(pane, text, what, **kw):
        typed.append(text)
        ctx_guard.set_turn('busy')            # the PreCompact hook ran: the compaction started
        return True

    def sleeper(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            ctx_guard.set_turn('idle')        # SessionStart after the slow compaction
            ctx_guard.write_epoch(ctx_guard.COMPACT_DONE)

    with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), mock.patch.object(ctx_guard, 'clog'), \
            mock.patch.object(ctx_guard, 'give_up'), mock.patch('time.sleep', side_effect=sleeper), \
            mock.patch.dict(os.environ, HARNESS_COMPACT_DONE_WAIT='0'):
        rc = ctx_guard.send_compact('%9')
    assert rc == 0 and typed == ['/compact '], (rc, typed)


def test_compact_typed_with_a_space_and_confirmed_only_by_compact_done():
    """Bug 1.0.388: '/compact' + Enter ran the slash menu's highlighted /anthropic-skills:computer-use, and the turn
    ending idle was logged as a finished compaction. The keys end in a space, and a turn that ends idle with no
    COMPACT_DONE after the typing is a compaction that did not run: typed again, then given up."""
    import time as _t
    typed, gave = [], []
    os.remove(ctx_guard.COMPACT_DONE) if os.path.exists(ctx_guard.COMPACT_DONE) else None

    def typer(pane, text, what, **kw):
        typed.append(text)
        ctx_guard.set_turn('idle')            # another command ran and its turn ended: no SessionStart compact
        return True
    clock = [_t.time()]
    with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), mock.patch.object(ctx_guard, 'clog'), \
            mock.patch.object(ctx_guard, 'give_up', side_effect=lambda *a: gave.append(a)), \
            mock.patch('time.sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
            mock.patch('time.time', side_effect=lambda: clock[0]), \
            mock.patch.dict(os.environ, HARNESS_COMPACT_DONE_WAIT='600', HARNESS_COMPACT_NOTRUN_WAIT='30'):
        rc = ctx_guard.send_compact('%9')
    assert rc == 1 and typed == ['/compact '] * 3 and gave, (rc, typed, gave)
    assert not os.path.exists(ctx_guard.COMPACT_CONTINUE)



def _boundary_transcript(ts=None):
    f = tempfile.NamedTemporaryFile('w', suffix='.jsonl', delete=False)
    f.write(json.dumps({'type': 'user', 'timestamp': '2026-12-01T10:26:11.000Z', 'message': {'content': 'hi'}}) + '\n')
    if ts is not None:
        iso = __import__('datetime').datetime.fromtimestamp(ts, __import__('datetime').timezone.utc)
        f.write(json.dumps({'type': 'system', 'subtype': 'compact_boundary',
                            'timestamp': iso.strftime('%Y-%m-%dT%H:%M:%S.000Z')}) + '\n')
    f.close()
    return f.name


def _compact_then_restart(transcript):
    """send_compact with a pending update restart; returns (rc, restarted, continued)."""
    calls = {'restart': 0, 'continue': 0}

    def typer(pane, text, what, **kw):
        ctx_guard.set_turn('idle')
        ctx_guard.write_epoch(ctx_guard.COMPACT_DONE)     # SessionStart after the compaction
        return True
    restart = json.dumps({'version': '2.1.333', 'running': '2.1.332', 'pid': 1,
                          'command': 'claude --resume 6fc820f3'})
    with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), mock.patch.object(ctx_guard, 'clog'), \
            mock.patch.object(ctx_guard, 'restart_transcript', return_value=transcript), \
            mock.patch.object(ctx_guard, 'send_restart',
                              side_effect=lambda *a, **k: calls.__setitem__('restart', 1) or 0), \
            mock.patch.object(ctx_guard, 'send_continue',
                              side_effect=lambda *a, **k: calls.__setitem__('continue', 1) or 0), \
            mock.patch('time.sleep'), mock.patch.dict(os.environ, HARNESS_BOUNDARY_WAIT='0'):
        rc = ctx_guard.send_compact('%9', '', restart)
    return rc, calls['restart'], calls['continue']


def test_update_restart_waits_for_the_compaction_in_the_transcript():
    # Bug 1.0.255: /exit 3 s after the compaction, before the boundary was written; --resume
    # loaded the full pre-compaction history.
    import time
    assert _compact_then_restart(_boundary_transcript()) == (0, 0, 1)          # no boundary: continue, no restart
    assert _compact_then_restart(_boundary_transcript(time.time() - 3600)) == (0, 0, 1)   # an older compaction's
    assert _compact_then_restart(_boundary_transcript(time.time() + 1)) == (0, 1, 0)      # saved: restart
    assert _compact_then_restart('') == (0, 0, 1)                              # transcript unknown: fail closed


def test_idle_restart_refused_while_the_last_compaction_is_unsaved():
    import time
    unsaved, saved = _boundary_transcript(), _boundary_transcript(time.time())
    ctx_guard.write_epoch(ctx_guard.COMPACT_DONE)
    try:
        open(ctx_guard.COMPACT_DONE + '.transcript', 'w').write(unsaved + '\n')
        assert ctx_guard.compaction_unsaved(unsaved)
        assert not ctx_guard.compaction_unsaved(saved)          # another session's transcript: not this one
        open(ctx_guard.COMPACT_DONE + '.transcript', 'w').write(saved + '\n')
        assert not ctx_guard.compaction_unsaved(saved)
    finally:
        os.remove(ctx_guard.COMPACT_DONE + '.transcript')


def test_compact_helper_drops_its_typing_after_another_compaction():
    # Bug 1.0.69: a /compact helper held back by a busy turn typed /compact after another compaction had run.
    seen = {}

    def typer(pane, text, what, **kw):
        seen['before'] = kw['stale']()
        # Another compaction finishes while it waits (1 s later: write_epoch keeps only milliseconds).
        open(ctx_guard.COMPACT_DONE, 'w').write('%.3f\n' % (__import__('time').time() + 1))
        seen['after'] = kw['stale']()
        return None
    if os.path.exists(ctx_guard.COMPACT_CONTINUE):
        os.remove(ctx_guard.COMPACT_CONTINUE)
    with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), mock.patch.object(ctx_guard, 'clog'):
        rc = ctx_guard.send_compact('%9')
    assert rc == 0 and seen['after'] and 'compaction finished' in seen['after'], (rc, seen)
    assert not os.path.exists(ctx_guard.COMPACT_CONTINUE)       # no continue prompt for a /compact never typed


def _stop(ctx, unsaved=0, active=False, pane='%9'):
    """Run main() in stop mode in-process with a faked context size; returns stdout."""
    out = io.StringIO()
    stdin = json.dumps({'transcript_path': '/nonexistent.jsonl', 'session_id': 'over-test',
                        'stop_hook_active': active})
    with mock.patch.object(sys, 'argv', ['ctx_guard.py', 'stop']), \
            mock.patch.object(sys, 'stdin', io.StringIO(stdin)), \
            mock.patch.dict(os.environ, {'TMUX_PANE': pane}), \
            mock.patch.object(ctx_guard, 'inspect', return_value=(ctx, unsaved)), \
            mock.patch.object(ctx_guard, 'last_cp', return_value=('## CP9 test', None)), \
            mock.patch.object(ctx_guard, 'codex_long_wait', return_value=('', 0)), \
            mock.patch.object(ctx_guard, 'write_session_record'), mock.patch.object(ctx_guard, 'set_turn'), \
            mock.patch.object(ctx_guard, 'clog'), contextlib.redirect_stdout(out):
        ctx_guard.main()
    return out.getvalue()


def test_stop_over_ceiling_with_checkpoint_current_asks_for_hx_compact_once():
    # Bug 1.0.69 (owner 2026-11-21, "HG is not compacting...."): over the ceiling with the checkpoint current,
    # the session wrote "safe to /compact" and stopped, and nothing compacted it.
    for f in (ctx_guard.OVER_SEEN, ctx_guard.COMPACT_REQ):
        if os.path.exists(f):
            os.remove(f)
    over = int(ctx_guard.WINDOW * ctx_guard.CEILING) + 1000
    new = 'no compaction is queued'
    assert new not in _stop(over, active=True)                 # a stop already blocked once
    assert new not in _stop(over, unsaved=2)                    # work newer than the checkpoint: the older block
    assert new not in _stop(over - 30000)                       # under the ceiling
    out = _stop(over)
    assert '"block"' in out and new in out and './hx compact' in out, out
    assert new not in _stop(over)                               # once per checkpoint


def test_type_loop_types_nothing_when_stale():
    with mock.patch.object(ctx_guard, 'pane_real', return_value=True), \
            mock.patch.object(ctx_guard, 'turn_idle', return_value=True), \
            mock.patch.object(ctx_guard, 'pane_screen', return_value=''), \
            mock.patch.object(ctx_guard, 'input_draft', return_value=(True, '')), \
            mock.patch.object(ctx_guard, 'clog'), mock.patch.object(ctx_guard, 'give_up') as gave, \
            mock.patch('time.sleep'), mock.patch.object(ctx_guard.session_api, 'send') as send, \
            mock.patch.object(ctx_guard.session_api, 'keys') as keys:
        r = ctx_guard._type_loop('%9', '/compact', '/compact', __import__('time').time() + 60, 60,
                                 'x', True, lambda: 'stale')
    assert r is None and not send.called and not keys.called and not gave.called


def test_second_continue_prompt_after_one_compaction_is_dropped():
    # Bug 1.0.69: two continue helpers for back-to-back compactions; the second typed a false
    # "Self-compaction finished" two minutes later.
    ctx_guard.write_epoch(ctx_guard.COMPACT_DONE)
    out = {}

    def typer(pane, text, what, **kw):
        out['before'] = kw['stale']()
        ctx_guard.write_epoch(ctx_guard.CONTINUE_SENT)    # the other helper typed its prompt
        out['after'] = kw['stale']()
        return None
    with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), mock.patch('time.sleep'):
        rc = ctx_guard.send_continue('%9', '0', '')
    assert rc == 0 and out['before'] is None and 'already sent' in out['after'], (rc, out)


def test_waiting_continue_prompt_drops_when_a_new_compact_is_queued():
    # Bug 1.0.136: the continue helper of the last compaction was still waiting
    # when ./hx compact ran again, and typed "Self-compaction finished" before the new /compact.
    ctx_guard.write_epoch(ctx_guard.COMPACT_DONE)
    __import__('time').sleep(0.01)
    out = {}

    def typer(pane, text, what, **kw):
        out['before'] = kw['stale']()
        ctx_guard.write_epoch(ctx_guard.COMPACT_QUEUED)   # the Stop hook started a new /compact helper
        out['after'] = kw['stale']()
        return None
    with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), mock.patch('time.sleep'):
        rc = ctx_guard.send_continue('%9', '0', '')
    assert rc == 0 and out['before'] is None and 'new /compact was queued' in out['after'], (rc, out)


def test_helper_leaves_a_newer_helpers_pending_file():
    # Bug 1.0.69: the helper that ended first removed the shared PENDING file, so a newer /compact
    # helper could not stop the older one.
    f = ctx_guard.pending_file('/compact')

    def loop(*a, **k):
        open(f, 'w').write('999999 %9 0 /compact\n')        # a newer helper took over meanwhile
        return True
    with mock.patch.object(ctx_guard, '_type_loop', side_effect=loop), mock.patch.object(ctx_guard, 'clog'), \
            mock.patch.object(ctx_guard, 'stop_older_helper'):
        ctx_guard.type_when_idle('%9', '/compact', '/compact')
    assert os.path.exists(f) and ctx_guard.pending_file('continue prompt') != f
    os.remove(f)

def test_agent_start_without_tool_use_id_releases_the_spawn_reservation():
    root = tempfile.mkdtemp()
    guard = spend_guard.Guard(root, config={}, transcripts=os.path.join(root, 'none'))
    spend_guard.gate_event(guard, 'pre', {'tool_name': 'Agent', 'tool_use_id': 't1', 'session_id': 's',
                                          'tool_input': {}})
    spend_guard.gate_event(guard, 'agentstart', {'session_id': 's', 'agent_id': 'a1'})
    with guard._transaction() as s:
        agents = dict(s['gates']['agents'])
    assert list(agents) == ['agent:s:a1'], agents


@contextlib.contextmanager
def _fresh_notes():
    """NOTES_SAID in an empty temp dir, so a test never sees another test's notes."""
    path = os.path.join(tempfile.mkdtemp(), 'notes_said.json')
    with mock.patch.object(ctx_guard, 'NOTES_SAID', path):
        yield path


def _hook(mode, ctx=1000, spend=None, *, payload=None, display=None, disk=None, **fake):
    """Call ctx_guard.main(). Return the pre-tool decision or the additionalContext it printed.
    State is the temp dir; the spend guard, session records, pane marks and Codex are fakes. A fake that is
    callable is the function itself (the original runs); any other value is what the function returns."""
    fakes = dict({'pending_note': '', 'codex_long_wait': ('', None), 'park_note': '', 'inbox_note': '', 'wait_note': '', 'mode_note': '',
                  'rename_note': '', 'proposer_note': '', 'proposer_ensure': None, 'inspect': (ctx, 0), 'zone': 0, 'set_turn': None, 'write_session_record': None,
                  'mark_attention': None, 'start_continue': None, 'start_screen_check': None, 'effort_from_prompt': None,
                  'last_cp': ('', '')}, **fake)
    payload = dict({'session_id': 'guardtest%d' % os.getpid(), 'transcript_path': ''}, **(payload or {}))
    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        for name, value in fakes.items():
            stack.enter_context(mock.patch.object(ctx_guard, name, **({'side_effect': value} if callable(value)
                                                                      else {'return_value': value})))
        for name, value in (('_guard', object()), ('start_watcher', None), ('tripped', False), ('gate_event', ''),
                            ('check', spend or {'status': 'ok', 'reason': ''})):
            stack.enter_context(mock.patch.object(spend_guard, name, return_value=value))
        stack.enter_context(mock.patch.object(disk_guard, 'check', return_value=disk or {'status': 'ok'}))
        stack.enter_context(mock.patch('subprocess.run', return_value=mock.Mock(stdout='')))
        stack.enter_context(mock.patch.object(ctx_guard.session_api, 'display', side_effect=display, return_value=''))
        stack.enter_context(mock.patch.object(sys, 'argv', ['ctx_guard.py', mode]))
        stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))))
        with contextlib.redirect_stdout(out):
            rc = ctx_guard.main()
    assert rc == 0, rc
    text = out.getvalue().strip()
    if mode == 'pre':
        return json.loads(text)['hookSpecificOutput'] if text else None
    return json.loads(text)['hookSpecificOutput']['additionalContext'] if text else ''


def test_said_is_false_then_true_for_the_same_signature_until_the_ttl():
    got = []
    with _fresh_notes(), mock.patch('time.time') as clock:
        for now, sig, ttl in ((0, 'a', 60), (10, 'a', 60), (20, 'b', 60), (30, 'b', 60), (95, 'b', 60)):
            clock.return_value = now
            got.append(ctx_guard.said('k', sig, ttl))
        clock.return_value = 10 ** 9
        got.append(ctx_guard.said('k', 'b'))              # no ttl: the signature alone decides
    assert got == [False, True, False, True, False, True], got


def test_said_never_raises_and_says_false_when_the_file_cannot_be_used():
    with tempfile.NamedTemporaryFile() as blocker:         # a file, so no directory can be made below it
        with mock.patch.object(ctx_guard, 'NOTES_SAID', os.path.join(blocker.name, 'sub', 'notes_said.json')):
            assert [ctx_guard.said('k', 'a'), ctx_guard.said('k', 'a')] == [False, False]
    with _fresh_notes() as path:
        open(path, 'w').write('{not json')
        assert ctx_guard.said('k', 'a') is False


def test_tool_mode_shows_a_spend_warning_once_per_reason():
    shown = []
    with _fresh_notes():
        for reason in ('over 80 percent', 'over 80 percent', 'over 90 percent'):
            out = _hook('tool', spend={'status': 'warn', 'reason': reason})
            shown.append('SPEND WARNING: ' + reason in out)
    assert shown == [True, False, True], shown


def test_prompt_mode_shows_the_pending_note_once_per_helper_pid():
    deferred = os.path.join(tempfile.mkdtemp(), 'continue_deferred')
    helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    shown = []
    try:
        with _fresh_notes(), mock.patch.object(ctx_guard, 'DEFERRED', deferred):
            for pid in (os.getpid(), os.getpid(), helper.pid):
                open(deferred, 'w').write('%d 1900000000\n' % pid)
                shown.append('NOTE: ' in _hook('prompt', pending_note=ctx_guard.pending_note))
    finally:
        helper.kill()
        helper.wait()
    assert shown == [True, False, True], shown


def test_pending_note_says_typed_once_the_helper_typed():
    # Bug 1.0.352: 5 s after the continue helper typed, the note still said it 'is still
    # waiting to type ... when a turn ends', so the session filed that /compact was never typed.
    d = tempfile.mkdtemp()
    with mock.patch.object(ctx_guard, 'PENDING', os.path.join(d, 'compact_pending')), \
            mock.patch.object(ctx_guard, 'TYPED', os.path.join(d, 'compact_typed')), \
            mock.patch.object(ctx_guard, 'DEFERRED', os.path.join(d, 'none')):
        open(ctx_guard.pending_file('continue prompt'), 'w').write('%d %%4 1900000000 continue prompt\n' % os.getpid())
        waiting = ctx_guard.pending_note()
        open(ctx_guard.typed_file('continue prompt'), 'w').write('1900000005\n')
        typed = ctx_guard.pending_note()
    assert 'still waiting to type continue prompt' in waiting, waiting
    assert 'typed continue prompt into pane %4' in typed and 'still waiting' not in typed, typed
    assert not ctx_guard.typed_file('/compact').startswith(ctx_guard.PENDING + '.')


def test_prompt_mode_shows_the_long_codex_wait_once_per_limit():
    shown = []
    gone = os.path.join(tempfile.mkdtemp(), 'compact_request')
    with _fresh_notes(), mock.patch.object(ctx_guard, 'COMPACT_REQ', gone):
        for at in (111, 111, 222):
            out = _hook('prompt', ctx=ctx_guard.LONG_WAIT_MIN_TOKENS + 1,
                        codex_long_wait=('LONG CODEX WAIT: fixture', at))
            shown.append('LONG CODEX WAIT' in out)
    assert shown == [True, False, True], shown


def test_start_mode_clears_notes_said_and_marks_the_long_wait_said():
    with _fresh_notes() as path:
        with open(path, 'w') as f:
            json.dump({'pending': ['7', 1], 'spend': ['r', 1]}, f)
        _hook('start')                                      # no long wait: the notes are simply cleared
        assert not os.path.exists(path)
        _hook('start', codex_long_wait=('LONG CODEX WAIT: fixture', 321))
        data = json.load(open(path))
        assert list(data) == ['longwait'] and data['longwait'][0] == '321', data


@contextlib.contextmanager
def _tmux_session(name, pane_is_root):
    with tempfile.TemporaryDirectory() as root, _fresh_notes():
        state = os.path.join(root, 'state')
        account = os.path.join(root, '.claude-test')
        displays = {'#S': name, '#{pane_current_path}': root if pane_is_root else os.path.dirname(root)}

        def display(pane, fmt, **kwargs):
            assert pane is None, pane
            return displays[fmt] + '\n'

        with mock.patch.dict(os.environ, TMUX='fake', CLAUDE_CONFIG_DIR=account, HARNESS_STATE_DIR=state), \
                mock.patch.object(ctx_guard, 'STATE', state), mock.patch.object(ctx_guard, 'ROOT', root), \
                mock.patch.dict(ctx_guard.CONFIG, tmux_session='Project'), \
                mock.patch.object(crash_recovery, 'boot_id', return_value=''):
            yield state, account, display


def test_start_records_session_when_tmux_name_differs_only_in_case():
    with _tmux_session('project', pane_is_root=False) as (state, account, display):
        _hook('start', payload={'session_id': 'case-match'}, display=display)
        assert (Path(state) / 'session').read_text() == 'case-match\n'
        assert (Path(state) / 'session_config_dir').read_text() == account + '\n'


def test_start_records_session_when_pane_path_is_root():
    with _tmux_session('different-name', pane_is_root=True) as (state, account, display):
        _hook('start', payload={'session_id': 'path-match'}, display=display)
        assert (Path(state) / 'session').read_text() == 'path-match\n'
        assert (Path(state) / 'session_config_dir').read_text() == account + '\n'


def test_start_adds_crash_recovered_note_after_boot_change():
    with tempfile.TemporaryDirectory() as directory, _fresh_notes():
        state = Path(directory)
        turn = state / 'turn_state'
        turn.write_text('busy 100\n')
        (state / 'boot.json').write_text(json.dumps({'boot_id': 'boot-A', 'seen_at': 50}))
        codex = state / 'codex'
        codex.mkdir()
        (codex / 'queue.json').write_text(json.dumps({'tasks': {'c1': {'state': 'RUNNING'}}}))
        route = state / 'route' / 'runs' / 'r1' / 'report.json'
        route.parent.mkdir(parents=True)
        route.write_text(json.dumps({'status': 'running', 'partial': True, 'request': 'recover me'}))
        transcript = state / 'session.jsonl'
        transcript.write_text(json.dumps({'toolUseResult': {'backgroundTaskId': 'shell1'}}) + '\n')
        payload = {'transcript_path': str(transcript)}
        with mock.patch.dict(os.environ, HARNESS_STATE_DIR=directory, HARNESS_CODEX_STATE=str(codex), TMUX=''), \
                mock.patch.object(ctx_guard, 'STATE', directory), mock.patch.object(ctx_guard, 'TURN_STATE', turn), \
                mock.patch.object(crash_recovery, 'boot_id', return_value='boot-B'):
            out = _hook('start', payload=payload, set_turn=ctx_guard.set_turn, last_cp=('## CP9 test', ''))
            assert out == ('CRASH RECOVERED\nTurn was busy: yes\nInterrupted route run r1: recover me\n'
                           'Codex tasks: c1\nBackground shell tasks killed: shell1\nLast checkpoint: ## CP9 test\n'
                           'A lost local GPU job is relaunched only with ./hx gpu run -- <cmd>; nothing reruns by itself.')
            assert turn.read_text().split()[0] == 'idle'
            assert _hook('start', payload=payload) == ''


def test_pre_denies_agent_spawn_when_disk_tripped_but_allows_bash():
    disk = dict(status='trip', free_root=12, free_host=8, host_mount='/mnt/c', claimed=3 * 1024 ** 3,
                reason='free space below 20 GiB')
    with mock.patch('tool_rules.check', return_value=('', '')):
        for name in ('Agent', 'Task', 'Bash', 'Read', 'Edit'):
            decision = _hook('pre', payload={'tool_name': name, 'tool_input': {'command': 'pwd'}},
                             disk=disk, parked_block='', frozen_block='')
            if name in ('Agent', 'Task'):
                assert decision == {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                    'permissionDecisionReason': 'DISK TRIP: / free 12.0 GiB, '
                                                                '/mnt/c free 8.0 GiB, claimed 3.0 GiB, '
                                                                'free space below 20 GiB'}
            else:
                assert decision is None, (name, decision)


def test_prompt_adds_disk_warning_note_once():
    disk = dict(status='warn', free_root=32, free_host=60, host_mount='/mnt/c', claimed=20 * 1024 ** 3,
                reason='free space below 50 GiB')
    expected = 'DISK WARN: / free 32.0 GiB, /mnt/c free 60.0 GiB, claimed 20.0 GiB, free space below 50 GiB'
    with _fresh_notes(), mock.patch.object(crash_recovery, 'boot_id', return_value=''):
        assert _hook('prompt', disk=disk) == expected
        assert _hook('prompt', disk=disk) == ''
        assert _hook('start', disk=disk) == expected
        assert _hook('prompt', disk=disk) == ''


def test_each_zone_rule_is_under_160_characters_and_keeps_its_instructions():
    for rule in ctx_guard.ZONE_RULE[1:]:
        assert len(rule) < 160, (len(rule), rule)
        for word in ('checkpoint', 'RESUME file', '{compact}'):
            assert word in rule, (word, rule)


def test_compact_notes_demand_hx_compact_only_inside_tmux():
    # bug 1.0.71: outside tmux ./hx compact cannot type /compact, yet the notes demanded it.
    with mock.patch.dict(os.environ, TMUX_PANE='%9'):
        assert './hx compact' in ctx_guard.compact_step() and './hx compact' in ctx_guard.codex_wait_choice()
        assert 'safe to /compact' not in ctx_guard.compact_step()
    with mock.patch.dict(os.environ, TMUX_PANE=''):
        for note in (ctx_guard.compact_step(), ctx_guard.codex_wait_choice(), codex_delegate.codex_wait_choice()):
            assert 'safe to /compact' in note and 'run ./hx compact' not in note, note
        for z in (1, 2, 3):
            assert 'safe to /compact' in ctx_guard.ZONE_RULE[z].format(compact=ctx_guard.compact_step())


def test_live_usage_reads_the_meter_quick_line_or_none():
    d = tempfile.mkdtemp()
    meter = os.path.join(d, 'meter.py')
    open(meter, 'w').write("print('2.69M tok \u00b7 cache 90% \u00b7 sess 7% \u00b7 week 20% \u00b7 cap ~$4-5')\n")
    assert ctx_guard.live_usage(meter) == (7, 20)
    assert ctx_guard.live_usage(os.path.join(d, 'none.py')) is None
    open(meter, 'w').write("print('no reading')\n")
    assert ctx_guard.live_usage(meter) is None


def test_live_usage_zeroes_a_figure_whose_reset_has_passed():
    # 2026-12-16: the cache read at 14:27 PST said 'sess 100%, resets 2:30pm'; at 14:33 the meter's 10-min
    # cache still served 100%, so the park note and the session missed the reset the owner saw.
    d = tempfile.mkdtemp()
    meter = os.path.join(d, 'meter.py')
    open(meter, 'w').write("print('1.3M tok \u00b7 sess 100% \u00b7 week 57% \u00b7 cap ~$4-5')\n")
    cache = os.path.join(d, 'quota_cache.json')
    read_at = 1797460020  # 2026-12-16 14:27 PST
    json.dump({'session_pct': 100, 'session_reset': '2:30pm (America/Los_Angeles) \u00b7 4h 57m of 5h',
               'week_all_pct': 57, 'week_reset': 'Dec 18, 4am (America/Los_Angeles) \u00b7 day 6 of 7',
               'ts': read_at}, open(cache, 'w'))
    assert ctx_guard.live_usage(meter, cache=cache, now=read_at + 60) == (100, 57)
    assert ctx_guard.live_usage(meter, cache=cache, now=read_at + 6 * 60) == (0, 57)
    assert ctx_guard.live_usage(meter, cache=cache, now=read_at + 2 * 86400) == (0, 0)
    assert ctx_guard.live_usage(meter, cache=os.path.join(d, 'none.json'), now=read_at + 600) == (100, 57)
    assert ctx_guard.reset_epoch('2:30pm (America/Los_Angeles)', read_at) == read_at + 180
    assert ctx_guard.reset_epoch('garbage', read_at) is None


def test_attention_flag_only_on_the_pane_that_runs_this_claude():
    # bug 1.0.75 (owner: "alert for a project for input when there is none"): a hook whose TMUX_PANE named a pane
    # it does not run in flagged a project's worker feed tab
    tree = {500: 400, 400: 300, 300: 1, 900: 1}
    api = ctx_guard.session_api
    with mock.patch.object(api, 'display', return_value='300\n'):
        assert ctx_guard.pane_runs_me('%1', pid=500, parent=tree.get)
        assert not ctx_guard.pane_runs_me('%1', pid=900, parent=tree.get)
    with mock.patch.object(api, 'display', return_value=''):
        assert not ctx_guard.pane_runs_me('%1', pid=500, parent=tree.get)
    with mock.patch.object(api, 'display', side_effect=api.SessionError('no such pane')):
        assert not ctx_guard.pane_runs_me('%1', pid=500, parent=tree.get)   # no such pane
    with mock.patch.object(api, 'display', side_effect=api.SessionError('no such pane')), \
            mock.patch.object(api, 'set_option') as set_option, \
            mock.patch.dict(os.environ, {'TMUX_PANE': '%9'}), \
            mock.patch.object(ctx_guard, 'attention_value', return_value='waiting'):
        os.environ.pop('HARNESS_NO_TMUX', None)
        ctx_guard.mark_attention('stop', {})
    set_option.assert_not_called()
    with mock.patch.object(api, 'display') as display, mock.patch.object(api, 'set_option') as set_option, \
            mock.patch.dict(os.environ, {'TMUX_PANE': '%9'}), \
            mock.patch.object(ctx_guard, 'attention_value', return_value=None):
        ctx_guard.mark_attention('prompt', {})
    set_option.assert_called_once_with('%9', '@needs_input', None, run=mock.ANY)
    display.assert_not_called()      # clearing needs no check


def test_agents_live_drops_agents_the_transcript_shows_ended():
    # bug 20261218-130050-DeviceHostLab: SubagentStop never fired for agents stopped with TaskStop, so park was refused
    import tempfile
    st = tempfile.mkdtemp()
    ctx_guard.agents_live('agentstart', {'agent_id': 'aStopped1'}, st)
    ctx_guard.agents_live('agentstart', {'agent_id': 'aNotified2'}, st)
    ctx_guard.agents_live('agentstart', {'agent_id': 'aRunning3'}, st)
    tr = os.path.join(st, 't.jsonl')
    with open(tr, 'w') as f:
        f.write(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': 'TaskStop', 'input': {'task_id': 'aStopped1'}}]}}) + '\n')
        f.write(json.dumps({'type': 'queue-operation', 'content':
            '<task-notification>\n<task-id>aNotified2</task-id>\n<status>completed</status>'}) + '\n')
        f.write(json.dumps({'type': 'user', 'message': {'content': 'see <task-id>aRunning3</task-id>'}}) + '\n')
    assert ctx_guard.agents_live(state=st) == 3                # no transcript: unchanged
    assert ctx_guard.agents_live(state=st, transcript=tr) == 1  # only the agent with no end record runs
    assert list(json.load(open(os.path.join(st, 'agents_live')))) == ['aRunning3']
    assert ctx_guard.agents_live(state=st, transcript=os.path.join(st, 'missing')) == 1


def test_turn_end_alert_only_when_the_owner_is_needed():
    # owner 2026-11-20: console ALERTS said "waiting for input" for sessions that were busy, compacting or parked
    st = tempfile.mkdtemp()
    ask = {'last_assistant_message': 'Ship 1.0.79 now?'}
    v = lambda mode, p=None: ctx_guard.attention_value(mode, p or (ask if mode == 'stop' else {}), st)
    assert v('stop') == 'waiting'
    assert v('notify', {'notification_type': 'permission_prompt'}) == 'permission'
    for mode in ('pre', 'tool', 'prompt', 'agentstart', 'start', 'precompact'):
        assert v(mode) is None, mode                      # any sign of work clears the flag
    assert v('stopguard') == ''
    ctx_guard.agents_live('agentstart', {'agent_id': 'a1'}, st)
    assert v('stop') is None                             # a background subagent still runs
    assert v('notify', {'notification_type': 'idle_prompt'}) is None
    ctx_guard.agents_live('agentstop', {'agent_id': 'a1'}, st)
    assert v('stop') == 'waiting'
    json.dump({'old': 1}, open(os.path.join(st, 'agents_live'), 'w'))
    assert v('stop') == 'waiting'                        # a lost entry from hours ago does not count
    open(os.path.join(st, 'compact_pending'), 'w').write('%d %%1 1 continue\n' % os.getpid())
    assert v('stop') is None                             # the compaction helper types next
    open(os.path.join(st, 'compact_pending'), 'w').write('999999999 %1 1 continue\n')
    assert v('stop') == 'waiting'                        # a dead helper types nothing
    open(os.path.join(st, 'parked'), 'w').write('0\n')
    assert v('stop') is None
    os.remove(os.path.join(st, 'parked'))
    open(os.path.join(st, 'compact_request'), 'w').write('%1\n')
    assert v('stop') is None


def test_transcript_effort_is_the_main_threads_newest():
    """Owner 2026-11-21: the main chip showed no effort; Claude Code stamps entries with "effort"."""
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    rows = [{'type': 'user', 'effort': 'high'}, {'type': 'assistant', 'effort': 'medium'},
            {'type': 'assistant', 'effort': 'low', 'isSidechain': True}, {'type': 'system', 'subtype': 'x'}]
    with open(t, 'w') as f:
        f.write('\n'.join(json.dumps(r, separators=(',', ':')) for r in rows) + '\n')
    assert ctx_guard.transcript_effort(t) == 'medium'
    assert ctx_guard.transcript_effort(os.path.join(d, 'none.jsonl')) == ''


def test_effort_change_is_read_from_the_effort_reply_on_config_change():
    """Owner 2026-11-21: '/effort ... event driven rather than to probe'. /effort saves user settings
    (ConfigChange) and logs 'Set effort level to X' before any stamped entry; a quote of it in a tool result
    does not count."""
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    reply = '<local-command-stdout>Set effort level to high (saved as your default for new sessions)</local-command-stdout>'
    rows = [{'type': 'assistant', 'effort': 'medium'},
            {'type': 'system', 'subtype': 'local_command', 'isSidechain': False, 'content': reply}]
    with open(t, 'w') as f:
        f.write('\n'.join(json.dumps(r, separators=(',', ':')) for r in rows) + '\n')
    assert ctx_guard.transcript_effort(t) == 'high'
    quote = {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': reply.replace('high', 'low')}]}}
    with open(t, 'a') as f:
        f.write(json.dumps(quote, separators=(',', ':')) + '\n')
    assert ctx_guard.transcript_effort(t) == 'high'
    calls, saved = [], (os.fork, os.setsid, os._exit, ctx_guard.write_session_record)
    saved_level = ctx_guard.settings_effort_level
    ctx_guard.settings_effort_level = lambda path=None, model="": ''    # no saved effortLevel: the reply line path
    class Exit(Exception):
        pass
    def fake_exit(code):
        raise Exit()
    os.fork, os.setsid, os._exit = (lambda: 0), (lambda: None), fake_exit
    ctx_guard.write_session_record = lambda p, **kw: calls.append(kw)
    try:
        p = {'session_id': 's', 'transcript_path': t, 'source': 'user_settings'}
        try:
            ctx_guard.effort_on_config_change(p, wait=0.01, step=0.005)
        except Exit:
            pass
        assert calls == [{'refresh': True}], calls
        ctx_guard.effort_on_config_change(dict(p, source='project_settings'))
        ctx_guard.effort_on_config_change(dict(p, agent_id='a1'))
        assert len(calls) == 1
    finally:
        os.fork, os.setsid, os._exit, ctx_guard.write_session_record = saved
        ctx_guard.settings_effort_level = saved_level


def test_effort_change_without_a_reply_line_is_read_from_the_saved_settings():
    """Owner 2026-11-21: '/effort high ... it did not change the chip'. The reply came folded into the next
    prompt, never as a local_command line: ConfigChange reads effortLevel from the settings file, and a later
    hook does not put back the older effort the transcript stated before the change."""
    d = tempfile.mkdtemp()
    t, s = os.path.join(d, 't.jsonl'), os.path.join(d, 'settings.json')
    with open(t, 'w') as f:
        f.write(json.dumps({'type': 'assistant', 'effort': 'medium'}, separators=(',', ':')) + '\n')
    json.dump({'effortLevel': 'high'}, open(s, 'w'))
    saved_state, saved_fork = ctx_guard.STATE, os.fork
    ctx_guard.STATE = d
    os.fork = lambda: (_ for _ in ()).throw(AssertionError('no child needed'))
    try:
        p = {'session_id': 's9', 'transcript_path': t, 'source': 'user_settings', 'file_path': s}
        ctx_guard.effort_on_config_change(p)
        rec = lambda: json.load(open(os.path.join(d, 'sessions', 's9.json')))
        assert rec()['effort'] == 'high' and rec()['settings_effort'] == 'high', rec()
        ctx_guard.write_session_record({'session_id': 's9', 'transcript_path': t}, ctx=50000)
        assert rec()['effort'] == 'high', rec()            # the stale 'medium' stamp is before the pin
        with open(t, 'a') as f:
            f.write(json.dumps({'type': 'assistant', 'effort': 'low'}, separators=(',', ':')) + '\n')
        ctx_guard.write_session_record({'session_id': 's9', 'transcript_path': t}, ctx=50000)
        assert rec()['effort'] == 'low', rec()             # a later stamp past the pin is live again
        json.dump({'effortLevel': 'high', 'theme': 'dark'}, open(s, 'w'))
        ctx_guard.effort_on_config_change(p)               # another settings edit, effortLevel unchanged
        assert rec()['effort'] == 'low', rec()
    finally:
        ctx_guard.STATE, os.fork = saved_state, saved_fork


def test_effort_reply_in_the_next_prompt_sets_the_chip():
    """Owner 2026-11-21: 'still didnt work'. ConfigChange never fired for /effort; its reply came in the next
    prompt. The prompt hook reads it there, and a later stale transcript stamp does not put it back."""
    d = tempfile.mkdtemp()
    t, s = os.path.join(d, 't.jsonl'), os.path.join(d, 'settings.json')
    with open(t, 'w') as f:
        f.write(json.dumps({'type': 'assistant', 'effort': 'high'}, separators=(',', ':')) + '\n')
    json.dump({'effortLevel': 'medium'}, open(s, 'w'))
    saved = ctx_guard.STATE, ctx_guard.settings_effort_level
    ctx_guard.STATE = d
    ctx_guard.settings_effort_level = lambda path=None, model="": 'medium'
    try:
        prompt = ('<local-command-stdout>Set effort level to medium (saved as your default for new sessions)'
                  '</local-command-stdout>\nstill didnt work')
        p = {'session_id': 's7', 'transcript_path': t, 'prompt': prompt}
        ctx_guard.effort_from_prompt(p)
        rec = lambda: json.load(open(os.path.join(d, 'sessions', 's7.json')))
        assert rec()['effort'] == 'medium' and rec()['settings_effort'] == 'medium', rec()
        ctx_guard.write_session_record(p, ctx=50000)          # the stale 'high' stamp is before the pin
        assert rec()['effort'] == 'medium', rec()
        ctx_guard.settings_effort_level = lambda path=None, model="": 'high'
        ctx_guard.effort_from_prompt(dict(p, prompt='go on'))  # no reply in the prompt: the saved level moved
        assert rec()['effort'] == 'high', rec()
    finally:
        ctx_guard.STATE, ctx_guard.settings_effort_level = saved


def test_effort_reply_on_its_own_transcript_line_sets_the_chip():
    """1.0.90 (owner 2026-11-21: 'It still doesnt fucking work'): the /effort reply is a user line of its own in
    the transcript, the prompt holds only the owner's text; a first sight of the saved level also sets it."""
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    reply = {'type': 'user', 'message': {'role': 'user', 'content': '<local-command-stdout>Set effort level to medium '
             '(saved as your default for new sessions)</local-command-stdout>'}}
    with open(t, 'w') as f:
        f.write(json.dumps({'type': 'assistant', 'effort': 'high'}, separators=(',', ':')) + '\n')
    saved = ctx_guard.STATE, ctx_guard.settings_effort_level
    ctx_guard.STATE = d
    ctx_guard.settings_effort_level = lambda path=None, model="": ''
    try:
        rec = lambda: json.load(open(os.path.join(d, 'sessions', 's8.json')))
        p = {'session_id': 's8', 'transcript_path': t, 'prompt': 'bro it still doesnt work'}
        ctx_guard.write_session_record(dict(p), effort='high')
        with open(t, 'a') as f:                               # /effort medium, then the owner's message
            f.write(json.dumps(reply, separators=(',', ':')) + '\n')
        ctx_guard.effort_from_prompt(p)
        assert rec()['effort'] == 'medium', rec()
        ctx_guard.settings_effort_level = lambda path=None, model="": 'low'    # first sight, no reply past the pin
        ctx_guard.effort_from_prompt(dict(p, prompt='go on'))
        assert rec()['effort'] == 'low' and rec()['settings_effort'] == 'low', rec()
    finally:
        ctx_guard.STATE, ctx_guard.settings_effort_level = saved


def test_effort_is_read_from_the_per_model_settings_entry():
    """1.0.89 (owner 2026-11-21: 'still didnt work'): /effort saves modelSettings.<model>.effortLevel, not the
    top-level effortLevel; the session's model picks the entry, the top-level key is the fallback."""
    d = tempfile.mkdtemp()
    s = os.path.join(d, 'settings.json')
    json.dump({'effortLevel': 'low', 'modelSettings': {'claude-opus-5-5': {'effortLevel': 'high'},
                                                        'claude-fable-5-2': {'effortLevel': 'medium'}}}, open(s, 'w'))
    assert ctx_guard.settings_effort_level(s, model='claude-opus-5-5') == 'high'
    assert ctx_guard.settings_effort_level(s, model='claude-opus-5-5[1m]') == 'high'
    assert ctx_guard.settings_effort_level(s, model='claude-fable-5-2') == 'medium'
    assert ctx_guard.settings_effort_level(s, model='claude-haiku-5-5') == 'low'
    assert ctx_guard.settings_effort_level(s) == 'low'


def test_a_finished_turn_is_not_a_wait_for_the_owner():
    """(owner: 'about the 10th time'): the harness session's turn ended at 16:31:25
    with a plain report ('... say if you want one.'), no question and no dialog, and the console raised
    'waiting for input' and a 'needs you' card. Only a real prompt for the owner may raise the flag."""
    d = tempfile.mkdtemp()
    st, t = os.path.join(d, 'state'), os.path.join(d, 't.jsonl')
    os.makedirs(st)
    report = ("I wrote the note with the full path instead and didn't file a bug; say if you want one.")
    rows = [{'type': 'user', 'message': {'role': 'user', 'content': 'I want to see the models effort'}},
            {'type': 'assistant', 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': report}]}},
            {'type': 'system', 'subtype': 'stop_hook_summary'}, {'type': 'system', 'subtype': 'turn_duration'}]
    with open(t, 'w') as f:
        f.write('\n'.join(json.dumps(r) for r in rows) + '\n')
    v = lambda mode, p: ctx_guard.attention_value(mode, p, st)
    assert v('stop', {'transcript_path': t}) is None                 # the exact 16:31 state
    assert v('stop', {'transcript_path': t, 'last_assistant_message': report}) is None
    assert v('stop', {}) is None                                      # no transcript: no alert
    for done in ('Released 1.0.78. Ticket closed.', 'Tests pass.\n\n- md5 abc', 'Fixed (see `x?y`) in 1.0.79.'):
        assert v('stop', {'last_assistant_message': done}) is None, done
    for ask in ('Commit now?', 'Which lane?\n', 'Ship it? **', 'Option A or B?)'):
        assert v('stop', {'last_assistant_message': ask}) == 'waiting', ask
    rows[1]['message']['content'][0]['text'] = 'Two fixes possible.\n\nWhich one do you want?'
    with open(t, 'w') as f:
        f.write('\n'.join(json.dumps(r) for r in rows) + '\n')
    assert v('stop', {'transcript_path': t}) == 'waiting'             # read from the transcript tail
    with open(t, 'a') as f:
        f.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'A'}}) + '\n')
    assert v('stop', {'transcript_path': t}) is None                  # the owner already answered
    assert v('pre', {'tool_name': 'AskUserQuestion'}) == 'waiting'    # a question dialog opens
    assert v('tool', {'tool_name': 'AskUserQuestion'}) is None        # answered: cleared
    assert v('pre', {'tool_name': 'Bash'}) is None
    assert v('notify', {'notification_type': 'elicitation_dialog'}) == 'waiting'
    assert v('notify', {'notification_type': 'idle_prompt'}) is None


def test_restart_waits_for_background_work_before_exit():
    # owner 2026-11-20 : /exit typed while a subagent ran left the "Background work is running" menu open
    menu = ('  Background work is running\n  subagent - probe\n  \u276f 1. Exit and stop tasks\n'
            '    2. Move to background and exit\n    3. Stay\n  Enter to confirm \u00b7 Esc to cancel\n')
    assert ctx_guard.input_draft(menu) == (None, 'a selection menu is open')
    assert ctx_guard.input_draft('\u2500\u2500\n\u276f 1. fix the bug\n\u2500\u2500\n')[0] is False
    st = tempfile.mkdtemp()
    events, live, screens = [], [1, 1, 0, 0], [menu, '']
    def agents():
        return live.pop(0) if live else 0
    def typed(pane, text, what, **k):
        events.append('type ' + text)
        return True
    def keys(pane, *names):
        events.append(' '.join((pane, *names)))
    def kill(pid, sig):
        if events.count('type /exit') >= 2:
            raise OSError('gone')
    with mock.patch.object(ctx_guard, 'agents_live', agents), \
            mock.patch.object(ctx_guard, 'type_when_idle', typed), \
            mock.patch.object(ctx_guard, 'pane_screen', lambda p: screens.pop(0) if screens else ''), \
            mock.patch.object(ctx_guard, 'pane_real', lambda p: False), \
            mock.patch.object(ctx_guard, 'give_up', lambda *a: events.append('give_up')), \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard.session_api, 'keys', side_effect=keys), \
            mock.patch.object(ctx_guard.session_api, 'send') as send, \
            mock.patch('os.kill', kill), mock.patch('time.sleep', lambda s: None), \
            mock.patch.dict(os.environ, {'HARNESS_RESTART_RETRY': '0'}):
        ctx_guard.send_restart('%9', '123', 'claude --resume x')
    assert events == ['type /exit', '%9 Escape', 'type /exit', 'give_up'], events   # give_up: the test pane is not real
    send.assert_not_called()
    assert live == [], live                              # both live readings came before the first /exit


def test_restart_rechecks_background_work_right_before_exit():
    # bug 1.0.274: a run_in_background shell started while the helper waited for the turn
    # to end was killed by /exit; the count is taken again at typing time and sends the helper back to wait
    st = tempfile.mkdtemp()
    events, live = [], [0, 1, 1, 0, 0]          # outer 0, at /exit 1, outer 1 then 0, at /exit 0
    def agents():
        return live.pop(0) if live else 0
    def typed(pane, text, what, stale=None, **k):
        why = stale() if stale else None
        if why:
            events.append('dropped: ' + why)
            return None
        events.append('type ' + text)
        return True
    def kill(pid, sig):
        raise OSError('gone')
    with mock.patch.object(ctx_guard, 'agents_live', agents), \
            mock.patch.object(ctx_guard, 'type_when_idle', typed), \
            mock.patch.object(ctx_guard, 'pane_real', lambda p: False), \
            mock.patch.object(ctx_guard, 'give_up', lambda *a: events.append('give_up')), \
            mock.patch.object(ctx_guard, 'clog', lambda *a: None), \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard.session_api, 'capture', return_value=''), \
            mock.patch.object(ctx_guard.session_api, 'keys'), mock.patch.object(ctx_guard.session_api, 'send'), \
            mock.patch('os.kill', kill), mock.patch('time.sleep', lambda s: None):
        ctx_guard.send_restart('%9', '123', 'claude --resume x')
    assert events == ['dropped: 1 background subagent(s) or shell(s) started while waiting', 'type /exit',
                      'give_up'], events
    assert live == [], live
    # the draft check no longer overwrites the stale callback (it was `seen, stale = draft_stale(...)`)
    src = open(ctx_guard.__file__).read()
    assert 'seen, stale = draft_stale' not in src


def test_park_and_idle_compact_wait_for_background_work():
    # owner 2026-12-02 (task stoppage): /clear (park) and the idle /compact are housekeeping; they never act
    # while a background subagent, shell or monitor runs, counted again right before typing
    events, live = [], [1, 0, 1, 0, 0]            # wait, at typing 1 (drop), outer 0, at typing 0
    def typed(pane, text, what, stale=None, **k):
        why = stale() if stale else None
        events.append(('dropped: ' + why) if why else 'type ' + text)
        return None if why else True
    with mock.patch.object(ctx_guard, 'live_work', lambda t: live.pop(0) if live else 0), \
            mock.patch.object(ctx_guard, 'type_when_idle', typed), \
            mock.patch.object(ctx_guard, 'clog', lambda *a: None), mock.patch('time.sleep', lambda s: None):
        assert ctx_guard.type_after_live_work('%9', '/clear', '/clear', 't.jsonl') is True
    assert events == ['dropped: 1 background subagent(s) or shell(s) started while waiting', 'type /clear'], events
    assert live == [], live
    # idle watch: idle long enough, but a background shell runs -> waits, never types; quits at its life limit
    st, clock, typed2 = tempfile.mkdtemp(), [1e9], []
    def tick(s):
        clock[0] += s
    with mock.patch.object(ctx_guard, 'STATE', st), mock.patch.object(ctx_guard, 'PARKED', os.path.join(st, 'p')), \
            mock.patch.object(ctx_guard, 'clog', lambda *a: None), \
            mock.patch.object(ctx_guard, '_claim_idle_watch', lambda s: None), \
            mock.patch.object(ctx_guard, '_idle_watch_owner', lambda: 0), \
            mock.patch.object(ctx_guard, 'pane_runs_claude', lambda p: True), \
            mock.patch.object(ctx_guard, 'idle_minutes', lambda t: 999), \
            mock.patch.object(ctx_guard, 'idle_update_restart', lambda p, t: False), \
            mock.patch.object(ctx_guard, 'turn_idle', lambda: True), \
            mock.patch.object(ctx_guard, 'read_epoch', lambda f: 0), \
            mock.patch.object(ctx_guard, 'live_work', lambda t: 1), \
            mock.patch.object(ctx_guard, 'type_when_idle', lambda *a, **k: typed2.append(a) or True):
        tj = os.path.join(st, 't.jsonl')
        open(tj, 'w').close()
        assert ctx_guard.idle_watch('%9', tj, wait=tick, now=lambda: clock[0]) == 0
    assert typed2 == [] and clock[0] > 1e9 + ctx_guard.IDLE_WATCH_LIFE, (typed2, clock)


def test_restart_helper_is_single_and_never_types_into_claude():
    # 2026-11-20 22:12: two restart helpers both typed the resume command; the second sat in the input line
    st = tempfile.mkdtemp()
    killed, logged = [], []
    real_open = open
    def fake_open(p, *a, **k):
        if str(p).startswith('/proc/'):
            return io.BytesIO(b'python3\x00ctx_guard.py\x00sendrestart\x00%9' if p == '/proc/4242/cmdline'
                              else b'bash\x00')
        return real_open(p, *a, **k)
    with mock.patch.object(ctx_guard, 'STATE', st), mock.patch.object(ctx_guard, 'clog', logged.append), \
            mock.patch('os.kill', lambda pid, sig: killed.append(pid)), mock.patch('builtins.open', fake_open):
        real_open(os.path.join(st, 'restart_pending'), 'w').write('4242\n')
        lock = ctx_guard.claim_restart()
        assert killed == [4242], killed
        assert real_open(lock).read().strip() == str(os.getpid())
        real_open(lock, 'w').write('4343\n')          # an unrelated process under the old pid: left alone
        ctx_guard.claim_restart()
        assert killed == [4242], killed
        ctx_guard.release_restart(lock)
        assert not os.path.exists(lock)
    events = []
    def kill(pid, sig):
        raise OSError('gone')
    with mock.patch.object(ctx_guard, 'agents_live', lambda: 0), \
            mock.patch.object(ctx_guard, 'type_when_idle', lambda *a, **k: events.append('type ' + a[1]) or True), \
            mock.patch.object(ctx_guard, 'pane_real', lambda p: True), \
            mock.patch.object(ctx_guard, 'pane_command', lambda p: 'claude'), \
            mock.patch.object(ctx_guard, 'give_up', lambda *a: events.append('give_up ' + a[2])), \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard.session_api, 'keys') as keys, \
            mock.patch.object(ctx_guard.session_api, 'send') as send, \
            mock.patch('os.kill', kill), mock.patch('time.sleep', lambda s: None):
        assert ctx_guard.send_restart('%9', '123', 'claude --resume x') == 1
    assert events == ['type /exit', 'give_up Claude Code already running in the pane (claude)'], events
    keys.assert_not_called()
    send.assert_not_called()
    assert not os.path.exists(os.path.join(st, 'restart_pending'))


def test_parked_session_may_only_unpark():
    # owner 2026-11-20: two projects started work while still parked
    path = os.path.join(tempfile.mkdtemp(), 'parked')
    bash = lambda c: {'tool_name': 'Bash', 'tool_input': {'command': c}}
    with mock.patch.object(ctx_guard, 'PARKED', path):
        assert ctx_guard.parked_block(bash('git status')) == ''
        open(path, 'w').write('0\n')
        assert ctx_guard.parked_block(bash('git status')).startswith('PARKED')
        assert ctx_guard.parked_block({'tool_name': 'Read', 'tool_input': {'file_path': '/x'}})
        assert ctx_guard.parked_block({'tool_name': 'Agent', 'tool_input': {}})
        for ok in ('./hx unpark', 'cd /r && ./hx unpark', './hx status', '/r/hx park --until "2026-11-27 04:00"',
                   'cd /r && ./hx unpark 2>&1 | tail -3', './hx status | head -n 5', './hx unpark 2>&1'):
            assert ctx_guard.parked_block(bash(ok)) == '', ok
        # 1.0.217 (a project ticket): read commands after ./hx unpark in the same call pass
        for ok in ('./hx unpark 2>&1 | tail -5; grep -n "CP" docs/RESUME.md', './hx unpark && tail -40 docs/RESUME.md'):
            assert ctx_guard.parked_block(bash(ok)) == '', ok
        # 1.0.244 (a project ticket): a leading `cd <dir>;` works like `cd <dir> &&`
        for ok in ('cd /srv/example-project; ./hx unpark 2>&1 | tail -2', 'cd /r; ./hx unpark; tail -40 docs/RESUME.md'):
            assert ctx_guard.parked_block(bash(ok)) == '', ok
        for bad in ('cd /r; rm x', 'cd /r; ./hx unpark; rm x', 'cd /r; cd /s; ./hx unpark'):
            assert ctx_guard.parked_block(bash(bad)), bad
        for bad in ('./hx unpark | sh', './hx unpark 2>&1 | tail -3; rm x', './hx unpark | tail -3 | sh',
                    'grep x y; ./hx unpark', './hx unpark; tail x > y', './hx status; grep x y'):
            assert ctx_guard.parked_block(bash(bad)), bad
        assert ctx_guard.parked_block({'tool_name': 'Skill', 'tool_input': {'skill': 'unpark'}}) == ''
        assert ctx_guard.parked_block(bash('./hx unparkx; rm -rf x'))
        assert ctx_guard.parked_block(bash('./hx unpark; git commit -am x'))
        assert ctx_guard.parked_block(bash('./hx status && make'))
        # owner 2026-11-24: a parked a project session was told by the update prompt to run update and verify,
        # and the park guard refused both
        for ok in ('./hx update 2>&1 | tail -5; ./hx verify 2>&1 | tail -5', './hx update && ./hx verify',
                   'cd /r && ./hx update 2>&1 | tail -5 && ./hx verify', './hx verify',
                   # 1.0.312 (ticket 20261203-065050): the fix-released chain
                   'cd /r && ./hx update && ./hx verify && ./hx harness-bug status --clear'):
            assert ctx_guard.parked_block(bash(ok)) == '', ok
        for bad in ('./hx update && ./hx harness-bug status; rm x', './hx harness-bug status && make'):
            assert ctx_guard.parked_block(bash(bad)), bad
        for bad in ('./hx update; make', 'make; ./hx verify', './hx verify && cd /r', './hx update;; ./hx verify',
                    './hx update || rm x', '$(touch${IFS}/tmp/pwn)/hx status', '`touch x`/hx verify',
                    '>/tmp/x/hx status'):
            assert ctx_guard.parked_block(bash(bad)), bad
        open(path, 'w').write('1000\n')            # a timed park whose wake time has passed
        assert ctx_guard.parked_block(bash('git status')) == ''
        open(path, 'w').write('4000000000\n')
        assert ctx_guard.parked_block(bash('git status'))


def test_freeze_blocks_work_outside_the_harness_repo():
    # owner 2026-11-24: a project showed FROZEN yet kept editing with plain Bash and python
    import freeze
    d = tempfile.mkdtemp()
    lock = os.path.join(d, 'freeze.json')
    bash = lambda c: {'tool_name': 'Bash', 'tool_input': {'command': c}}
    resume = os.path.join(d, 'RESUME.md')
    with mock.patch.object(freeze, 'LOCK', lock), mock.patch.object(ctx_guard, 'is_home', lambda root=None: False), \
            mock.patch.object(ctx_guard, 'RESUME', resume), mock.patch.dict(ctx_guard.CONFIG, {'resume': ''}):
        assert ctx_guard.frozen_block(bash('python3 train.py')) == ''
        freeze.freeze('test')
        assert ctx_guard.frozen_block(bash('python3 train.py')).startswith('HARNESS FREEZE')
        for ok in ('./hx status', './hx park', 'cd /r && ./hx update 2>&1 | tail -3', './hx verify', './hx freeze status',
                   './hx harness-bug "t" --detail "d"', './hx codex status', './hx route scout "q" X', 'git status',
                   'git log --oneline -5 | head', 'ls -la | grep x', 'grep -rn foo src 2>/dev/null | head',
                   'find . -name "*.py" | head', 'cat a.txt', 'md5sum a b',
                   'git status >/dev/null; echo ok', 'grep x f 2>/dev/null|head', 'grep "a|b;c>d" f',
                   'ls 2>&1 | tail -3', '%s/hx status' % ctx_guard.ROOT):
            assert ctx_guard.frozen_block(bash(ok)) == '', ok
        for bad in ('python3 x.py', 'echo x > f', 'cat a > b', 'git commit -am x', 'git status; rm -rf x',
                    'ls && make', './hx route run "s" --test t', './hx codex add --mode plan', './hx unfreeze',
                    'find . -delete', 'cat $(ls)', 'sed -i s/a/b/ f', 'ls | sh', 'echo `rm x`', 'tee f',
                    'ls & python3 x.py', 'cat x &rm -rf d', 'find . -fprintf f %p', 'find . -fprint0 f',
                    'git diff --output=f', 'git log --output f', 'git grep -Ovim x', 'uniq a b', 'rg --pre sh x',
                    './evil/hx park', 'hx park', 'cat (x)', 'cat <f', 'echo a#b; touch /tmp/x'):
            assert ctx_guard.frozen_block(bash(bad)), bad
        assert ctx_guard.frozen_block(bash('echo "- CP1a x" >> %s' % resume)) == ''
        assert ctx_guard.frozen_block({'tool_name': 'Edit', 'tool_input': {'file_path': resume}}) == ''
        assert ctx_guard.frozen_block({'tool_name': 'Edit', 'tool_input': {'file_path': resume}, 'agent_id': 'a'})
        assert ctx_guard.frozen_block({'tool_name': 'Write', 'tool_input': {'file_path': os.path.join(d, 'x.py')}})
        assert ctx_guard.frozen_block({'tool_name': 'Agent', 'tool_input': {}})
        assert ctx_guard.frozen_block({'tool_name': 'Read', 'tool_input': {'file_path': '/x'}}) == ''
        assert ctx_guard.frozen_block({'tool_name': 'Skill', 'tool_input': {'skill': 'checkpoint'}}) == ''
        assert ctx_guard.frozen_block({'tool_name': 'Skill', 'tool_input': {'skill': 'codex'}})
        with mock.patch.object(ctx_guard, 'is_home', lambda root=None: True):
            assert ctx_guard.frozen_block(bash('python3 x.py')) == ''
        open(lock, 'w').write('{broken')
        assert ctx_guard.frozen_block(bash('python3 x.py'))
        freeze.unfreeze()
        assert ctx_guard.frozen_block(bash('python3 x.py')) == ''


def test_park_note_is_short_and_keeps_its_instructions():
    path = os.path.join(tempfile.mkdtemp(), 'parked')
    with mock.patch.object(ctx_guard, 'PARKED', path):
        open(path, 'w').write('1900000000\n')
        timed = ctx_guard.park_note(usage=None)
        open(path, 'w').write('0\n')
        untimed = ctx_guard.park_note(usage=None)
        full = ctx_guard.park_note(usage=lambda: (95, 20))
        room = ctx_guard.park_note(usage=lambda: (9, 20))
    assert timed.startswith('PARKED until '), timed
    # 60% of 294 and 260, plus the park date, usage line and pending.md relay note
    assert len(timed) <= 312 and len(untimed) <= 294, (len(timed), len(untimed))
    assert 'week 20%' in full and 'offer ./hx unpark' not in full, full
    assert 'Room again: offer ./hx unpark.' in room and len(room) <= 332, (len(room), room)
    for note in (timed, untimed):
        for word in ('no work', 'answer the owner in one line', './hx unpark', 'pending.md'):
            assert word in note.lower(), (word, note)


def test_long_wait_line_and_choice_are_short_and_identical_in_both_scripts():
    state = tempfile.mkdtemp()
    now = 1800000000
    queue = {'limit': {'until': now + 7200, 'at': now - 5}, 'tasks': {'t1': {'id': 'cx-7', 'state': 'READY'}}}
    with open(os.path.join(state, 'queue.json'), 'w') as f:
        json.dump(queue, f)
    with mock.patch('time.time', return_value=float(now)), mock.patch.dict(os.environ, HARNESS_CODEX_STATE=state, TMUX_PANE="%9"), \
            mock.patch.object(ctx_guard, 'CONFIG', {}), mock.patch.object(codex_delegate, 'LONG_WAIT_S', 3600):
        mine, at = ctx_guard.codex_long_wait()
        theirs = codex_delegate.long_wait_note(queue)
    assert at == now - 5 and mine == theirs, (at, mine, theirs)
    assert ctx_guard.CODEX_WAIT_CHOICE == codex_delegate.CODEX_WAIT_CHOICE
    stamp = ctx_guard.datetime.fromtimestamp(now + 7200).strftime('%Y-%m-%d %H:%M')
    for word in ('LONG CODEX WAIT', stamp, '120 min', 'cx-7', './hx compact --codex-wait', 'plain ./hx compact'):
        assert word in mine, (word, mine)
    assert len(ctx_guard.CODEX_WAIT_CHOICE) <= 126, len(ctx_guard.CODEX_WAIT_CHOICE)   # 60% of 211
    assert len(mine) <= 261, len(mine)                                                # 60% of 435


def _ticket(directory, tid, title, status, **extra):
    path = os.path.join(directory, tid + '.md')
    headers = dict({'status': status, 'project': 'demo'}, **extra)
    with open(path, 'w') as f:
        f.write('# %s\n%s\n\nThe detail line.\nSecond line.\n' % (title, '\n'.join('%s: %s' % kv for kv in headers.items())))
    return path


def test_read_ticket_parses_title_headers_detail_and_id():
    d = tempfile.mkdtemp()
    path = _ticket(d, '20261120-demo-1', 'Hook crashes', 'fixed', fixed_in='1.2.3')
    t = ctx_guard.read_ticket(path)
    assert t['title'] == 'Hook crashes' and t['status'] == 'fixed' and t['project'] == 'demo', t
    assert t['fixed_in'] == '1.2.3' and t['id'] == '20261120-demo-1', t
    assert t['detail'] == 'The detail line.\nSecond line.', t
    assert ctx_guard.read_ticket(os.path.join(d, 'missing.md')) == {}


def test_inbox_note_is_empty_outside_home_and_lists_only_open_tickets_in_home():
    plain = tempfile.mkdtemp()
    assert ctx_guard.inbox_note(plain) == ''
    home = tempfile.mkdtemp()
    open(os.path.join(home, 'install.py'), 'w').close()
    os.makedirs(os.path.join(home, 'templates', 'harness'))
    inbox = os.path.join(home, 'docs', 'inbox')
    os.makedirs(inbox)
    assert ctx_guard.inbox_note(home) == ''
    _ticket(inbox, 'aaa-open-1', 'Open bug title', 'open')
    _ticket(inbox, 'bbb-done-2', 'Done bug title', 'fixed')
    note = ctx_guard.inbox_note(home)
    assert note.startswith('HARNESS INBOX: 1 open harness bug(s)'), note
    assert 'aaa-open-1' in note and 'Open bug title' in note and 'bbb-done-2' not in note, note


def test_wait_note_is_empty_without_a_wait_file_then_waiting_then_released():
    state = tempfile.mkdtemp()
    assert ctx_guard.wait_note(state) == ''
    d = tempfile.mkdtemp()
    path = _ticket(d, 'tk-1', 'Broken thing', 'open')
    open(os.path.join(state, 'harness_wait'), 'w').write(path + '\n')
    waiting = ctx_guard.wait_note(state)
    assert waiting.startswith('WAITING FOR HARNESS FIX: Broken thing ('), waiting
    assert path in waiting, waiting
    _ticket(d, 'tk-1', 'Broken thing', 'fixed', fixed_in='2.0.0')
    released = ctx_guard.wait_note(state)
    assert released.startswith('HARNESS FIX RELEASED: Broken thing in 2.0.0.'), released
    open(os.path.join(state, 'harness_wait'), 'w').write(os.path.join(d, 'gone.md') + '\n')
    assert ctx_guard.wait_note(state).startswith('WAITING FOR HARNESS FIX: gone ('), ctx_guard.wait_note(state)


def test_prompt_mode_carries_the_wait_note():
    with _fresh_notes():
        out = _hook('prompt', wait_note=lambda: 'WAITING FOR HARNESS FIX: x')
    assert 'WAITING FOR HARNESS FIX: x' in out, out


def test_nudge_mode_types_the_file_text_and_deletes_it_or_fails_on_a_missing_file():
    d = tempfile.mkdtemp()
    path = os.path.join(d, 'nudge.txt')
    open(path, 'w').write('fix released, run ./hx update')
    with mock.patch.object(ctx_guard, 'note_when_idle', return_value=True) as typed, \
            mock.patch.object(sys, 'argv', ['ctx_guard.py', 'nudge', '%9', path]):
        rc = ctx_guard.main()
    assert rc == 0 and typed.call_args_list == [mock.call('%9', 'fix released, run ./hx update', 'harness bug nudge')]
    assert not os.path.exists(path)
    err = io.StringIO()
    with mock.patch.object(ctx_guard, 'note_when_idle', return_value=True) as typed, \
            mock.patch.object(sys, 'argv', ['ctx_guard.py', 'nudge', '%9', os.path.join(d, 'none.txt')]), \
            contextlib.redirect_stderr(err):
        rc = ctx_guard.main()
    assert rc == 1 and not typed.called and err.getvalue().strip(), (rc, err.getvalue())



def test_nudge_mode_for_a_route_pause_skips_typing_once_the_pause_is_answered():
    d = tempfile.mkdtemp()
    path, pause = os.path.join(d, 'wake.txt'), os.path.join(d, 'pause.json')
    open(path, 'w').write('ROUTE PAUSED: run r1')
    json.dump({'status': 'paused'}, open(pause, 'w'))
    with mock.patch.object(ctx_guard, 'type_when_idle', return_value=True) as typed, \
            mock.patch.object(sys, 'argv', ['ctx_guard.py', 'nudge', '%9', path, 'route pause r1', pause]):
        assert ctx_guard.main() == 0
    (pane, text, what), kw = typed.call_args
    assert (pane, text, what, kw['wait']) == ('%9', 'ROUTE PAUSED: run r1', 'route pause r1', 6 * 3600)
    assert kw['stale']() is None
    json.dump({'status': 'approved'}, open(pause, 'w'))
    assert 'answered' in kw['stale']()

@contextlib.contextmanager
def _note_root(root):
    """ROOT is a temp dir and the session is not quiet. Yields a function that reads its pending.md."""
    with mock.patch.object(ctx_guard, 'ROOT', root), mock.patch.object(ctx_guard, '_quiet_session', return_value=False):
        yield lambda: ctx_guard._announce_mod().take_pending(root)


def test_route_done_types_after_the_grace_unless_a_turn_ran_and_logs_each_nudge_for_status():
    # Acme 2026-12-04 201939: a nohup route run ended with no waiter armed; nothing woke the session
    d = tempfile.mkdtemp()
    turn, typed_at, log = os.path.join(d, 'turn_state'), os.path.join(d, 'rdt'), os.path.join(d, 'nudges.log')
    queue = os.path.join(d, 'queue')
    open(turn, 'w').write('idle 1\n')
    os.utime(turn, (time.time() - 50, time.time() - 50))
    env = {'HARNESS_ROUTE_DONE_GRACE': '0'}
    with mock.patch.object(ctx_guard, 'TURN_STATE', turn), mock.patch.object(ctx_guard, 'ROUTE_DONE_TYPED', typed_at), \
            mock.patch.object(ctx_guard, 'ROUTE_DONE_QUEUE', queue), \
            mock.patch.object(ctx_guard, 'NUDGE_LOG', log), mock.patch.dict(os.environ, env), \
            _note_root(d) as pending:
        got_r7 = {}

        def send_r7(pane, text, what, wait=None, stale=None):
            got_r7['args'] = (pane, what, callable(text))
            got_r7['before'] = pending()
            got_r7['wake'] = text()
            return True
        with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=send_r7):
            assert ctx_guard.route_done('%9', 'ROUTE DONE: run r7', 'route done r7', time.time() - 5) == 0
        assert got_r7['args'] == ('%9', 'route done r7', True) and got_r7['before'] == '', got_r7
        assert got_r7['wake'] == 'hx: 1 note pending', got_r7
        assert '[route done r7] ROUTE DONE: run r7\n' in pending(), pending()
        assert os.path.exists(typed_at) and os.listdir(queue) == []     # its queue entry is gone once done
    with mock.patch.object(ctx_guard, 'TURN_STATE', turn), mock.patch.object(ctx_guard, 'ROUTE_DONE_TYPED', typed_at), \
            mock.patch.object(ctx_guard, 'ROUTE_DONE_QUEUE', queue), \
            mock.patch.object(ctx_guard, 'NUDGE_LOG', log), mock.patch.dict(os.environ, env), \
            _note_root(d) as pending:
        seen = {}

        def fake_type(pane, text, what, wait=None, stale=None):
            seen['stale'] = stale()
            os.utime(typed_at, (time.time() - 100, time.time() - 100))
            open(turn, 'w').write('idle 2\n')                   # a waiter's turn ran after the run ended
            seen['turn'] = stale()
            seen['pending_while_waiting'] = pending()
            os.utime(typed_at, None)                             # ... but that turn was another ROUTE DONE prompt
            seen['done'] = stale()
            seen['text'] = text()
            return None
        with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=fake_type):
            open(turn, 'w').write('idle 1\n')
            os.utime(turn, (time.time() - 50, time.time() - 50))
            ctx_guard.route_done('%9', 'ROUTE DONE: run r8', 'route done r8', time.time() - 5)
        assert seen['stale'] is None and 'a turn ran' in seen['turn'] and seen['done'] is None, seen
        assert 'run r8' not in seen['pending_while_waiting'], seen      # not queued before waiting finishes
        assert seen['text'] == 'hx: 2 notes pending', seen               # r7's note was not delivered yet
        assert '[route done r8] ROUTE DONE: run r8\n' in pending(), pending()
        lines = ctx_guard.nudge_lines()
    assert len(lines) == 2 and lines[0].endswith('route done r7: typed') and 'route done r8: dropped' in lines[1], lines
    path = os.path.join(d, 'done.txt')
    open(path, 'w').write('ROUTE DONE: run r9')
    with mock.patch.object(ctx_guard, 'route_done', return_value=0) as rd, \
            mock.patch.object(sys, 'argv', ['ctx_guard.py', 'routedone', '%9', path, 'route done r9', '123.5',
                                            '/r/report.json']):
        assert ctx_guard.main() == 0
    assert rd.call_args == mock.call('%9', 'ROUTE DONE: run r9', 'route done r9', 123.5, '/r/report.json')
    assert not os.path.exists(path)


def test_route_done_drops_applied_runs_and_sends_queued_notices_as_one_prompt():
    # 20261210-102912: three detached runs ended together; the session's own waiter applied all
    # three, then the ROUTE DONE notices still came one per turn end, 10+ minutes late
    d = tempfile.mkdtemp()
    turn, typed_at, log = os.path.join(d, 'turn_state'), os.path.join(d, 'rdt'), os.path.join(d, 'nudges.log')
    queue = os.path.join(d, 'queue')
    os.makedirs(queue)
    reports = {}
    for run, applied in (('r1', False), ('r2', True), ('r3', False)):
        reports[run] = os.path.join(d, run + '.json')
        json.dump({'run': run, 'applied': applied}, open(reports[run], 'w'))
    open(turn, 'w').write('idle 1\n')
    os.utime(turn, (time.time() - 50, time.time() - 50))
    env = {'HARNESS_ROUTE_DONE_GRACE': '0'}
    patches = lambda: (mock.patch.object(ctx_guard, 'TURN_STATE', turn),
                       mock.patch.object(ctx_guard, 'ROUTE_DONE_TYPED', typed_at),
                       mock.patch.object(ctx_guard, 'ROUTE_DONE_QUEUE', queue),
                       mock.patch.object(ctx_guard, 'NUDGE_LOG', log), mock.patch.dict(os.environ, env))
    # r2 is already applied: its own helper drops it
    got = {}

    def check(pane, text, what, wait=None, stale=None):
        got[what] = stale()
        return None
    p = patches()
    with p[0], p[1], p[2], p[3], p[4], mock.patch.object(ctx_guard, 'note_when_idle', side_effect=check):
        ctx_guard.route_done('%9', 'ROUTE DONE: run r2', 'route done r2', time.time() - 5, reports['r2'])
    assert got['route done r2'] == 'the run is already marked applied', got
    # r3 and r2 wait in the queue (r2 queued by a helper that has not checked yet); r1's helper types first and
    # sends r1 and r3 in one prompt, skipping applied r2; r3's helper then finds its entry gone and drops
    for run in ('r3', 'r2'):
        json.dump({'text': 'ROUTE DONE: run ' + run, 'what': 'route done ' + run, 'report': reports[run]},
                  open(os.path.join(queue, '0-%s.json' % run), 'w'))
    # a dropped prompt (r2 again, applied) leaves the other runs' entries in the queue and writes no note
    p = patches()
    with p[0], p[1], p[2], mock.patch.object(ctx_guard, 'NUDGE_LOG', os.path.join(d, 'other.log')), p[4], \
            _note_root(d) as pending, mock.patch.object(ctx_guard, 'type_when_idle') as typed:
        ctx_guard.route_done('%9', 'ROUTE DONE: run r2', 'route done r2', time.time() - 5, reports['r2'])
        assert not typed.called and pending() == '', pending()
    assert sorted(os.listdir(queue)) == ['0-r2.json', '0-r3.json'], os.listdir(queue)
    # an owner turn starting while type_when_idle waits suppresses r1 without draining other entries or queueing
    p = patches()
    with p[0], p[1], p[2], mock.patch.object(ctx_guard, 'NUDGE_LOG', os.path.join(d, 'other.log')), p[4], \
            _note_root(d) as pending:
        def turn_while_waiting(pane, text, what, wait=None, stale=None):
            assert pending() == '' and len(os.listdir(queue)) == 3
            open(turn, 'w').write('idle 2\n')
            assert 'a turn ran' in stale()
            return None
        with mock.patch.object(ctx_guard, 'type_when_idle', side_effect=turn_while_waiting):
            ctx_guard.route_done('%9', 'ROUTE DONE: run r1', 'route done r1', time.time() - 5, reports['r1'])
        assert pending() == '', pending()
    assert sorted(os.listdir(queue)) == ['0-r2.json', '0-r3.json'], os.listdir(queue)
    open(turn, 'w').write('idle 1\n')
    os.utime(turn, (time.time() - 50, time.time() - 50))
    sent = {}

    def first(pane, text, what, wait=None, stale=None):
        assert stale() is None and pending() == ''
        assert len(os.listdir(queue)) == 3                              # queue not drained until typing time
        sent['wake'] = text()
        return True
    p = patches()
    with p[0], p[1], p[2], p[3], p[4], _note_root(d) as pending, \
            mock.patch.object(ctx_guard, 'type_when_idle', side_effect=first):
        ctx_guard.route_done('%9', 'ROUTE DONE: run r1', 'route done r1', time.time() - 5, reports['r1'])
        sent['text'] = pending()
    assert sent['wake'] == 'hx: 1 note pending', sent
    assert '[route done r1] 2 detached route runs ended. ' in sent['text'], sent
    assert 'run r3' in sent['text'] and 'run r1' in sent['text'] and 'run r2' not in sent['text'], sent
    assert os.listdir(queue) == [], os.listdir(queue)
    # a run that finishes while type_when_idle waits is included in the batch at typing time
    late_dir = tempfile.mkdtemp()
    late_sent = {}

    def join_while_waiting(pane, text, what, wait=None, stale=None):
        json.dump({'text': 'ROUTE DONE: run r4', 'what': 'route done r4', 'report': ''},
                  open(os.path.join(queue, '9-r4.json'), 'w'))
        late_sent['wake'] = text()
        return True
    p = patches()
    with p[0], p[1], p[2], mock.patch.object(ctx_guard, 'NUDGE_LOG', os.path.join(d, 'other.log')), p[4], \
            _note_root(late_dir) as late_pending, \
            mock.patch.object(ctx_guard, 'type_when_idle', side_effect=join_while_waiting):
        ctx_guard.route_done('%9', 'ROUTE DONE: run r1', 'route done r1', time.time() - 5, reports['r1'])
        late_sent['text'] = late_pending()
    assert late_sent['wake'] == 'hx: 1 note pending', late_sent
    assert '[route done r1] 2 detached route runs ended. ' in late_sent['text'] and 'run r4' in late_sent['text'], late_sent
    assert os.listdir(queue) == [], os.listdir(queue)
    got.clear()
    # a helper whose entry another helper already sent: its entry is removed while waiting before its check

    def gone(pane, text, what, wait=None, stale=None):
        for n in os.listdir(queue):
            os.remove(os.path.join(queue, n))
        got[what] = stale()
        return None
    p = patches()
    with p[0], p[1], p[2], p[3], p[4], _note_root(d) as pending, \
            mock.patch.object(ctx_guard, 'type_when_idle', side_effect=gone):
        before_gone = pending()
        ctx_guard.route_done('%9', 'ROUTE DONE: run r3', 'route done r3', time.time() - 5, reports['r3'])
        assert pending() == before_gone, pending()
    assert got['route done r3'] == 'sent with another ROUTE DONE prompt', got
    lines = open(log).read().splitlines()
    assert sum('dropped' in l for l in lines) == 2 and sum('typed' in l for l in lines) == 1, lines


def test_stall_nudge_types_once_per_checkpoint_next_step_only_when_nothing_will_wake_the_session():
    # Acme 2026-12-04 201939 (c), owner said yes: an idle session with work queued gets one STALL prompt
    d = tempfile.mkdtemp()
    resume, nudged, log, t = (os.path.join(d, n) for n in ('RESUME.md', 'sn', 'nudges.log', 't.jsonl'))
    open(t, 'w').write(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'text', 'text': 'Started the run.'}]}}) + '\n')
    open(resume, 'w').write('# R\n## CP1 old\n- Next: x\n## CP2 slice 2\n- did a\n- Next: apply run r5\n')
    assert ctx_guard.cp_next('## CP3\n- Next: a\n- 21:00 amendment: b done. Next: c') == 'c'
    patches = (mock.patch.object(ctx_guard, 'RESUME', resume), mock.patch.object(ctx_guard, 'STALL_NUDGED', nudged),
               mock.patch.object(ctx_guard, 'NUDGE_LOG', log), mock.patch.object(ctx_guard, 'PARKED', os.path.join(d, 'pk')),
               mock.patch.object(ctx_guard, 'wait_note', return_value=''),
               mock.patch.object(ctx_guard, '_helper_waiting', return_value=False),
               mock.patch.object(ctx_guard, 'live_work', return_value=0),
               mock.patch.object(ctx_guard, 'idle_minutes', return_value=9))
    with contextlib.ExitStack() as st:
        for p in patches:
            st.enter_context(p)
        pending = st.enter_context(_note_root(d))
        typed = st.enter_context(mock.patch.object(ctx_guard, 'type_when_idle', return_value=True))
        assert ctx_guard.stall_reason(t) is None
        assert ctx_guard.stall_nudge('%9', t, 5) is True
        (pane, text, what), kw = typed.call_args
        assert pane == '%9' and what == 'stall nudge' and text == 'hx: 1 note pending', text
        assert '[stall nudge] STALL: ' in pending() and 'Next: apply run r5' in pending() and 'CP2' in pending()
        assert kw['stale']() is None
        assert 'already typed' in ctx_guard.stall_reason(t)          # once per checkpoint Next step
        assert ctx_guard.stall_nudge('%9', t, 5) is False and typed.call_count == 1
        with open(resume, 'a') as f:
            f.write('- 22:00 amendment: r5 applied. Next: run slice 3\n')
        assert ctx_guard.stall_reason(t) is None                     # a new Next step may be nudged again
        for nxt in ('nothing queued; wait for the owner (tell them about (c))', "the owner's decision on X", 'none'):
            with open(resume, 'a') as f:
                f.write('- Next: %s\n' % nxt)
            assert 'waits for the owner' in ctx_guard.stall_reason(t), nxt
        with open(resume, 'a') as f:
            f.write('- Next: run slice 3\n')
        open(t, 'a').write(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'text', 'text': 'Do you want it?'}]}}) + '\n')
        assert 'asks the owner' in ctx_guard.stall_reason(t)
        open(t, 'a').write(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'text', 'text': 'Waiting.'}]}}) + '\n')
        assert ctx_guard.stall_reason(t) is None
        with mock.patch.object(ctx_guard, 'live_work', return_value=1):
            assert 'background' in ctx_guard.stall_reason(t)
        with mock.patch.object(ctx_guard, 'wait_note', return_value='WAITING FOR HARNESS FIX'):
            assert 'harness fix' in ctx_guard.stall_reason(t)
        open(os.path.join(d, 'pk'), 'w').write('1')
        assert 'parked' in ctx_guard.stall_reason(t)
        os.remove(os.path.join(d, 'pk'))
        with mock.patch.object(ctx_guard, 'idle_minutes', return_value=1):
            assert 'active again' in kw['stale']()
        lines = ctx_guard.nudge_lines()
    assert len(lines) == 1 and 'stall nudge: typed' in lines[0], lines
    # the idle watchdog runs the check once, at stall_nudge_min, before its compaction deadline
    with mock.patch.object(ctx_guard, '_claim_idle_watch'), mock.patch.object(ctx_guard, '_idle_watch_owner', return_value=os.getpid()), \
            mock.patch.object(ctx_guard, 'PARKED', os.path.join(d, 'pk')), mock.patch.object(ctx_guard, 'pane_runs_claude', return_value=True), \
            mock.patch.object(ctx_guard, 'idle_update_restart', return_value=False), mock.patch.object(ctx_guard, 'turn_idle', return_value=True), \
            mock.patch.object(ctx_guard, 'idle_minutes', return_value=6), \
            mock.patch.object(ctx_guard, 'stall_nudge', return_value=True) as sn:
        assert ctx_guard.idle_watch('%9', t, wait=lambda s: None) == 0
    assert sn.call_args == mock.call('%9', t, 5)
    with mock.patch.dict(ctx_guard.CONFIG, {'stall_nudge': False}), mock.patch.object(ctx_guard, '_claim_idle_watch'), \
            mock.patch.object(ctx_guard, '_idle_watch_owner', return_value=os.getpid()), \
            mock.patch.object(ctx_guard, 'PARKED', os.path.join(d, 'pk')), mock.patch.object(ctx_guard, 'pane_runs_claude', return_value=True), \
            mock.patch.object(ctx_guard, 'idle_update_restart', return_value=False), mock.patch.object(ctx_guard, 'turn_idle', return_value=False), \
            mock.patch.object(ctx_guard, 'idle_minutes', return_value=60), \
            mock.patch.object(ctx_guard, 'stall_nudge') as sn:
        ctx_guard.idle_watch('%9', t, wait=lambda s: None)
    assert not sn.called


def test_live_model_follows_a_model_switch_in_the_transcript():
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    rows = [{'type': 'assistant', 'message': {'model': 'claude-opus-5-5', 'content': []}},
            {'type': 'assistant', 'message': {'model': 'claude-fable-5-2', 'content': []}},
            {'type': 'assistant', 'isSidechain': True, 'message': {'model': 'claude-haiku-5-5'}},
            {'type': 'assistant', 'message': {'model': '<synthetic>', 'content': []}}]
    with open(t, 'w') as f:
        f.write('\n'.join(json.dumps(r, separators=(',', ':')) for r in rows) + '\n')
    assert ctx_guard.transcript_model(t) == 'claude-fable-5-2'
    assert ctx_guard.transcript_model(os.path.join(d, 'missing')) == ''
    p = {'session_id': 'livemodel1', 'transcript_path': t}
    ctx_guard.write_session_record(p, ctx=1000)
    rec = json.load(open(os.path.join(ctx_guard.STATE, 'sessions', 'livemodel1.json')))
    assert rec['model'] == 'claude-fable-5-2'
    ctx_guard.write_session_record(dict(p, model={'id': 'claude-opus-5-5'}), ctx=1000)   # a hook's own value wins
    rec = json.load(open(os.path.join(ctx_guard.STATE, 'sessions', 'livemodel1.json')))
    assert rec['model'] == 'claude-opus-5-5'
    with mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': ctx_guard.STATE}):
        assert codex_delegate.live_session_model() == 'claude-opus-5-5'
        assert codex_delegate.session_model('') == 'claude-opus-5-5'
        assert codex_delegate.session_model('sonnet') == 'sonnet'


def test_model_switch_blocks_the_next_prompt_once():
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    big = {'input_tokens': 10, 'cache_read_input_tokens': 90000, 'cache_creation_input_tokens': 0, 'output_tokens': 5}
    reply = {'type': 'assistant', 'message': {'model': 'claude-opus-5-5', 'usage': big, 'content': []}}
    cmd = {'type': 'user', 'uuid': 'u1', 'message': {'role': 'user', 'content':
           '<command-name>/model</command-name>\n<command-message>model</command-message>\n<command-args>fable</command-args>'}}
    out = {'type': 'user', 'uuid': 'u2', 'message': {'role': 'user', 'content':
           '<local-command-stdout>Set model to `Fable 5.2` and saved as your default\x1b[2m\x1b[22m</local-command-stdout>'}}

    def write(rows):
        with open(t, 'w') as f:
            f.write('\n'.join(json.dumps(r, separators=(',', ':')) for r in rows) + '\n')

    assert ctx_guard.model_id('Fable 5.2') == 'claude-fable-5-2'
    assert ctx_guard.model_id('Opus 5.5 (1M context)') == 'claude-opus-5-5'
    write([reply, cmd, out])
    assert ctx_guard.model_switch(t) == ('claude-opus-5-5', 'Fable 5.2', 'u2')
    why = ctx_guard.model_switch_block(t, 90000, state=d)
    assert 'claude-opus-5-5' in why and 'Fable 5.2' in why and '/model opus' in why and '90k' in why, why
    assert ctx_guard.model_switch_block(t, 90000, state=d) == ''          # the second send passes
    os.remove(os.path.join(d, ctx_guard.MODEL_ACK))
    assert ctx_guard.model_switch_block(t, 20000, state=d) == ''          # a small context is not worth asking
    write([reply, cmd, out, dict(reply, message=dict(reply['message'], model='claude-fable-5-2'))])
    assert ctx_guard.model_switch(t) is None                               # the new model already replied
    same = dict(out, message={'role': 'user', 'content': '<local-command-stdout>Set model to `Opus 5.5`</local-command-stdout>'})
    write([reply, cmd, same])
    assert ctx_guard.model_switch(t) is None                               # no change of model
    write([reply, cmd, dict(out, message={'role': 'user', 'content': '<local-command-stdout>Kept model as `Opus 5.5`</local-command-stdout>'})])
    assert ctx_guard.model_switch(t) is None


def test_stop_with_background_shell_or_monitor_running_is_not_a_wait():
    """2026-11-21: a turn ended with 1 shell and 1 monitor running raised a false 'waiting for input'."""
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    state = os.path.join(d, 'state')
    now = 1795255600.0
    iso = lambda s: __import__('datetime').datetime.fromtimestamp(s, __import__('datetime').timezone.utc).isoformat()
    shell = {'type': 'user', 'timestamp': iso(now - 60), 'toolUseResult': {'backgroundTaskId': 'bshell1'},
             'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'a', 'content': 'running'}]}}
    mon = {'type': 'user', 'timestamp': iso(now - 30), 'toolUseResult': {'taskId': 'bmon1', 'timeoutMs': 600000, 'persistent': False},
           'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'b', 'content': 'ok'}]}}
    done = lambda tid: {'type': 'user', 'timestamp': iso(now), 'message': {'role': 'user', 'content':
                        '<task-notification>\n<task-id>%s</task-id>\n<status>completed</status>\n</task-notification>' % tid}}
    stop = {'type': 'assistant', 'timestamp': iso(now), 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': 'c', 'name': 'TaskStop', 'input': {'task_id': 'bmon1'}}]}}

    def write(rows):
        with open(t, 'w') as f:
            f.write('\n'.join(json.dumps(r) for r in rows) + '\n')
    write([shell, mon])
    assert ctx_guard.bg_tasks_live(t, now=now) == 2
    with mock.patch.object(ctx_guard, 'bg_tasks_live', return_value=2):
        assert ctx_guard.attention_value('stop', {'transcript_path': t}, state=state) is None
    assert ctx_guard.bg_tasks_live(t, now=now + 700) == 1                   # the monitor timed out
    write([shell, mon, done('bshell1')])
    assert ctx_guard.bg_tasks_live(t, now=now) == 1
    write([shell, mon, done('bshell1'), stop])
    assert ctx_guard.bg_tasks_live(t, now=now) == 0
    assert ctx_guard.attention_value('stop', {'transcript_path': t, 'last_assistant_message': 'Go on?'}, state=state) == 'waiting'
    assert ctx_guard.bg_tasks_live(None) == 0


def test_a_shell_older_than_six_hours_still_listed_running_at_a_compaction_counts_live():
    """Bug Acme 20261204-171918: two wait-loop shells started 9 h before an update-restart passed the
    6-hour cap, counted 0, and /exit was typed into Claude Code's stop-background-tasks menu. The task_status
    'running' attachment Claude Code writes at each compaction renews the task; another status ends it."""
    d = tempfile.mkdtemp()
    t = os.path.join(d, 't.jsonl')
    now = 1795255600.0
    iso = lambda s: __import__('datetime').datetime.fromtimestamp(s, __import__('datetime').timezone.utc).isoformat()
    shell = {'type': 'user', 'timestamp': iso(now - 9 * 3600), 'toolUseResult': {'backgroundTaskId': 'bl9ip408f'},
             'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'a', 'content': 'running'}]}}
    status = lambda tid, s, ty='local_bash', at=now - 120: {
        'type': 'attachment', 'timestamp': iso(at),
        'attachment': {'type': 'task_status', 'taskId': tid, 'taskType': ty, 'status': s}}

    def write(rows):
        with open(t, 'w') as f:
            f.write('\n'.join(json.dumps(r) for r in rows) + '\n')
    write([shell])
    assert ctx_guard.bg_tasks_live(t, now=now) == 0                          # past the 6-hour cap: lost
    write([shell, status('bl9ip408f', 'running')])
    assert ctx_guard.bg_tasks_live(t, now=now) == 1                          # renewed by the compaction row
    write([status('bvmz1cdfr', 'running')])                                  # start outside the tail
    assert ctx_guard._live_bg_task_ids(t, now=now, shells_only=True) == ['bvmz1cdfr']
    write([shell, status('bl9ip408f', 'running'), status('bl9ip408f', 'completed')])
    assert ctx_guard.bg_tasks_live(t, now=now) == 0
    write([status('aagent1', 'running', 'local_agent')])                     # subagents are agents_live's
    assert ctx_guard.bg_tasks_live(t, now=now) == 0
    write([status('bl9ip408f', 'running', at=now - 7 * 3600)])
    assert ctx_guard.bg_tasks_live(t, now=now) == 0                          # no newer sign for 6 h: lost


def _permission(stdin, env=None, ask=None):
    """Run main() in permission mode in-process; returns (exit code, stdout)."""
    import perm_popup_ask
    out = io.StringIO()
    e = {'HX_NO_POPUP': ''}
    e.update(env or {})
    with mock.patch.object(sys, 'argv', ['ctx_guard.py', 'permission']), \
            mock.patch.object(sys, 'stdin', io.StringIO(stdin)), \
            mock.patch.dict(os.environ, e), \
            mock.patch.object(perm_popup_ask, 'ask', ask or (lambda *a, **k: 'forever')), \
            contextlib.redirect_stdout(out):
        code = ctx_guard.main()
    return code, out.getvalue()


_BASH = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'git status'}})


def test_permission_mode_no_popup_env_prints_nothing():
    def boom(*a, **k):
        raise AssertionError('ask must not run')
    assert _permission(_BASH, {'HX_NO_POPUP': '1'}, boom) == (0, '')


def test_permission_mode_prints_the_decision_json():
    code, out = _permission(_BASH)
    d = json.loads(out)['hookSpecificOutput']
    assert code == 0 and d['hookEventName'] == 'PermissionRequest' and d['decision']['behavior'] == 'allow'
    assert d['decision']['updatedPermissions'][0]['rules'][0]['ruleContent'] == 'git status *'


def test_permission_mode_ask_raising_prints_nothing():
    def boom(*a, **k):
        raise RuntimeError('dialog broke')
    assert _permission(_BASH, ask=boom) == (0, '')


def test_permission_mode_invalid_json_prints_nothing():
    assert _permission('not json {') == (0, '')


def test_park_outside_tmux_writes_parked():
    st = tempfile.mkdtemp()
    parked = os.path.join(st, 'parked')
    req = os.path.join(st, 'compact_request')
    wake = int(__import__('time').time()) + 3600

    def run(argv):
        out = io.StringIO()
        env = dict(os.environ)
        env.pop('TMUX_PANE', None)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ctx_guard, 'STATE', st), \
                mock.patch.object(ctx_guard, 'PARKED', parked), \
                mock.patch.object(ctx_guard, 'COMPACT_REQ', req), \
                mock.patch.object(ctx_guard, 'OWNER_PARK', os.path.join(st, 'owner_park_prompt')), \
                mock.patch.object(ctx_guard, 'agents_live', return_value=0), \
                mock.patch.object(ctx_guard, 'newest_transcript', return_value=None), \
                mock.patch.object(ctx_guard, 'bg_session_pid', return_value=''), \
                mock.patch.object(sys, 'argv', ['ctx_guard.py'] + argv), \
                contextlib.redirect_stdout(out):
            rc = ctx_guard.main()
        return rc, out.getvalue()

    rc, out = run(['compact', '--park'])
    assert rc == 0, (rc, out)
    assert open(parked).read().strip() == '0'
    assert 'park: saved; not inside tmux, so type /clear yourself (checkpoint current, safe to /clear)' in out, out
    assert not os.path.exists(req)

    rc, out = run(['compact', '--park', '--until', str(wake)])
    assert rc == 0, (rc, out)
    assert open(parked).read().strip() == str(wake)
    assert 'park: saved; not inside tmux, so type /clear yourself' in out, out
    assert not os.path.exists(req)

    os.remove(parked)
    rc, out = run(['compact'])
    assert rc == 1 and not os.path.exists(parked), (rc, out)

    # bug 20261211-055436-VoiceCloner: --owner the model runs without the owner's /park prompt is a model park
    rc, out = run(['compact', '--park', '--owner', '--until', str(wake)])
    assert rc == 0 and open(parked).read().strip() == str(wake), (rc, out)
    assert '--owner refused' in out, out
    owner_prompt = os.path.join(st, 'owner_park_prompt')
    with mock.patch.object(ctx_guard, 'STATE', st), mock.patch.object(ctx_guard, 'OWNER_PARK', owner_prompt):
        ctx_guard.note_owner_park('/park 2026-12-11 09:00')
        assert os.path.exists(owner_prompt)
        ctx_guard.note_owner_park('go on')            # any other prompt clears it
        assert not os.path.exists(owner_prompt)
        ctx_guard.note_owner_park('/parking lot')     # not the /park command
        assert not os.path.exists(owner_prompt)
        ctx_guard.note_owner_park('/archive')         # owner /archive is an owner park too
        assert os.path.exists(owner_prompt)
        ctx_guard.note_owner_park('/archived x')
        assert not os.path.exists(owner_prompt)
        ctx_guard.note_owner_park('/park')
    # 20261205-072605: the owner's /park runs ./hx park --owner, recorded so it never wakes by itself
    rc, out = run(['compact', '--park', '--owner', '--until', str(wake)])
    assert not os.path.exists(owner_prompt), 'the /park mark is used once'
    assert rc == 0 and open(parked).read().strip() == '%d owner' % wake, (rc, out)
    with mock.patch.object(ctx_guard, 'PARKED', parked):
        assert ctx_guard.park_until() == (True, wake) and ctx_guard.park_by_owner() is True
        assert 'by the owner' in ctx_guard.park_note(usage=None) and 'no wake-up' in ctx_guard.park_note(usage=None)
        open(parked, 'w').write('%d\n' % wake)
        assert ctx_guard.park_by_owner() is False


def test_owner_park_types_clear_but_never_a_continue_prompt():
    # 20261205-072605: after the owner's /park 07:16 the helper typed 'Allowance reset ...; the park is
    # over' and the session resumed work. An owner park keeps no wake-up helper; a model park still wakes.
    st = tempfile.mkdtemp()
    parked = os.path.join(st, 'parked')
    wake = int(__import__('time').time()) + 3600
    for owner, want_typed in ((True, ['/clear']), (False, ['/clear', 'continue prompt'])):
        open(parked, 'w').write('%d%s\n' % (wake, ' owner' if owner else ''))
        typed = []
        with mock.patch.object(ctx_guard, 'PARKED', parked), mock.patch.object(ctx_guard, 'STATE', st), \
                mock.patch.object(ctx_guard, 'DEFERRED', os.path.join(st, 'deferred')), \
                mock.patch.object(ctx_guard, 'clog'), mock.patch.object(ctx_guard, '_stop_queued_compact_helpers'), \
                mock.patch.object(ctx_guard, 'type_after_live_work', side_effect=lambda *a, **k: typed.append('/clear') or True), \
                mock.patch.object(ctx_guard, 'type_when_idle', side_effect=lambda p, t, what, **k: typed.append(what) or True), \
                mock.patch('time.sleep'):
            assert ctx_guard.send_park('%9', 'park:%d' % wake) == 0
        assert typed == want_typed, (owner, typed)
        assert os.path.exists(parked) is owner, owner


def test_background_session_park_and_compact_move_to_tmux():
    """Bug 20261216-152853: a Claude Code background session (claude bg-spare, no TMUX_PANE) is found by
    its process, and park/compact start the move helper in place of 'type /clear yourself'."""
    import subprocess as sp
    import time as _t
    # bg_session_pid: a process whose argv holds --bg-spare is found from its child, a plain one is not
    parent = sp.Popen([sys.executable, '-c', 'import subprocess,sys,time; p=subprocess.Popen([sys.executable,"-c",'
                       '"import time; time.sleep(30)"]); print(p.pid, flush=True); time.sleep(30)', '--bg-spare', 'x.sock'],
                      stdout=sp.PIPE, text=True)
    try:
        child = int(parent.stdout.readline())
        assert ctx_guard.bg_session_pid(child) == str(parent.pid), ctx_guard.bg_session_pid(child)
        assert ctx_guard.bg_session_pid(os.getpid()) == ''
    finally:
        parent.kill()
        parent.wait()
    # transcript_turn_over: end_turn assistant last = over; a tool result after it = not over
    d = tempfile.mkdtemp()
    t = os.path.join(d, 's.jsonl')
    end = json.dumps({'type': 'assistant', 'message': {'stop_reason': 'end_turn'}})
    tool = json.dumps({'type': 'assistant', 'message': {'stop_reason': 'tool_use'}})
    res = json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result'}]}})
    sysl = json.dumps({'type': 'system', 'subtype': 'stop_hook_summary'})
    for lines, want in (([tool, res, end, sysl], True), ([end, res], False), ([tool], False), ([], False)):
        open(t, 'w').write('\n'.join(lines) + '\n')
        assert ctx_guard.transcript_turn_over(t) is want, (lines, want)
    assert ctx_guard.transcript_turn_over(os.path.join(d, 'none.jsonl')) is False
    with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': '/h/.claude-x'}), \
            mock.patch.object(ctx_guard, 'CONFIG', {}):
        assert ctx_guard.move_command('ab-1') == 'CLAUDE_CONFIG_DIR=/h/.claude-x claude --resume ab-1'
    # owner 2026-12-16: park and compact in a background (agent-view) session never stop or move it
    st = tempfile.mkdtemp()

    def run(argv):
        out = io.StringIO()
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID='sid-1')
        env.pop('TMUX_PANE', None)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(ctx_guard, 'STATE', st), \
                mock.patch.object(ctx_guard, 'PARKED', os.path.join(st, 'parked')), \
                mock.patch.object(ctx_guard, 'COMPACT_REQ', os.path.join(st, 'compact_request')), \
                mock.patch.object(ctx_guard, 'OWNER_PARK', os.path.join(st, 'owner_park_prompt')), \
                mock.patch.object(ctx_guard, 'agents_live', return_value=0), \
                mock.patch.object(ctx_guard, 'newest_transcript', return_value=None), \
                mock.patch.object(ctx_guard, 'bg_session_pid', return_value='4242'), \
                mock.patch.object(sys, 'argv', ['ctx_guard.py'] + argv), \
                contextlib.redirect_stdout(out):
            rc = ctx_guard.main()
        return rc, out.getvalue()

    wake = int(_t.time()) + 3600
    rc, out = run(['compact', '--park', '--until', str(wake)])
    assert rc == 0 and 'background session' in out and 'stays there' in out, out
    # owner 2026-12-17 ("Clear if shown"): the Stop hook gets a 'bg' request; send_park finds the pane showing it
    assert open(os.path.join(st, 'compact_request')).read().split() == ['bg', 'park:%d' % wake], out
    assert open(os.path.join(st, 'parked')).read().strip() == str(wake)
    os.remove(os.path.join(st, 'compact_request'))
    reply = 'Parked.\n```\ncode here\n```\n- The 439 saved items are on disk and nothing restarts the run by itself today'
    ph = ctx_guard.reply_phrases(reply)
    assert ph and all('code' not in x for x in ph) and ph[-1].endswith('by itself today'), ph
    shown = '\u25cf The 439 saved items are\non disk and nothing restarts the run by itself today\n'

    api = ctx_guard.session_api
    rows = '%%1\t/elsewhere\n%%2\t%s\n%%3\t%s\n' % (ctx_guard.ROOT, ctx_guard.ROOT)
    with mock.patch.object(api, 'list_panes', return_value=rows), \
            mock.patch.object(api, 'capture', side_effect=lambda pane, **kw: shown if pane == '%3' else 'other text only'):
        assert ctx_guard.pane_showing(ph) == '%3'
        assert ctx_guard.pane_showing(ph, ['%2']) == ''
        assert ctx_guard.pane_showing([]) == ''
    with mock.patch.object(ctx_guard, 'STATE', st), mock.patch.object(ctx_guard, 'PARKED', os.path.join(st, 'parked')), \
            mock.patch.object(ctx_guard, 'park_by_owner', return_value=True), \
            mock.patch.object(ctx_guard, '_stop_queued_compact_helpers'), \
            mock.patch.object(ctx_guard, 'pane_showing', return_value=''), \
            mock.patch.object(ctx_guard.time, 'sleep'), \
            mock.patch.object(ctx_guard, 'type_after_live_work') as typed:
        assert ctx_guard.send_park('bg', 'park:0') == 0 and not typed.called
        assert os.path.exists(os.path.join(st, 'parked'))
    rc, out = run(['compact'])
    assert rc == 1 and 'ask the user' in out, out
    assert not hasattr(ctx_guard, 'start_move') and not hasattr(ctx_guard, 'send_move')


def test_park_refuses_while_bg_shell_live():
    # 1.0.311 (ticket 20261203-062955): a live background waiter held the /clear helper while park
    # said "queued"; park now refuses and names the task. ./hx harness-bug runs while parked.
    st = tempfile.mkdtemp()
    parked = os.path.join(st, 'parked')
    req = os.path.join(st, 'compact_request')
    tr = os.path.join(st, 't.jsonl')
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    open(tr, 'w').write(json.dumps({'timestamp': now, 'toolUseResult': {'backgroundTaskId': 'bo50ks0ln'}}) + '\n')
    out = io.StringIO()
    with mock.patch.dict(os.environ, {'TMUX_PANE': '%9'}), \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.object(ctx_guard, 'COMPACT_REQ', req), \
            mock.patch.object(ctx_guard, 'agents_live', return_value=0), \
            mock.patch.object(ctx_guard, 'newest_transcript', return_value=tr), \
            mock.patch.object(sys, 'argv', ['ctx_guard.py', 'compact', '--park']), \
            contextlib.redirect_stdout(out):
        rc = ctx_guard.main()
    assert rc != 0 and 'bo50ks0ln' in out.getvalue(), (rc, out.getvalue())
    assert not os.path.exists(parked) and not os.path.exists(req)
    ok = ctx_guard._parked_ok
    assert ok('./hx harness-bug "park (x)" --detail "a; b | c > d"')
    assert ok('cd /x && ./hx harness-bug "t" 2>&1 | tail -3')
    for bad in ('./hx harness-bug t; rm -rf x', './hx harness-bug "$(id)"', './hx harness-bug t > f',
                './hx harness-bug t >& f', './hx harness-bug t | sh', './hx harness-bug `id`'):
        assert not ok(bad), bad


def test_tmp_work_is_kept_on_disk_and_restored_after_a_reboot():
    # bug 20261216-072145: a CP block named a scratchpad script and its job output, the machine
    # rebooted during the park and both were gone. Park is never refused for it: the harness copies the session
    # scratchpad and every /tmp path the CP block names to state/rescue/ (each turn end, park, compact) and puts
    # back at session start what a reboot wiped; a path deleted on purpose is never brought back.
    import shutil
    st = tempfile.mkdtemp()
    tmpd = tempfile.mkdtemp(prefix='hxrescue', dir='/tmp')
    scratch = os.path.join(tmpd, 's', 'abc', 'scratchpad')
    os.makedirs(scratch)
    script = os.path.join(scratch, 's5_diag.py')
    open(script, 'w').write('print(1)\n')
    open(os.path.join(scratch, 'out.json'), 'w').write('{}')
    named = os.path.join(tmpd, 'job.log')
    open(named, 'w').write('log\n')
    resume, tr = os.path.join(st, 'RESUME.md'), os.path.join(st, 't.jsonl')
    open(resume, 'w').write('# R\n\n## CP1 (x)\n- old %s\n\n## CP2 (y)\n- job PID 1 logs to %s.\n' % (script, named))
    open(tr, 'w').write('x\n')
    pats = lambda: (mock.patch.object(ctx_guard, 'STATE', st), mock.patch.object(ctx_guard, 'RESUME', resume),
                    mock.patch.object(ctx_guard, 'SCRATCH_RE', __import__('re').compile(
                        __import__('re').escape(tmpd) + r'/s/[\w.-]+/scratchpad')))

    def under(fn, *a, boot=None):
        with contextlib.ExitStack() as es:
            for pt in pats():
                es.enter_context(pt)
            if boot is not None:
                es.enter_context(mock.patch.object(ctx_guard, 'boot_time', return_value=boot))
            return fn(*a)

    def park():
        out = io.StringIO()
        env = dict(os.environ)
        env.pop('TMUX_PANE', None)
        with contextlib.ExitStack() as es:
            for pt in pats():
                es.enter_context(pt)
            for pt in (mock.patch.dict(os.environ, env, clear=True),
                       mock.patch.object(ctx_guard, 'PARKED', os.path.join(st, 'parked')),
                       mock.patch.object(ctx_guard, 'COMPACT_REQ', os.path.join(st, 'req')),
                       mock.patch.object(ctx_guard, 'OWNER_PARK', os.path.join(st, 'owner_park_prompt')),
                       mock.patch.object(ctx_guard, 'agents_live', return_value=0),
                       mock.patch.object(ctx_guard, 'inspect', return_value=(0, 0)),
                       mock.patch.object(ctx_guard, 'newest_transcript', return_value=tr),
                       mock.patch.object(sys, 'argv', ['ctx_guard.py', 'compact', '--park']),
                       contextlib.redirect_stdout(out)):
                es.enter_context(pt)
            return ctx_guard.main(), out.getvalue()

    try:
        assert under(ctx_guard.tmp_paths, '- a %s, b %s/nope, /tmp/' % (named, tmpd)) == [named]
        open(tr, 'w').write(json.dumps({'cmd': 'python3 %s > %s/out.json' % (script, scratch)}) + '\n')
        rc, out = park()
        assert rc == 0 and 'refused' not in out, (rc, out)        # a park is never refused for /tmp work
        copy = os.path.join(st, 'rescue', script.lstrip('/'))
        assert open(copy).read() == 'print(1)\n'
        assert os.path.exists(os.path.join(st, 'rescue', named.lstrip('/')))
        # a changed file is copied again
        open(script, 'w').write('print(2)\n')
        os.utime(script, (time.time() + 5, time.time() + 5))
        under(ctx_guard.rescue_tmp, None, tr, boot=1)
        assert open(copy).read() == 'print(2)\n'
        # a reboot wipes /tmp: session start puts it back
        shutil.rmtree(tmpd)
        back = under(ctx_guard.restore_tmp, boot=int(time.time()) + 60)
        assert sorted(back) == sorted([named, scratch]), back
        assert open(script).read() == 'print(2)\n' and open(named).read() == 'log\n'
        # no reboot since: a path deleted on purpose is dropped at the next turn end, never restored
        under(ctx_guard.rescue_tmp, None, tr, boot=1)
        os.remove(named)
        under(ctx_guard.rescue_tmp, '## CP3\n- none\n', None, boot=1)
        assert not os.path.exists(os.path.join(st, 'rescue', named.lstrip('/')))
        assert under(ctx_guard.restore_tmp, boot=1) == [] and not os.path.exists(named)
        # too broad a dir is never copied
        assert under(ctx_guard.rescue_tmp, '## CP4\n- see /tmp/x\n', None, boot=1) == []
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
        shutil.rmtree(st, ignore_errors=True)


def test_session_start_under_a_spend_latch_still_restores_tmp():
    # bug 20261224-113423: a reboot while the spend guard was tripped. SessionStart returned at SPEND PAUSED
    # before restore_tmp(), and nothing retried after the release: /tmp stayed empty with no note.
    import shutil
    root = tempfile.mkdtemp()
    tmpd = tempfile.mkdtemp(prefix='hxrescue', dir='/tmp')
    try:
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        harness = os.path.join(root, '.claude', 'harness')
        shutil.copytree(here, harness, ignore=shutil.ignore_patterns('tests', '__pycache__', 'state'))
        state = os.path.join(harness, 'state')
        src = os.path.join(tmpd, 'job.output')
        copy = os.path.join(state, 'rescue', src.lstrip('/'))
        os.makedirs(os.path.dirname(copy))
        os.makedirs(os.path.join(state, 'spend'))
        open(copy, 'w').write('log\n')
        json.dump({src: 0}, open(os.path.join(state, 'rescue', 'manifest.json'), 'w'))
        json.dump({'reason': 'test latch', 'numbers': {}, 'source': 'test', 'time': time.time()},
                  open(os.path.join(state, 'spend', 'tripped.json'), 'w'))
        env = dict(os.environ, HARNESS_STATE_DIR=state, HARNESS_SPEND_ROOT=root)
        env.pop('TMUX', None)
        env.pop('TMUX_PANE', None)
        out = subprocess.run([sys.executable, os.path.join(harness, 'ctx_guard.py'), 'start'], env=env, cwd=root,
                             input=json.dumps({'session_id': 's1', 'source': 'resume'}), capture_output=True,
                             text=True, timeout=60)
        assert os.path.exists(src), out.stdout + out.stderr[-600:]
        said = json.loads(out.stdout)
        assert 'SPEND PAUSED' in said['systemMessage'], said
        assert 'TMP RESTORED' in said['hookSpecificOutput']['additionalContext'], said
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


def test_park_refuses_while_agents_live():
    st = tempfile.mkdtemp()
    parked = os.path.join(st, 'parked')
    req = os.path.join(st, 'compact_request')
    out = io.StringIO()
    with mock.patch.dict(os.environ, {'TMUX_PANE': '%9'}), \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.object(ctx_guard, 'COMPACT_REQ', req), \
            mock.patch.object(ctx_guard, 'agents_live', return_value=2), \
            mock.patch.object(ctx_guard, 'newest_transcript', return_value=None), \
            mock.patch.object(sys, 'argv', ['ctx_guard.py', 'compact', '--park']), \
            contextlib.redirect_stdout(out):
        rc = ctx_guard.main()
    assert rc != 0, (rc, out.getvalue())
    assert 'park: 2 agent(s) still running' in out.getvalue(), out.getvalue()
    assert not os.path.exists(parked) and not os.path.exists(req)

    bash = lambda c: {'tool_name': 'Bash', 'tool_input': {'command': c}}
    open(parked, 'w').write('0\n')
    with mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.object(ctx_guard, 'CONFIG', {}), \
            mock.patch.object(ctx_guard, 'RESUME_REL', 'docs/RESUME.md'):
        assert ctx_guard.parked_block(bash('echo "late result" >> docs/RESUME.md')) == ''
        assert ctx_guard.parked_block(bash("printf '%s\\n' 'late result' >> docs/RESUME.md")) == ''
        assert ctx_guard.parked_block({'tool_name': 'Agent', 'tool_input': {}})
        assert ctx_guard.parked_block({'agent_id': 'sub1', 'tool_name': 'Bash',
                                       'tool_input': {'command': 'echo "late result" >> docs/RESUME.md'}})
        assert ctx_guard.parked_block(bash('echo x > docs/RESUME.md'))
        assert ctx_guard.parked_block(bash('echo x >> docs/RESUME.md; rm -rf .'))
        assert ctx_guard.parked_block(bash('echo x >> docs/RESUME.md && ls'))
        assert ctx_guard.parked_block(bash('echo x >> docs/RESUME.md || ls'))
        assert ctx_guard.parked_block(bash('echo x | tee -a docs/RESUME.md'))
        assert ctx_guard.parked_block(bash('echo `id` >> docs/RESUME.md'))
        assert ctx_guard.parked_block(bash('echo $(id) >> docs/RESUME.md'))
        assert ctx_guard.parked_block(bash('echo a\nb >> docs/RESUME.md'))
        assert ctx_guard.parked_block(bash('echo x >> other.md'))
    with mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.object(ctx_guard, 'CONFIG', {'resume': 'notes/CUSTOM.md'}):
        assert ctx_guard.parked_block(bash('echo "late result" >> notes/CUSTOM.md')) == ''
        assert ctx_guard.parked_block(bash('echo "late result" >> docs/RESUME.md'))


def test_session_record_boot_id_stale_ignored():
    import harness
    st = tempfile.mkdtemp()
    with mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'current_boot_id', return_value='boot-A'), \
            mock.patch.dict(os.environ, {'TMUX_PANE': '%7', 'TMUX': '/tmp/tmux-sock,1,0'}):
        ctx_guard.write_session_record({'session_id': 'sess-boot'}, 'idle')
    rec_path = os.path.join(st, 'sessions', 'sess-boot.json')
    raw = json.load(open(rec_path))
    assert raw['boot_id'] == 'boot-A' and raw['pane'] == '%7' and raw['tmux_socket'] == '/tmp/tmux-sock', raw

    legacy_path = os.path.join(st, 'sessions', 'sess-legacy.json')
    json.dump({'v': 1, 'session_id': 'sess-legacy', 'pane': '%8', 'tmux_socket': '/tmp/legacy-sock'},
              open(legacy_path, 'w'))

    # ctx_guard.py reader: matching boot_id trusted, differing/missing boot_id cleared when boot_id readable, unreadable boot_id trusted
    with mock.patch.object(ctx_guard, 'current_boot_id', return_value='boot-A'):
        assert ctx_guard.record_pane_trusted(raw) is True
        got = ctx_guard.read_session_record(rec_path)
        assert got['pane'] == '%7' and got['tmux_socket'] == '/tmp/tmux-sock', got
    with mock.patch.object(ctx_guard, 'current_boot_id', return_value='boot-B'):
        assert ctx_guard.record_pane_trusted(raw) is False
        got = ctx_guard.read_session_record(rec_path)
        assert got['pane'] == '' and got['tmux_socket'] == '', got
        got_legacy = ctx_guard.read_session_record(legacy_path)
        assert got_legacy['pane'] == '' and got_legacy['tmux_socket'] == '', got_legacy
    with mock.patch.object(ctx_guard, 'current_boot_id', return_value=''):
        got = ctx_guard.read_session_record(rec_path)
        assert got['pane'] == '%7' and got['tmux_socket'] == '/tmp/tmux-sock', got
        got_legacy = ctx_guard.read_session_record(legacy_path)
        assert got_legacy['pane'] == '%8' and got_legacy['tmux_socket'] == '/tmp/legacy-sock', got_legacy

    # harness.py pane_alive and cmd_harness_bug
    with mock.patch.object(harness, '_current_boot_id', return_value='boot-B'), \
            mock.patch.object(harness.session_api, 'raw', return_value=(0, '', '')) as srun:
        assert harness.pane_alive('%7', '/tmp/tmux-sock', record=raw) is False
        assert not srun.called
        assert harness.pane_alive('%7', '/tmp/tmux-sock', record=dict(raw, boot_id='boot-B')) is True
        assert harness.pane_alive('%8', '/tmp/legacy-sock', record={'pane': '%8', 'tmux_socket': '/tmp/legacy-sock'}) is False

    base = tempfile.mkdtemp()
    fake_home = os.path.join(base, 'home')
    fake_proj = os.path.join(base, 'proj')
    fake_state = os.path.join(base, 'state')
    sessions = os.path.join(fake_home, '.claude', 'harness', 'state', 'sessions')
    os.makedirs(os.path.join(fake_home, 'templates', 'harness'))
    os.makedirs(sessions)
    os.makedirs(fake_proj)
    open(os.path.join(fake_home, 'install.py'), 'w').write("VERSION = '9.9.9'\n")

    def run_bug(title):
        out = io.StringIO()
        with mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=fake_state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
                mock.patch.object(harness, '_current_boot_id', return_value='boot-B'), \
                mock.patch.object(harness, 'pane_alive', return_value=True) as alive, \
                mock.patch.object(harness, 'spawn_nudge') as nudge, \
                mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': fake_state}), \
                contextlib.redirect_stdout(out):
            rc = harness.cmd_harness_bug([title, '--detail', 'Run the hook with a stale session record'])
        return rc, alive, nudge

    stale_file = os.path.join(sessions, 'stale.json')
    json.dump({'pane': '%1', 'tmux_socket': '/tmp/s', 'boot_id': 'boot-A'}, open(stale_file, 'w'))
    os.utime(stale_file, (3000, 3000))
    rc, alive, nudge = run_bug('Only stale')
    assert rc == 0 and not alive.called and not nudge.called

    match_file = os.path.join(sessions, 'match.json')
    json.dump({'pane': '%2', 'tmux_socket': '/tmp/s', 'boot_id': 'boot-B'}, open(match_file, 'w'))
    os.utime(match_file, (2000, 2000))
    rc, alive, nudge = run_bug('Stale newer than match')
    assert rc == 0 and nudge.call_count == 1 and nudge.call_args[0][1] == '%2', nudge.call_args

    os.remove(match_file)
    old_legacy = os.path.join(sessions, 'legacy.json')
    json.dump({'pane': '%3', 'tmux_socket': '/tmp/s'}, open(old_legacy, 'w'))
    os.utime(old_legacy, (1000, 1000))
    rc, alive, nudge = run_bug('Stale newer than legacy')
    assert rc == 0 and not alive.called and not nudge.called


def test_send_park_stops_queued_compact_helpers():
    import glob
    import signal
    st = tempfile.mkdtemp()
    parked = os.path.join(st, 'parked')
    pending = os.path.join(st, 'compact_pending')
    deferred = os.path.join(st, 'continue_deferred')

    def seed():
        open(pending + '.compact', 'w').write('424242 %9 1 /compact\n')
        open(pending + '.continue_prompt', 'w').write('434343 %9 1 continue prompt\n')
        open(deferred, 'w').write('444444 1900000000\n')

    for wait_arg in ('park:0', 'park:%d' % (int(__import__('time').time()) + 3600)):
        seed()
        killed, before_clear = [], {}

        def typer(pane, text, what, **kw):
            if text == '/clear':
                before_clear['pending'] = glob.glob(pending + '.*')
                before_clear['deferred'] = os.path.exists(deferred)
            return True

        with mock.patch.object(ctx_guard, 'STATE', st), \
                mock.patch.object(ctx_guard, 'PARKED', parked), \
                mock.patch.object(ctx_guard, 'PENDING', pending), \
                mock.patch.object(ctx_guard, 'DEFERRED', deferred), \
                mock.patch.object(ctx_guard, '_pid_is_ctx_guard', return_value=True), \
                mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), \
                mock.patch.object(ctx_guard, 'clog'), \
                mock.patch.object(ctx_guard, 'stop_older_deferral', wraps=ctx_guard.stop_older_deferral) as stop_def, \
                mock.patch('os.kill', side_effect=lambda pid, sig: killed.append((pid, sig))), \
                mock.patch('time.sleep'):
            rc = ctx_guard.send_park('%9', wait_arg)
        assert rc == 0, (wait_arg, rc)
        assert stop_def.called, wait_arg
        assert before_clear == {'pending': [], 'deferred': False}, (wait_arg, before_clear)
        assert (424242, signal.SIGTERM) in killed and (434343, signal.SIGTERM) in killed and (444444, signal.SIGTERM) in killed, (wait_arg, killed)
        assert not glob.glob(pending + '.*') and not os.path.exists(deferred), wait_arg


def test_parked_resume_append_resolves_against_cwd():
    import shlex
    root = tempfile.mkdtemp()
    sub = os.path.join(root, 'sub')
    os.makedirs(os.path.join(root, 'docs'))
    os.makedirs(os.path.join(sub, 'docs'))
    resume = os.path.join(root, 'docs', 'RESUME.md')
    parked = os.path.join(root, 'parked')
    open(parked, 'w').write('0\n')
    bash = lambda c, cwd=None: dict({'tool_name': 'Bash', 'tool_input': {'command': c}},
                                    **({'cwd': cwd} if cwd is not None else {}))
    with mock.patch.object(ctx_guard, 'ROOT', root), \
            mock.patch.object(ctx_guard, 'RESUME', resume), \
            mock.patch.object(ctx_guard, 'RESUME_REL', 'docs/RESUME.md'), \
            mock.patch.object(ctx_guard, 'CONFIG', {}), \
            mock.patch.object(ctx_guard, 'PARKED', parked):
        assert ctx_guard._parked_resume_append('echo x >> docs/RESUME.md', cwd=sub) is False
        assert ctx_guard.parked_block(bash('echo x >> docs/RESUME.md', cwd=sub)).startswith('PARKED')
        assert ctx_guard._parked_resume_append('echo x >> docs/RESUME.md', cwd=root) is True
        assert ctx_guard.parked_block(bash('echo x >> docs/RESUME.md', cwd=root)) == ''
        assert ctx_guard.parked_block(bash('echo x >> docs/RESUME.md', cwd='')) == ''
        abs_cmd = 'echo x >> %s' % shlex.quote(resume)
        assert ctx_guard._parked_resume_append(abs_cmd, cwd=sub) is True
        assert ctx_guard.parked_block(bash(abs_cmd, cwd=sub)) == ''


def test_send_park_skips_non_helper_pid():
    import signal
    st = tempfile.mkdtemp()
    parked = os.path.join(st, 'parked')
    pending = os.path.join(st, 'compact_pending')
    deferred = os.path.join(st, 'continue_deferred')
    pfile = pending + '.compact'
    fake_pid = 424242 if os.getpid() != 424242 else 424243

    assert ctx_guard._pid_is_ctx_guard('not-a-pid') is False
    assert ctx_guard._pid_is_ctx_guard(999999999) is False

    open(pfile, 'w').write('%d %%9 1 /compact\n' % fake_pid)
    with mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.object(ctx_guard, 'PENDING', pending), \
            mock.patch.object(ctx_guard, 'DEFERRED', deferred), \
            mock.patch.object(ctx_guard, '_pid_is_ctx_guard', return_value=False), \
            mock.patch.object(ctx_guard, 'type_when_idle', return_value=True), \
            mock.patch.object(ctx_guard, 'clog'), \
            mock.patch('os.kill') as kill:
        rc = ctx_guard.send_park('%9', 'park:0')
    assert rc == 0 and not kill.called and not os.path.exists(pfile), (rc, kill.call_args_list)

    open(pfile, 'w').write('%d %%9 1 /compact\n' % fake_pid)
    with mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.object(ctx_guard, 'PENDING', pending), \
            mock.patch.object(ctx_guard, 'DEFERRED', deferred), \
            mock.patch.object(ctx_guard, '_pid_is_ctx_guard', return_value=True), \
            mock.patch.object(ctx_guard, 'type_when_idle', return_value=True), \
            mock.patch.object(ctx_guard, 'clog'), \
            mock.patch('os.kill') as kill:
        rc = ctx_guard.send_park('%9', 'park:0')
    assert rc == 0 and kill.call_args_list == [mock.call(fake_pid, signal.SIGTERM)] and not os.path.exists(pfile), (rc, kill.call_args_list)


def test_compact_park_non_tmux_stops_queued_helpers():
    st = tempfile.mkdtemp()
    parked = os.path.join(st, 'parked')
    req = os.path.join(st, 'compact_request')
    events = []
    out = io.StringIO()
    env = dict(os.environ)
    env.pop('TMUX_PANE', None)
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.object(ctx_guard, 'COMPACT_REQ', req), \
            mock.patch.object(ctx_guard, 'agents_live', return_value=0), \
            mock.patch.object(ctx_guard, 'newest_transcript', return_value=None), \
            mock.patch.object(ctx_guard, '_stop_queued_compact_helpers', side_effect=lambda: events.append('stop')), \
            mock.patch.object(ctx_guard, 'write_parked', side_effect=lambda until=0, owner=False: events.append(('write_parked', until))), \
            mock.patch.object(sys, 'argv', ['ctx_guard.py', 'compact', '--park']), \
            contextlib.redirect_stdout(out):
        rc = ctx_guard.main()
    assert rc == 0, (rc, out.getvalue())
    assert events == ['stop', ('write_parked', 0)], events


def test_harness_fix_notice_skips_previous_boot_pane():
    import harness
    base = tempfile.mkdtemp()
    home_root = os.path.join(base, 'home')
    origin_root = os.path.join(base, 'origin')
    inbox = os.path.join(home_root, 'docs', 'inbox')
    sessions = os.path.join(origin_root, '.claude', 'harness', 'state', 'sessions')
    os.makedirs(inbox)
    os.makedirs(sessions)
    open(os.path.join(home_root, 'install.py'), 'w').write("VERSION = '2.0.0'\n")
    tid = '20261121-origin-1'
    harness._write_ticket(os.path.join(inbox, tid + '.md'), {
        'title': 'Stale pane bug', 'status': 'open', 'project': 'origin',
        'root': origin_root, 'version': '1.0.0', 'filed': '2026-11-21 10:00',
        'pane': '%7', 'fixed_in': '', 'note': '', 'detail': 'details',
    })
    sess_path = os.path.join(sessions, 'old-sess.json')
    json.dump({'v': 1, 'session_id': 'old-sess', 'pane': '%7', 'tmux_socket': '/tmp/tmux-old',
               'boot_id': 'boot-A'}, open(sess_path, 'w'))

    out = io.StringIO()
    with mock.patch.object(harness, 'ROOT', home_root), \
            mock.patch.object(harness, '_current_boot_id', return_value='boot-B'), \
            mock.patch.object(harness.session_api, 'raw', return_value=(0, '', '')) as srun, \
            mock.patch.object(harness, 'spawn_nudge') as nudge, \
            contextlib.redirect_stdout(out):
        rc = harness.cmd_harness_bug(['close', tid, '--note', 'fixed'])
    assert rc == 0, (rc, out.getvalue())
    assert not nudge.called and not srun.called, (nudge.call_args_list, srun.call_args_list)
    assert 'origin not nudged' in out.getvalue(), out.getvalue()

    json.dump({'v': 1, 'session_id': 'old-sess', 'pane': '%7', 'tmux_socket': '/tmp/tmux-old',
               'boot_id': 'boot-B'}, open(sess_path, 'w'))
    out2 = io.StringIO()
    with mock.patch.object(harness, 'ROOT', home_root), \
            mock.patch.object(harness, '_current_boot_id', return_value='boot-B'), \
            mock.patch.object(harness.session_api, 'raw', return_value=(0, '', '')) as srun, \
            mock.patch.object(harness, 'spawn_nudge') as nudge, \
            contextlib.redirect_stdout(out2):
        rc2 = harness.cmd_harness_bug(['close', tid, '--note', 'fixed'])
    assert rc2 == 0 and nudge.call_count == 1 and nudge.call_args[0][1] == '%7', (rc2, nudge.call_args_list)


def test_record_without_boot_id_untrusted_when_boot_id_readable():
    import harness
    no_boot = {'pane': '%7', 'tmux_socket': '/tmp/s'}
    empty_boot = {'pane': '%7', 'tmux_socket': '/tmp/s', 'boot_id': ''}
    matching = {'pane': '%7', 'tmux_socket': '/tmp/s', 'boot_id': 'boot-A'}
    other = {'pane': '%7', 'tmux_socket': '/tmp/s', 'boot_id': 'boot-B'}

    with mock.patch.object(ctx_guard, 'current_boot_id', return_value='boot-A'), \
            mock.patch.object(harness, '_current_boot_id', return_value='boot-A'):
        assert ctx_guard.record_pane_trusted(no_boot) is False
        assert harness._record_pane_trusted(no_boot) is False
        assert ctx_guard.record_pane_trusted(empty_boot) is False
        assert harness._record_pane_trusted(empty_boot) is False
        assert ctx_guard.record_pane_trusted(other) is False
        assert harness._record_pane_trusted(other) is False
        assert ctx_guard.record_pane_trusted(matching) is True
        assert harness._record_pane_trusted(matching) is True

    with mock.patch.object(ctx_guard, 'current_boot_id', return_value=None), \
            mock.patch.object(harness, '_current_boot_id', return_value=None):
        assert ctx_guard.record_pane_trusted(no_boot) is True
        assert harness._record_pane_trusted(no_boot) is True


T0 = 1_800_000_000.0                      # the fake clock's start (epoch seconds)


def _idle_watch_run(last_activity=T0, bump_after=None, parked=False, done=None, idle_watch_min=50):
    """Run idle_watch() with a fake clock and a fake wait; no sleep, no tmux. last_activity is the epoch of the
    newest transcript entry; bump_after: any wait that finds the session idle that many minutes counts as new
    activity. Returns (typed, waits, paths, clock) with state files in a tempdir."""
    d = tempfile.mkdtemp()
    paths = {n: os.path.join(d, n) for n in ('idle_watch', 'idle_compact', 'parked', 'compact_done',
                                              'compact_continue')}
    if parked:
        open(paths['parked'], 'w').write('0\n')
    if done is not None:
        open(paths['compact_done'], 'w').write('%.3f\n' % done)
    clock, last, typed, waits = [T0], [last_activity], [], []

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        if bump_after is not None and (clock[0] - last[0]) / 60 >= bump_after:
            last[0] = clock[0]            # new transcript activity

    def typer(pane, text, what, **kw):
        typed.append((pane, text, what))
        return True

    with mock.patch.object(ctx_guard, 'IDLE_WATCH', paths['idle_watch']), \
            mock.patch.object(ctx_guard, 'IDLE_COMPACT', paths['idle_compact']), \
            mock.patch.object(ctx_guard, 'PARKED', paths['parked']), \
            mock.patch.object(ctx_guard, 'COMPACT_DONE', paths['compact_done']), \
            mock.patch.object(ctx_guard, 'COMPACT_CONTINUE', paths['compact_continue']), \
            mock.patch.dict(ctx_guard.CONFIG, {'idle_watch_min': idle_watch_min}), \
            mock.patch.object(ctx_guard, 'pane_runs_claude', return_value=True), \
            mock.patch.object(ctx_guard, 'turn_idle', return_value=True), \
            mock.patch.object(ctx_guard, 'idle_minutes', side_effect=lambda t: (clock[0] - last[0]) / 60), \
            mock.patch.object(ctx_guard, 'inspect', return_value=(120000, 0)), \
            mock.patch.object(ctx_guard, 'type_when_idle', side_effect=typer), \
            mock.patch.object(ctx_guard, 'clog'), \
            mock.patch.object(ctx_guard, 'stall_reason', return_value='the idle tests never read the real RESUME'), \
            mock.patch.object(ctx_guard, 'proposer_idle_prompt', return_value=False):
        tj = os.path.join(d, 't.jsonl')
        open(tj, 'w').close()
        rc = ctx_guard.idle_watch('%9', tj, wait=wait, now=lambda: clock[0])
    assert rc == 0, rc
    return typed, waits, paths, clock


def test_idlewatch_without_transcript_does_not_crash():
    # bug 20261203-161126: a Stop payload without transcript_path started idlewatch with '', which
    # crashed on open(''). It now finds the transcript by session id, or exits quietly without claiming the slot.
    d = tempfile.mkdtemp()
    logs, claimed = [], []
    with mock.patch.object(ctx_guard, 'clog', logs.append), \
            mock.patch.object(ctx_guard, '_claim_idle_watch', claimed.append), \
            mock.patch.object(ctx_guard, 'session_transcript', return_value=''), \
            mock.patch.dict(os.environ, {'HARNESS_IDLE_SESSION': 'abc'}):
        assert ctx_guard.idle_watch('%9', '', wait=lambda s: None) == 0
    assert claimed == [] and logs == ['idle watchdog for %9 not started: no transcript for the session'], logs
    tj = os.path.join(d, 'abc.jsonl')
    open(tj, 'w').close()
    seen = []
    with mock.patch.object(ctx_guard, 'clog', lambda *a: None), \
            mock.patch.object(ctx_guard, '_claim_idle_watch', lambda s: None), \
            mock.patch.object(ctx_guard, '_idle_watch_owner', lambda: 0), \
            mock.patch.object(ctx_guard, 'PARKED', os.path.join(d, 'p')), \
            mock.patch.object(ctx_guard, 'pane_runs_claude', lambda p: False), \
            mock.patch.object(ctx_guard, 'session_transcript', lambda sid: seen.append(sid) or tj), \
            mock.patch.dict(os.environ, {'HARNESS_IDLE_SESSION': 'abc'}):
        assert ctx_guard.idle_watch('%9', '', wait=lambda s: None) == 0
    assert seen == ['abc'], seen
    root = os.path.join(d, 'proj')
    base = os.path.join(d, 'home', '.claude-x', 'projects', re.sub(r'[^A-Za-z0-9]', '-', root))
    os.makedirs(base)
    open(os.path.join(base, 'sid-1.jsonl'), 'w').close()
    with mock.patch.object(ctx_guard, 'ROOT', root), mock.patch.dict(os.environ, {'HOME': os.path.join(d, 'home')}):
        assert ctx_guard.session_transcript('sid-1') == os.path.join(base, 'sid-1.jsonl')
        assert ctx_guard.session_transcript('nope') == '' and ctx_guard.session_transcript('') == ''
        assert ctx_guard.session_transcript('../x') == ''


def test_idlewatch_fires_once_after_the_idle_threshold():
    typed, waits, paths, clock = _idle_watch_run()
    assert typed == [('%9', '/compact ', 'idlecompact')], typed
    assert waits and max(waits) <= 60 and 50 * 60 <= clock[0] - T0 < 51 * 60, (max(waits), clock[0] - T0)
    marker = float(open(paths['idle_compact']).read().split()[0])
    assert T0 + 50 * 60 <= marker <= clock[0], (marker, clock[0])
    assert not os.path.exists(paths['compact_continue'])          # no continue prompt after an idle compaction


def test_idlewatch_does_not_fire_while_activity_resets_the_idle_time():
    typed, waits, paths, clock = _idle_watch_run(bump_after=40)
    assert typed == [] and not os.path.exists(paths['idle_compact']), typed
    assert clock[0] - T0 > 3 * 3600                               # it ran until its 3 hour life ended


def test_idlewatch_exits_without_typing_when_parked():
    typed, waits, paths, clock = _idle_watch_run(last_activity=T0 - 3600, parked=True)
    assert typed == [] and waits == [] and not os.path.exists(paths['idle_compact'])


def test_idlewatch_exits_without_typing_when_a_compaction_is_newer_than_the_last_activity():
    typed, waits, paths, clock = _idle_watch_run(last_activity=T0 - 3600, done=T0 - 600)
    assert typed == [] and not os.path.exists(paths['idle_compact']) and not os.path.exists(paths['compact_continue'])
    typed, _, paths, _ = _idle_watch_run(last_activity=T0 - 3600, done=T0 - 7200)    # older compaction: fires
    assert typed == [('%9', '/compact ', 'idlecompact')], typed


def test_precompact_with_a_fresh_idle_marker_never_refuses_and_writes_the_record_line():
    d = tempfile.mkdtemp()
    resume, marker = os.path.join(d, 'RESUME.md'), os.path.join(d, 'idle_compact')
    stdin = json.dumps({'transcript_path': '/nonexistent.jsonl', 'session_id': 'idle-test', 'trigger': 'manual'})

    def precompact():
        err = io.StringIO()
        with mock.patch.object(sys, 'argv', ['ctx_guard.py', 'precompact']), \
                mock.patch.object(sys, 'stdin', io.StringIO(stdin)), \
                mock.patch.object(ctx_guard, 'RESUME', resume), mock.patch.object(ctx_guard, 'IDLE_COMPACT', marker), \
                mock.patch.object(ctx_guard, 'inspect', return_value=(88000, 3)), \
                mock.patch.object(ctx_guard, 'last_cp', return_value=('## CP9 test', None)), \
                mock.patch.object(ctx_guard, 'mark_attention'), mock.patch.object(ctx_guard, 'set_turn'), \
                mock.patch.object(ctx_guard, 'write_session_record'), mock.patch.object(ctx_guard, 'clog'), \
                contextlib.redirect_stderr(err):
            return ctx_guard.main(), err.getvalue()
    open(marker, 'w').write('%d\n' % (__import__('time').time() - 60))
    rc, err = precompact()
    text = open(resume).read()
    assert rc == 0 and not err, (rc, err)
    assert 'idle compaction' in text and '(guard-written, idle watchdog)' in text, text
    assert not os.path.exists(marker)                              # used up
    open(marker, 'w').write('%d\n' % (__import__('time').time() - 20 * 60))
    rc, err = precompact()                                         # stale marker: the manual refusal stays
    assert rc == 2 and 'CHECKPOINT GUARD' in err and os.path.exists(marker), (rc, err)


def _stop_idlewatch(config):
    """Run main() in stop mode with Popen mocked; returns the argv lists of the 'idlewatch' Popen calls."""
    stdin = json.dumps({'transcript_path': '/tmp/idle-test/t.jsonl', 'session_id': 'idle-test'})
    req = os.path.join(tempfile.mkdtemp(), 'compact_request')
    with mock.patch.object(sys, 'argv', ['ctx_guard.py', 'stop']), \
            mock.patch.object(sys, 'stdin', io.StringIO(stdin)), \
            mock.patch.dict(os.environ, {'TMUX_PANE': '%9'}), mock.patch.dict(ctx_guard.CONFIG, config), \
            mock.patch.object(ctx_guard, 'COMPACT_REQ', req), \
            mock.patch.object(ctx_guard, 'pane_real', return_value=True), \
            mock.patch.object(ctx_guard, 'pane_runs_me', return_value=True), \
            mock.patch.object(ctx_guard, 'inspect', return_value=(1000, 0)), \
            mock.patch.object(ctx_guard, 'last_cp', return_value=('## CP9 test', None)), \
            mock.patch.object(ctx_guard, 'codex_long_wait', return_value=('', 0)), \
            mock.patch.object(ctx_guard, 'mark_attention'), mock.patch.object(ctx_guard, 'set_turn'), \
            mock.patch.object(ctx_guard, 'write_session_record'), mock.patch.object(ctx_guard, 'clog'), \
            mock.patch('subprocess.Popen') as popen, contextlib.redirect_stdout(io.StringIO()):
        rc = ctx_guard.main()
    assert rc == 0, rc
    return [c[0][0] for c in popen.call_args_list if 'idlewatch' in c[0][0]]


def test_stop_hook_starts_the_idlewatch_helper_when_the_pane_runs_claude():
    calls = _stop_idlewatch({'idle_watch': True})
    assert len(calls) == 1, calls
    assert calls[0][1].endswith('ctx_guard.py') and calls[0][2:] == ['idlewatch', '%9', '/tmp/idle-test/t.jsonl'], calls


def test_stop_hook_starts_no_idlewatch_helper_when_idle_watch_is_off():
    assert _stop_idlewatch({'idle_watch': False}) == []


def test_idle_update_restart_guards_and_once_per_version():
    import tool_updates
    d = tempfile.mkdtemp()
    transcript = os.path.join(d, 'conversation.jsonl')
    parked = os.path.join(d, 'parked')
    open(transcript, 'w').write('{}\n')
    update = json.dumps(dict(pid='123', command='claude --resume idle-session', version='2.1', running='2.0'))
    with contextlib.ExitStack() as stack:
        def patch(name, **kw):
            return stack.enter_context(mock.patch.object(ctx_guard, name, **kw))
        patch('STATE', new=d)
        patch('PARKED', new=parked)
        patch('turn_idle', return_value=True)
        patch('agents_live', return_value=0)
        draft = patch('input_empty', return_value=True)
        patch('pane_screen', return_value='')
        helper = patch('_helper_waiting', return_value=False)
        patch('wait_note', return_value='')
        patch('clog', return_value=None)
        restart = patch('send_restart', return_value=0)
        stack.enter_context(mock.patch.object(spend_guard, 'tripped', return_value=False))
        check = stack.enter_context(mock.patch.object(tool_updates, 'claude_restart', return_value=update))
        stack.enter_context(mock.patch.dict(ctx_guard.CONFIG, {'idle_restart': True, 'updates': {}}))
        stack.enter_context(mock.patch.dict(os.environ, {'HARNESS_IDLE_SESSION': 'idle-session',
                                                       'HARNESS_IDLE_CLAUDE_PID': '123'}))
        # Agent/Task calls without results, and Bash background results, all hold the restart.
        for name in ('Agent', 'Task', 'Bash'):
            open(transcript, 'w').write(json.dumps({'message': {'content': [
                {'type': 'tool_use', 'name': name, 'id': 'work'}]}}) + '\n')
            assert not ctx_guard.idle_update_restart('%9', transcript)
        open(transcript, 'w').write(json.dumps({'toolUseResult': {'backgroundTaskId': 'shell'}}) + '\n')
        assert not ctx_guard.idle_update_restart('%9', transcript)
        open(transcript, 'w').write('{}\n')
        draft.return_value = False
        assert not ctx_guard.idle_update_restart('%9', transcript)
        draft.return_value = True
        helper.return_value = True
        assert not ctx_guard.idle_update_restart('%9', transcript)
        helper.return_value = False
        open(parked, 'w').write('0')
        assert not ctx_guard.idle_update_restart('%9', transcript)
        os.remove(parked)
        check.return_value = ''
        assert not ctx_guard.idle_update_restart('%9', transcript)
        check.return_value = update
        assert ctx_guard.idle_update_restart('%9', transcript)
        assert not ctx_guard.idle_update_restart('%9', transcript)
        assert restart.call_count == 1
        assert restart.call_args.kwargs == {'auto': 'idle'}
        check.return_value = update.replace('2.1', '2.2')
        assert ctx_guard.idle_update_restart('%9', transcript)
        assert restart.call_count == 2


def test_idlewatch_checks_update_at_five_minutes():
    with mock.patch.object(ctx_guard, 'idle_update_restart', return_value=True) as restart:
        typed, waits, paths, clock = _idle_watch_run()
    assert restart.called and not typed
    assert clock[0] - T0 == 5 * 60


def test_codex_write_task_links_ignored_tool_dirs():
    # A bug: the implement worktree lacked the ignored .tools/godot, so checks could not run
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        (root / '.tools' / 'godot').mkdir(parents=True)
        (root / 'deps').mkdir()
        with mock.patch.object(codex_delegate, 'ROOT', root), mock.patch.object(codex_delegate, 'CODEX_CFG', {}):
            assert codex_delegate.job_dirs({'mode': 'implement', 'add_dirs': []}) == [str(root / '.tools')]
            assert codex_delegate.job_dirs({'mode': 'review', 'add_dirs': []}) == []
            assert codex_delegate.job_dirs({'mode': 'implement', 'add_dirs': ['.tools']}) == [str(root / '.tools')]
        with mock.patch.object(codex_delegate, 'ROOT', root), \
                mock.patch.object(codex_delegate, 'CODEX_CFG', {'link_dirs': ['deps', 'absent']}):
            assert codex_delegate.job_dirs({'mode': 'implement', 'add_dirs': []}) == [str(root / 'deps')]


def test_codex_copies_ignored_paths_the_task_names_and_reports_blocked():
    # bug 20261124-024500: the brief under ignored .superpowers/ was absent from the worktree; cx-051 changed nothing
    import tempfile
    import subprocess as sp
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve() / 'proj'
        (root / '.superpowers' / 'sdd').mkdir(parents=True)
        (root / '.gitignore').write_text('.superpowers/\n')
        (root / '.superpowers' / 'sdd' / 'brief.md').write_text('do x\n')
        (root / 'src').mkdir(); (root / 'src' / 'a.py').write_text('')
        sp.run(['git', 'init', '-q'], cwd=root, check=True)
        work = Path(d).resolve() / 'wt'; (work / 'src').mkdir(parents=True)
        with mock.patch.object(codex_delegate, 'ROOT', root):
            body = 'Read first: `.superpowers/sdd/brief.md`. Edit src/a.py, not /etc/passwd or .superpowers/none.md.'
            assert codex_delegate.ignored_refs(body) == ['.superpowers/sdd/brief.md']
            assert codex_delegate.ignored_refs(f'see {root}/.superpowers/sdd/brief.md.') == ['.superpowers/sdd/brief.md']
            assert codex_delegate.copy_ignored(work, ['.superpowers/sdd/brief.md']) == ['.superpowers/sdd/brief.md']
            assert (work / '.superpowers' / 'sdd' / 'brief.md').read_text() == 'do x\n'
            assert codex_delegate.copy_ignored(work, ['.superpowers/sdd/brief.md']) == []      # already there
        last = Path(d) / 'last.md'
        last.write_text('Blocked: the `.superpowers` directory is absent.\nmore')
        assert codex_delegate.blocked_answer(last, ['no changes']).startswith('Blocked: the')
        assert codex_delegate.blocked_answer(last, [' 1 file changed']) == ''
        last.write_text('Done. Not blocked.')
        assert codex_delegate.blocked_answer(last, ['no changes']) == ''


def test_codex_patch_covers_nested_git_repos():
    # a bug: edits in git-ignored nested repos (a framework checkout) were missing from changes.patch
    import tempfile
    import subprocess as sp
    from pathlib import Path
    def g(cwd, *a):
        return sp.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *a], cwd=cwd, capture_output=True, text=True, check=True).stdout
    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve() / 'proj'
        (root / 'fw' / 'src').mkdir(parents=True)
        g(root, 'init', '-q'); (root / '.gitignore').write_text('/fw/\n'); g(root, 'add', '.'); g(root, 'commit', '-qm', 'o')
        fw = root / 'fw'
        g(fw, 'init', '-q'); (fw / 'src' / 'a.cs').write_text('one\n'); g(fw, 'add', '.'); g(fw, 'commit', '-qm', 'f')
        (fw / 'src' / 'a.cs').write_text('one\nowner wip\n')       # uncommitted owner work is in the snapshot
        work = Path(d).resolve() / 'wt'
        with mock.patch.object(codex_delegate, 'ROOT', root), mock.patch.object(codex_delegate, 'STATE', Path(d).resolve()):
            assert codex_delegate.nested_repos() == ['fw']
            g(root, 'worktree', 'add', '-q', '--detach', str(work), 'HEAD')
            assert codex_delegate.nested_setup('cx-1', work, ['other.py']) == []
            # a bug: --files given as absolute paths under ROOT must name the nested repo too
            assert codex_delegate.nested_setup('cx-1', work, [str(root / 'fw' / 'src' / 'a.cs')]) == ['fw']
            assert codex_delegate.project_rel('./fw/src/a.cs') == 'fw/src/a.cs'
            assert codex_delegate.project_rel('/elsewhere/fw/a.cs') == 'elsewhere/fw/a.cs'
            assert (work / 'fw' / 'src' / 'a.cs').read_text() == 'one\nowner wip\n'
            (work / 'fw' / 'src' / 'a.cs').write_text('one\nowner wip\ncodex\n')
            patch, stat = codex_delegate.nested_patch(work, ['fw'])
            assert '+++ b/fw/src/a.cs' in patch and '+codex' in patch and 'owner wip' not in patch.split('@@')[-1].split('+codex')[1]
            assert stat and stat[0].startswith('fw: 1 file changed')
            (Path(d) / 'p.patch').write_text(patch)
            sp.run(['git', 'apply', str(Path(d) / 'p.patch')], cwd=root, check=True)
            assert (fw / 'src' / 'a.cs').read_text() == 'one\nowner wip\ncodex\n'
            # a bug: a named file copied in first made fw/ exist, so the nested worktree was skipped
            assert codex_delegate.nested_named(['fw/src/a.cs', 'other.py']) == ['fw']
            assert codex_delegate.copy_ignored(work, ['fw/src/a.cs']) == []
            assert (work / 'fw' / 'src' / 'a.cs').read_text() == 'one\nowner wip\ncodex\n'
            src = Path(codex_delegate.__file__).read_text()
            assert src.index('nested = nested_setup(tid, work') < src.index('links += copy_ignored(work'), 'nested before copy'
            assert 'could not be captured' in src
            codex_delegate.nested_remove(work)
            assert not (work / 'fw').exists()


def test_compact_helper_waits_for_lock():
    import fcntl
    import threading
    import time
    with tempfile.TemporaryDirectory() as directory, mock.patch.object(ctx_guard, 'STATE', directory):
        os.mkdir(os.path.join(directory, 'aug_input'))
        with open(os.path.join(directory, 'aug_input', 'input_lease.lock'), 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            started = threading.Event()
            typed = threading.Event()
            def helper():
                started.set()
                ctx_guard._typo_keys('%1', '/compact', literal=True)
            with mock.patch.object(ctx_guard.session_api, 'send', side_effect=lambda *a, **k: typed.set()) as send:
                worker = threading.Thread(target=helper)
                worker.start()
                try:
                    assert started.wait(1)
                    assert not typed.wait(0.05), 'typed while console holds lease'
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                worker.join(2)
                assert not worker.is_alive() and typed.is_set()
                send.assert_called_once_with('%1', '/compact', submit=False, how='type')
            fcntl.flock(lock, fcntl.LOCK_EX)
            real_writing = ctx_guard.helper_writing
            with mock.patch.object(ctx_guard, 'helper_writing', side_effect=lambda: real_writing(0.03)), \
                    mock.patch.object(ctx_guard, 'clog') as log, \
                    mock.patch.object(ctx_guard.session_api, 'keys') as keys:
                ctx_guard._typo_keys('%1', 'Enter')
                keys.assert_called_once_with('%1', 'Enter')
                log.assert_called_once_with('input lease timeout: helper typing anyway')
            fcntl.flock(lock, fcntl.LOCK_UN)


def test_helper_types_when_lock_directory_is_a_file():
    with tempfile.TemporaryDirectory() as directory, mock.patch.object(ctx_guard, 'STATE', directory):
        with open(os.path.join(directory, 'aug_input'), 'w') as obstacle:
            obstacle.write('not a directory')
        with mock.patch.object(ctx_guard, 'clog') as log, \
                mock.patch.object(ctx_guard.session_api, 'keys') as keys:
            ctx_guard._typo_keys('%1', 'Enter')
            keys.assert_called_once_with('%1', 'Enter')
            log.assert_called_once()
            assert 'helper typing anyway' in log.call_args.args[0]


def test_tool_hook_writes_session_record_once():
    record = mock.Mock()
    _hook('tool', ctx=1234, write_session_record=record)
    record.assert_called_once()
    payload, state = record.call_args.args
    assert payload['hook_event_name'] == 'PostToolUse'
    assert state == 'busy'
    assert record.call_args.kwargs == {'ctx': 1234}


def test_tool_hook_writes_session_record_while_spend_paused():
    record = mock.Mock()
    try:
        _hook('tool', spend={'status': 'trip', 'reason': 'test'}, write_session_record=record)
    except KeyError:
        pass        # paused: the hook prints a systemMessage, not hookSpecificOutput
    record.assert_called_once()
    assert record.call_args.args[1] == 'busy'


def test_session_record_tracks_running_tool():
    with tempfile.TemporaryDirectory() as directory, mock.patch.object(ctx_guard, 'STATE', directory):
        path = os.path.join(directory, 'sessions', 'tool-test.json')
        payload = dict(session_id='tool-test', hook_event_name='PreToolUse', tool_name='Bash')
        ctx_guard.write_session_record(payload, 'busy')
        assert ctx_guard.read_session_record(path)['tool'] == 'Bash'
        ctx_guard.write_session_record(dict(payload, agent_id='child', tool_name='Read'))
        assert ctx_guard.read_session_record(path)['tool'] == 'Bash'
        for event in ('PostToolUse', 'Stop'):
            ctx_guard.write_session_record(payload)
            ctx_guard.write_session_record(dict(payload, hook_event_name=event))
            assert ctx_guard.read_session_record(path)['tool'] is None


def test_pick_forged_cases():
    for command in (
        './hx route pick set',
        './hx route pick clear',
        'hx route pick set --row edit',
        'python3 .claude/harness/route_run.py pick set',
        'python3 route_run.py pick clear',
        '"./hx" "route" "pick" "set"',
        'echo "{}" > .claude/harness/state/route/next_pick.json',
        'rm -f next_pick.json',
    ):
        assert spend_guard.pick_forged({'tool_name': 'Bash', 'tool_input': {'command': command}}), command
    for command in (
        "git commit -q -F - <<'EOF'\nPicks live in state/route/next_pick.json, taken once.\nEOF",
        'grep -n next_pick .claude/harness/route_run.py; cat .claude/harness/state/route/next_pick.json',
        './hx route pick show',
    ):
        assert not spend_guard.pick_forged({'tool_name': 'Bash', 'tool_input': {'command': command}}), command
    for tool in ('ctx_execute', 'mcp__context-mode__ctx_execute'):
        for code in (
            'subprocess.run(["./hx", "route", "pick", "set"])',
            'subprocess.run(["python3", "route_run.py", "pick", "clear"])',
            'open(".claude/harness/state/route/next_pick.json", "w").write("{}")',
        ):
            assert spend_guard.pick_forged({'tool_name': tool, 'tool_input': {'code': code}}), (tool, code)
    for tool in ('Write', 'Edit', 'MultiEdit', 'NotebookEdit'):
        assert spend_guard.pick_forged(
            {'tool_name': tool, 'tool_input': {'file_path': '/proj/.claude/harness/state/route/next_pick.json'}}
        ), tool
        assert not spend_guard.pick_forged(
            {'tool_name': tool, 'tool_input': {'file_path': '/proj/.claude/harness/state/route/other.json'}}
        ), tool
    assert spend_guard.pick_forged(
        {'tool_name': 'NotebookEdit', 'tool_input': {'notebook_path': '/proj/next_pick.json'}}
    )
    assert not spend_guard.pick_forged(
        {'tool_name': 'Edit', 'tool_input': {'file_path': '/proj/next_pick.json/other.py'}}
    )
    assert not spend_guard.pick_forged(
        {'tool_name': 'Read', 'tool_input': {'file_path': '/proj/.claude/harness/state/route/next_pick.json'}}
    )
    for command in (
        './hx route pick options',
        './hx route pick show',
        'python3 .claude/harness/route_run.py pick options',
        'python3 .claude/harness/route_run.py pick show',
        './hx route run "slice"',
        'grep -n "pick set" README.md',
    ):
        assert not spend_guard.pick_forged({'tool_name': 'Bash', 'tool_input': {'command': command}}), command
    for code in (
        'subprocess.run(["./hx", "route", "pick", "options"])',
        'subprocess.run(["./hx", "route", "pick", "show"])',
        'subprocess.run(["./hx", "route", "run", "slice"])',
    ):
        assert not spend_guard.pick_forged({'tool_name': 'ctx_execute', 'tool_input': {'code': code}}), code


def test_pre_hook_denies_forged_pick_and_allows_read_only_pick():
    def run_pre(payload):
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for name, value in (('parked_block', ''), ('frozen_block', ''), ('write_session_record', None),
                                ('mark_attention', None)):
                stack.enter_context(mock.patch.object(ctx_guard, name, return_value=value))
            stack.enter_context(mock.patch('tool_rules.check', return_value=('', '')))
            for name, value in (('_guard', object()), ('tripped', False), ('gate_event', ''),
                                ('check', {'status': 'ok', 'reason': ''})):
                stack.enter_context(mock.patch.object(spend_guard, name, return_value=value))
            stack.enter_context(mock.patch.object(sys, 'argv', ['ctx_guard.py', 'pre']))
            stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))))
            with contextlib.redirect_stdout(out):
                rc = ctx_guard.main()
        assert rc == 0, rc
        text = out.getvalue().strip()
        return json.loads(text) if text else None

    for denied in (
        {'tool_name': 'Bash', 'tool_input': {'command': './hx route pick set'}},
        {'tool_name': 'Bash', 'tool_input': {'command': 'python3 route_run.py pick clear'}},
        {'tool_name': 'Write', 'tool_input': {'file_path': '/proj/.claude/harness/state/route/next_pick.json'}},
    ):
        res = run_pre(denied)
        assert res is not None, denied
        hook = res['hookSpecificOutput']
        assert hook['hookEventName'] == 'PreToolUse'
        assert hook['permissionDecision'] == 'deny'
        assert hook['permissionDecisionReason'] == 'Only the owner sets a route pick: it is set in the console Route view'
    for allowed in (
        {'tool_name': 'Bash', 'tool_input': {'command': './hx route pick options'}},
        {'tool_name': 'Bash', 'tool_input': {'command': './hx route pick show'}},
        {'tool_name': 'Bash', 'tool_input': {'command': './hx route run "slice"'}},
    ):
        assert run_pre(allowed) is None, allowed


def test_behind_note_names_the_newer_source_version_and_is_silent_when_current():
    # bug 20261204-201845-VoiceCloner: a session open for 13 hours reported its old hook line (1.0.327) as current
    d = tempfile.mkdtemp()
    src, proj = os.path.join(d, 'src'), os.path.join(d, 'proj')
    os.makedirs(src)
    os.makedirs(proj)
    with open(os.path.join(src, 'install.py'), 'w') as f:
        f.write("x = 1\nVERSION = '1.0.330'\n")
    with mock.patch.dict(os.environ, {'HARNESS_SOURCE': ''}):
        n = ctx_guard.behind_note(proj, {'harness_version': '1.0.327', 'source': src})
        assert '1.0.327' in n and '1.0.330 is available' in n and './hx update' in n, n
        assert ctx_guard.behind_note(proj, {'harness_version': '1.0.330', 'source': src}) == ''
        assert ctx_guard.behind_note(proj, {'harness_version': '1.0.331', 'source': src}) == ''   # numeric, not text
        assert ctx_guard.behind_note(proj, {'harness_version': '1.0.99', 'source': src}).startswith('HARNESS BEHIND')
        assert ctx_guard.behind_note(proj, {'source': src}) == ''                 # no installed version recorded
        os.makedirs(os.path.join(proj, 'templates', 'harness'))
        with open(os.path.join(proj, 'install.py'), 'w') as f:
            f.write('')
        assert ctx_guard.behind_note(proj, {'harness_version': '1.0.1', 'source': src}) == ''  # the harness repo


def test_behind_note_reads_the_committed_version_not_the_working_tree():
    # bug 20261216-100204: ./hx update installs from the last commit, so a VERSION raised only in the
    # working tree must not nag 'HARNESS BEHIND' with nothing to install
    d = tempfile.mkdtemp()
    src, proj = os.path.join(d, 'src'), os.path.join(d, 'proj')
    os.makedirs(src)
    os.makedirs(proj)
    with open(os.path.join(src, 'install.py'), 'w') as f:
        f.write("VERSION = '1.0.330'\n")
    git = ['git', '-C', src, '-c', 'user.name=t', '-c', 'user.email=t@t']
    subprocess.run(git[:3] + ['init', '-q'], check=True)
    subprocess.run(git + ['add', 'install.py'], check=True)
    subprocess.run(git + ['commit', '-qm', 'v'], check=True)
    with open(os.path.join(src, 'install.py'), 'w') as f:
        f.write("VERSION = '1.0.331'\n")
    with mock.patch.dict(os.environ, {'HARNESS_SOURCE': ''}):
        assert ctx_guard.behind_note(proj, {'harness_version': '1.0.330', 'source': src}) == ''
        assert '1.0.330 is available' in ctx_guard.behind_note(proj, {'harness_version': '1.0.329', 'source': src})



def test_live_notes_off_keeps_the_verify_prompt_hook_silent():
    # DEMO 20261205-072718: ./hx verify's 'small context: no reminder' failed while the harness source's install.py
    # was one VERSION ahead of the project: the prompt hook added HARNESS BEHIND. Verify sets HARNESS_LIVE_NOTES=0.
    with _fresh_notes():
        behind = 'HARNESS BEHIND: this project runs harness 1.0.342; 1.0.343 is available.'
        with mock.patch.dict(os.environ, {'HARNESS_LIVE_NOTES': '1'}):
            assert 'HARNESS BEHIND' in _hook('prompt', behind_note=behind)
        with mock.patch.dict(os.environ, {'HARNESS_LIVE_NOTES': '0'}):
            assert _hook('prompt', behind_note=behind) == ''
    harness = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'harness.py')).read()
    assert "'HARNESS_LIVE_NOTES': '0'" in harness


STEER_REASON = 'Only the owner steers a route run: the owner types ! ./hx route steer RUN "text"'
FALLBACK_REASON = 'Only the owner approves model fallbacks: stop and ask; the owner types ! ./hx route allow-fallback'


def _run_pre_hook(payload):
    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        for name, value in (('parked_block', ''), ('frozen_block', ''), ('write_session_record', None),
                            ('mark_attention', None)):
            stack.enter_context(mock.patch.object(ctx_guard, name, return_value=value))
        stack.enter_context(mock.patch('tool_rules.check', return_value=('', '')))
        for name, value in (('_guard', object()), ('tripped', False), ('gate_event', ''),
                            ('check', {'status': 'ok', 'reason': ''})):
            stack.enter_context(mock.patch.object(spend_guard, name, return_value=value))
        stack.enter_context(mock.patch.object(sys, 'argv', ['ctx_guard.py', 'pre']))
        stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))))
        with contextlib.redirect_stdout(out):
            rc = ctx_guard.main()
    assert rc == 0, rc
    text = out.getvalue().strip()
    return json.loads(text) if text else None


def _denied_reason(payload):
    res = _run_pre_hook(payload)
    assert res is not None, payload
    hook = res['hookSpecificOutput']
    assert hook['hookEventName'] == 'PreToolUse', hook
    assert hook['permissionDecision'] == 'deny', hook
    return hook['permissionDecisionReason']


def test_steer_command_denied_for_model():
    for command in (
        './hx route steer 20261210-055837 "use the cache"',
        'hx route steer RUN "text"',
        'python3 .claude/harness/route_run.py steer RUN "text"',
        'python3 route_run.py steer RUN "text"',
        'python3 .claude/harness/route_steer.py RUN "text"',
        './.claude/harness/route_steer.py RUN "text"',
        'cd /proj && python3 -u route_steer.py RUN "text"',
        'command ./route_steer.py RUN text',
        'command -p -- ./route_steer.py RUN text',
        'env FOO=1 ./route_steer.py RUN text',
    ):
        payload = {'tool_name': 'Bash', 'tool_input': {'command': command}}
        with mock.patch.object(spend_guard, '_invocation_text', wraps=spend_guard._invocation_text) as wrapped:
            assert spend_guard.owner_steer_command(payload), command
            assert wrapped.called, command
        assert _denied_reason(payload) == STEER_REASON, command
    for code in (
        'subprocess.run(["python3", "route_steer.py", "RUN", "text"])',
        'subprocess.run(["./hx", "route", "steer", "RUN", "text"])',
        'subprocess.run(["python3", "route_run.py", "steer", "RUN", "text"])',
    ):
        payload = {'tool_name': 'ctx_execute', 'tool_input': {'code': code}}
        assert spend_guard.owner_steer_command(payload), code
        assert _denied_reason(payload) == STEER_REASON, code


def test_steer_words_in_quoted_note_allowed():
    for command in (
        'git commit -q -m "guard: only the owner runs hx route steer or route_steer.py"',
        'git commit -m "document ./hx route steer" && python3 --version',
        'git commit -m "document route_run.py steer and ./route_steer.py" ; python3 --version',
        "git commit -q -F - <<'EOF'\nBlock ./hx route steer and python3 route_steer.py for the model.\nEOF",
        "git commit -q -F - <<'EOF'\nDocument ./hx route steer\nEOF\npython3 --version",
        './hx note "the owner types ./hx route steer RUN text"',
        "echo 'route_run.py steer is owner-only'",
        'grep -n steer .claude/harness/route_steer.py',
        'command -v ./route_steer.py',
    ):
        payload = {'tool_name': 'Bash', 'tool_input': {'command': command}}
        assert not spend_guard.owner_steer_command(payload), command
        assert not spend_guard.steer_forged(payload), command
        assert _run_pre_hook(payload) is None, command


def test_steer_file_write_denied():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'runs', '20261210-055837', 'steer.jsonl')
        spaced = os.path.join(tmp, 'run state', 'steer.jsonl')
        copy = os.path.join(tmp, 'copy.jsonl')
        for payload in (
            {'tool_name': 'Bash', 'tool_input': {'command': 'echo \'{"text":"x"}\' >> ' + path}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'printf x >> "run state/steer.jsonl"'}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'printf x >> "' + spaced + '"'}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'printf x | tee -a ' + path}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'printf x | tee -a "' + spaced + '"'}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'rm -f ' + path}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'cp ' + copy + ' "' + spaced + '"'}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'mv ' + path + ' ' + copy}},
            {'tool_name': 'Write', 'tool_input': {'file_path': path, 'content': '{"text": "x"}\n'}},
            {'tool_name': 'Edit', 'tool_input': {'file_path': path, 'old_string': 'a', 'new_string': 'b'}},
        ):
            assert spend_guard.steer_forged(payload), payload
            assert _denied_reason(payload) == STEER_REASON, payload
        for payload in (
            {'tool_name': 'Bash', 'tool_input': {'command': 'cat ' + path}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'cat steer.jsonl > copy.jsonl'}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'cat "' + spaced + '" > "' + copy + '"'}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'cp steer.jsonl copy.jsonl'}},
            {'tool_name': 'Bash', 'tool_input': {'command': 'cat steer.jsonl | tee copy.jsonl'}},
            {'tool_name': 'Write', 'tool_input': {'file_path': path + '.bak'}},
            {'tool_name': 'Read', 'tool_input': {'file_path': path}},
        ):
            assert not spend_guard.steer_forged(payload), payload
            assert _run_pre_hook(payload) is None, payload


def test_allow_fallback_guard_unchanged():
    for command in ('./hx route allow-fallback', 'python3 .claude/harness/route_run.py allow-fallback 30'):
        payload = {'tool_name': 'Bash', 'tool_input': {'command': command}}
        assert spend_guard.owner_only_command(payload), command
        assert not spend_guard.owner_steer_command(payload), command
        assert _denied_reason(payload) == FALLBACK_REASON, command
    payload = {'tool_name': 'Bash', 'tool_input': {'command': 'git commit -q -m "ask before hx route allow-fallback"'}}
    assert not spend_guard.owner_only_command(payload)
    assert _run_pre_hook(payload) is None
    forged_q = {
        'tool_name': 'AskUserQuestion',
        'tool_input': {
            'questions': [{'header': 'Fallback', 'question': 'Approve fallback?'}],
            'answers': {'Approve fallback?': 'Approve 30 min'},
        },
    }
    assert spend_guard.fallback_prompt_forged(forged_q)
    assert not spend_guard.fallback_prompt_forged({
        'tool_name': 'AskUserQuestion',
        'tool_input': {'questions': [{'header': 'Fallback', 'question': 'Approve fallback?'}]},
    })


def test_proposer_note_at_session_start():
    root = tempfile.mkdtemp()
    proposer_inbox.add(root, {'id': 'f1', 'title': 'Fix null check', 'file': 'src/a.py', 'line': 42})
    proposer_inbox.add(root, {'id': 'f2', 'title': 'Drop dead branch', 'file': 'src/b.py', 'line': 17})
    with _fresh_notes(), mock.patch.object(ctx_guard, 'ROOT', root):
        out = _hook('start', proposer_note=ctx_guard.proposer_note)
    assert 'PROPOSER: 2 open finding(s); ./hx proposer list' in out, out


def test_proposer_note_absent_when_inbox_empty():
    root = tempfile.mkdtemp()
    assert proposer_inbox.note(root) == ''
    with _fresh_notes(), mock.patch.object(ctx_guard, 'ROOT', root):
        out = _hook('start', proposer_note=ctx_guard.proposer_note)
    assert 'PROPOSER:' not in out, out


def _in_proposer_home(fn):
    def run():
        with _proposer_home():
            fn()
    run.__name__ = fn.__name__
    return run


def test_proposer_idle_prompt_silent_when_drive_manual_or_daemon_stopped():
    root, st = tempfile.mkdtemp(), tempfile.mkdtemp()
    proposer_inbox.add(root, {'id': 'p1', 'title': 'Tighten retry', 'file': 'app.py', 'line': 88})
    t = os.path.join(st, 't.jsonl')
    open(t, 'w').write('')

    def fired(drive=None, stopped=False):
        typed = []
        with _note_root(root), _proposer_home(drive), \
                mock.patch.object(ctx_guard, 'STATE', tempfile.mkdtemp()), \
                mock.patch.object(ctx_guard, 'PARKED', os.path.join(st, 'parked')), \
                mock.patch.dict(ctx_guard.CONFIG, {}, clear=True), \
                mock.patch.object(ctx_guard, 'turn_idle', return_value=True), \
                mock.patch.object(ctx_guard, 'wait_note', return_value=''), \
                mock.patch.object(ctx_guard, '_helper_waiting', return_value=False), \
                mock.patch.object(ctx_guard, 'live_work', return_value=0), \
                mock.patch.object(ctx_guard, 'idle_minutes', return_value=20.0), \
                mock.patch.object(ctx_guard, 'live_usage', return_value=(10, 40)), \
                mock.patch.object(ctx_guard, 'note_when_idle', side_effect=lambda *a, **k: typed.append(a) or True), \
                mock.patch.object(providers, 'proposer_enabled', return_value=True), \
                mock.patch.object(spend_guard, 'tripped', return_value=False), \
                mock.patch.object(disk_guard, 'tripped', return_value=False):
            if stopped:
                home = proposer_daemon.home_dir(None, None)
                home.mkdir(parents=True, exist_ok=True)
                proposer_daemon.write_status(home, 'stopped', last=proposer_daemon.STOPPED_LAST)
            ctx_guard.proposer_idle_prompt('%9', t, 15)
        return len(typed)

    assert fired() == 1
    assert fired(drive='manual') == 0
    assert fired(stopped=True) == 0


@_in_proposer_home
def test_proposer_idle_prompt_typed_once():
    root, st = tempfile.mkdtemp(), tempfile.mkdtemp()
    proposer_inbox.add(root, {'id': 'p1', 'title': 'Tighten retry', 'file': 'app.py', 'line': 88})
    t = os.path.join(st, 't.jsonl')
    open(t, 'w').write(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'text', 'text': 'All done.'}]}}) + '\n')
    clock = [1_700_000_000.0]
    typed, logs = [], []

    def fake_type(pane, text, what, stale=None, **kw):
        assert stale is None or stale() is None
        typed.append((pane, text, what))
        return True

    with _note_root(root) as pending, \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'PARKED', os.path.join(st, 'parked')), \
            mock.patch.dict(ctx_guard.CONFIG, {'stall_nudge': False}, clear=True), \
            mock.patch.object(ctx_guard, '_claim_idle_watch'), \
            mock.patch.object(ctx_guard, '_idle_watch_owner', return_value=os.getpid()), \
            mock.patch.object(ctx_guard, 'pane_runs_claude', return_value=True), \
            mock.patch.object(ctx_guard, 'idle_update_restart', return_value=False), \
            mock.patch.object(ctx_guard, 'turn_idle', return_value=True), \
            mock.patch.object(ctx_guard, 'wait_note', return_value=''), \
            mock.patch.object(ctx_guard, '_helper_waiting', return_value=False), \
            mock.patch.object(ctx_guard, 'live_work', return_value=0), \
            mock.patch.object(ctx_guard, 'idle_minutes', return_value=20.0), \
            mock.patch.object(ctx_guard, 'live_usage', return_value=(10, 40)), \
            mock.patch.object(ctx_guard, 'type_when_idle', side_effect=fake_type), \
            mock.patch.object(ctx_guard, 'clog', side_effect=logs.append), \
            mock.patch.object(providers, 'proposer_enabled', return_value=True), \
            mock.patch.object(spend_guard, 'tripped', return_value=False), \
            mock.patch.object(disk_guard, 'check', return_value={'status': 'ok'}):
        assert ctx_guard.idle_watch('%9', t, wait=lambda s: None, now=lambda: clock[0]) == 0
        expected = (
            'PROPOSER: no owner task is waiting. Take one Proposer finding: p1 Tighten retry app.py:88. '
            'Work it with one ./hx route run (judge as usual, never --apply unread), '
            'then ./hx proposer done p1 --why "..." or ./hx proposer drop p1 --why "...". '
            'Owner tasks always come first.'
        )
        assert len(typed) == 1 and typed[0][0] == '%9' and typed[0][1] == 'hx: 1 note pending', typed
        assert '[proposer idle prompt] ' + expected + '\n' in pending(), pending()
        prompted = os.path.join(st, 'proposer_prompted')
        assert os.path.isfile(prompted)
        assert abs(ctx_guard.read_epoch(prompted) - clock[0]) < 1.0
        assert any('p1' in m and 'PROPOSER:' in m for m in logs), logs
        clock[0] += 300.0
        assert ctx_guard.proposer_idle_prompt('%9', t, 15, now=lambda: clock[0]) is False
        assert len(typed) == 1, typed


@_in_proposer_home
def test_proposer_idle_prompt_blocked():
    root, st = tempfile.mkdtemp(), tempfile.mkdtemp()
    proposer_inbox.add(root, {'id': 'p1', 'title': 'Tighten retry', 'file': 'app.py', 'line': 88})
    t = os.path.join(st, 't.jsonl')
    open(t, 'w').write(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'text', 'text': 'All done.'}]}}) + '\n')
    parked = os.path.join(st, 'parked')
    prompted = os.path.join(st, 'proposer_prompted')
    now_ts = 1_700_000_000.0
    typed = []
    with mock.patch.object(ctx_guard, 'ROOT', root), \
            mock.patch.object(ctx_guard, 'STATE', st), \
            mock.patch.object(ctx_guard, 'PARKED', parked), \
            mock.patch.dict(ctx_guard.CONFIG, {}, clear=True), \
            mock.patch.object(ctx_guard, 'turn_idle', return_value=True), \
            mock.patch.object(ctx_guard, 'wait_note', return_value=''), \
            mock.patch.object(ctx_guard, '_helper_waiting', return_value=False), \
            mock.patch.object(ctx_guard, 'live_work', return_value=0), \
            mock.patch.object(ctx_guard, 'idle_minutes', return_value=20.0), \
            mock.patch.object(ctx_guard, 'live_usage', return_value=(10, 40)), \
            mock.patch.object(ctx_guard, 'type_when_idle', side_effect=lambda *a, **k: typed.append(a) or True), \
            mock.patch.object(ctx_guard, 'clog'), \
            mock.patch.object(providers, 'proposer_enabled', return_value=True), \
            mock.patch.object(spend_guard, 'tripped', return_value=False), \
            mock.patch.object(disk_guard, 'check', return_value={'status': 'ok'}):
        open(parked, 'w').write('0\n')
        assert ctx_guard.proposer_idle_prompt('%9', t, 15, now=lambda: now_ts) is False
        assert typed == [], typed
        os.remove(parked)
        with mock.patch.object(spend_guard, 'tripped', return_value=True):
            assert ctx_guard.proposer_idle_prompt('%9', t, 15, now=lambda: now_ts) is False
            assert typed == [], typed
        with mock.patch.object(ctx_guard, 'live_usage', return_value=(10, 80)):
            assert ctx_guard.proposer_idle_prompt('%9', t, 15, now=lambda: now_ts) is False
            assert typed == [], typed
        open(prompted, 'w').write('%.3f\n' % (now_ts - 30 * 60))
        assert ctx_guard.proposer_idle_prompt('%9', t, 15, now=lambda: now_ts) is False
        assert typed == [], typed
        os.remove(prompted)
        with mock.patch.dict(ctx_guard.CONFIG, {'proposer': {'idle_prompt': False}}):
            assert ctx_guard.proposer_idle_prompt('%9', t, 15, now=lambda: now_ts) is False
            assert typed == [], typed


def test_session_start_survives_ensure_failure():
    root = tempfile.mkdtemp()
    logs = []
    with _fresh_notes(), \
            mock.patch.object(ctx_guard, 'ROOT', root), \
            mock.patch.dict(ctx_guard.CONFIG, {'harness_version': '1.0.404'}), \
            mock.patch.object(ctx_guard, 'clog', side_effect=logs.append), \
            mock.patch.object(providers, 'proposer_enabled', return_value=True), \
            _proposer_home(), \
            mock.patch.object(proposer_daemon, 'ensure', side_effect=RuntimeError('ensure boom')) as ens:
        out = _hook('start', proposer_ensure=ctx_guard.proposer_ensure,
                    last_cp=('## CP1 test', '## CP1 test\n- Next: keep going'),
                    park_note='PARKED: fixture')
    ens.assert_called_once_with(root, '1.0.404')
    assert 'RESUME' in out and 'keep going' in out and 'PARKED: fixture' in out, out
    assert any('ensure boom' in m for m in logs), logs


@contextlib.contextmanager
def _proposer_home(drive=None):
    """A temp proposer home through the env variable (restored on exit); drive.json written only when drive is given."""
    home = tempfile.mkdtemp()
    with mock.patch.dict(os.environ, {proposer_daemon.ENV_HOME: home}):
        if drive is not None:
            proposer_daemon.set_drive(drive)
        yield home


def _start_with_drive(drive=None):
    root = tempfile.mkdtemp()
    logs = []
    with _fresh_notes(), _proposer_home(drive), \
            mock.patch.object(ctx_guard, 'ROOT', root), \
            mock.patch.dict(ctx_guard.CONFIG, {'harness_version': '1.0.404'}), \
            mock.patch.object(ctx_guard, 'clog', side_effect=logs.append), \
            mock.patch.object(providers, 'proposer_enabled', return_value=True), \
            mock.patch.object(proposer_daemon, 'ensure') as ens:
        out = _hook('start', proposer_ensure=ctx_guard.proposer_ensure,
                    last_cp=('## CP1 test', '## CP1 test\n- Next: keep going'))
    return root, ens, out, logs


def test_proposer_ensure_skips_when_drive_manual():
    _root, ens, out, _logs = _start_with_drive('manual')
    ens.assert_not_called()
    assert 'RESUME' in out, out


def test_proposer_ensure_runs_when_drive_auto():
    root, ens, _out, _logs = _start_with_drive('auto')
    ens.assert_called_once_with(root, '1.0.404')


def test_proposer_ensure_runs_when_drive_file_missing():
    root, ens, _out, _logs = _start_with_drive(None)
    ens.assert_called_once_with(root, '1.0.404')


def test_proposer_ensure_drive_read_error_does_not_raise():
    root = tempfile.mkdtemp()
    logs = []
    with _proposer_home(), \
            mock.patch.object(ctx_guard, 'ROOT', root), \
            mock.patch.object(ctx_guard, 'clog', side_effect=logs.append), \
            mock.patch.object(providers, 'proposer_enabled', return_value=True), \
            mock.patch.object(proposer_daemon, 'get_drive', side_effect=OSError('drive boom')) as gd, \
            mock.patch.object(proposer_daemon, 'ensure') as ens:
        assert ctx_guard.proposer_ensure() is None
    gd.assert_called_once_with()
    ens.assert_not_called()
    assert len(logs) == 1 and 'drive boom' in logs[0], logs


def test_quota_note_text_and_error():
    with mock.patch.object(quota_note, 'note', return_value='QUOTA: test note'):
        assert ctx_guard.quota_note_text() == 'QUOTA: test note'
    with mock.patch.object(quota_note, 'note', side_effect=Exception('boom')):
        assert ctx_guard.quota_note_text() == ''
    with mock.patch.object(quota_note, 'note', return_value=''):
        assert ctx_guard.quota_note_text() == ''


PARK_OVERRIDE_DENY = 'Only the owner grants a park override: stop and wait; the owner types ! ./hx park-override 30'


def _park_override_decision(command):
    """The pre-hook decision for a Bash command; also proves that the park override rule looked at it."""
    with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': tempfile.mkdtemp()}), \
            mock.patch.object(park_override, 'owner_command', wraps=park_override.owner_command) as rule:
        decision = _hook('pre', payload={'tool_name': 'Bash', 'tool_input': {'command': command}})
    assert rule.call_count == 1, rule.call_args_list
    return decision


def test_hook_denies_park_override_command():
    decision = _park_override_decision('./hx park-override 30')
    assert decision == {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                        'permissionDecisionReason': PARK_OVERRIDE_DENY}, decision


def test_hook_allows_grep_park_override():
    decision = _park_override_decision('grep park-override docs/x')
    assert (decision or {}).get('permissionDecisionReason') != PARK_OVERRIDE_DENY, decision


def test_hook_allows_echo_park_override():
    decision = _park_override_decision('echo park-override')
    assert (decision or {}).get('permissionDecisionReason') != PARK_OVERRIDE_DENY, decision


def test_hook_denies_wrapped_park_override_command():
    for command in ('env ./hx park-override', 'sudo ./hx park-override 30', 'FOO=1 ./hx park-override',
                    'python3 .claude/harness/harness.py park-override', 'bash -c "./hx park-override 60"',
                    'time ./hx park-override'):
        decision = _park_override_decision(command)
        assert (decision or {}).get('permissionDecisionReason') == PARK_OVERRIDE_DENY, (command, decision)


def test_hook_allows_park_override_in_a_commit_message():
    decision = _park_override_decision('git commit -m "Guard ./hx park-override"')
    assert (decision or {}).get('permissionDecisionReason') != PARK_OVERRIDE_DENY, decision


def test_is_parked_counts_an_unreadable_park_file_as_parked():
    ann = ctx_guard._announce_mod()
    root = tempfile.mkdtemp()
    assert ann.is_parked(root) is False
    state = os.path.join(root, '.claude', 'harness', 'state')
    os.makedirs(state)
    for text in ('', 'garbage', '0 owner'):
        with open(os.path.join(state, 'parked'), 'w') as f:
            f.write(text)
        assert ann.is_parked(root) is True, repr(text)


def test_null_week_reading_falls_back_to_seven_day():
    data = {'week_all_pct': None, 'seven_day': {'utilization': 99}, 'session_pct': None,
            'five_hour': {'utilization': 98}}
    assert spend_guard._first(data, 'week_all_pct', 'week_percent', ('seven_day', 'utilization')) == 99
    assert spend_guard._first(data, 'session_pct', 'session_percent', ('five_hour', 'utilization')) == 98
    assert spend_guard._first({'week_all_pct': 0, 'week_percent': 5}, 'week_all_pct', 'week_percent') == 0


@contextlib.contextmanager
def _note_env():
    """A temp ROOT with its state dir and an idle, empty, fake pane. Yields (root, typed): typed is every text the
    fake session_api.send got."""
    root = tempfile.mkdtemp()
    state = os.path.join(root, '.claude', 'harness', 'state')
    os.makedirs(state)
    typed = []
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': tempfile.mkdtemp(),
                                                         'HARNESS_NO_TMUX': '1'}))
        stack.enter_context(mock.patch.dict(ctx_guard.CONFIG, {'idle_watch': False, 'updates': {'claude_restart': False}}))
        for name, value in (('ROOT', root), ('STATE', state), ('PENDING', os.path.join(state, 'compact_pending')),
                            ('PARKED', os.path.join(state, 'parked')),
                            ('COMPACT_REQ', os.path.join(state, 'compact_request')),
                            ('COMPACT_QUEUED', os.path.join(state, 'compact_queued'))):
            stack.enter_context(mock.patch.object(ctx_guard, name, value))
        for name, value in (('pane_real', True), ('turn_idle', True), ('pane_screen', ''), ('input_draft', (True, '')),
                            ('clog', None), ('give_up', None), ('mark_attention', None)):
            stack.enter_context(mock.patch.object(ctx_guard, name, return_value=value))
        for name, value in (('_guard', object()), ('start_watcher', None), ('tripped', False), ('gate_event', ''),
                            ('check', {'status': 'ok', 'reason': ''})):
            stack.enter_context(mock.patch.object(spend_guard, name, return_value=value))
        stack.enter_context(mock.patch('time.sleep'))
        stack.enter_context(mock.patch.object(ctx_guard.session_api, 'keys'))
        stack.enter_context(mock.patch.object(ctx_guard.session_api, 'send',
                                              side_effect=lambda pane, text, **kw: typed.append(text)))
        yield root, typed


def test_note_when_idle_writes_note_and_types_only_wake():
    ann = ctx_guard._announce_mod()
    with _note_env() as (root, typed):
        assert ctx_guard.note_when_idle('%9', 'body', 'ROUTE DONE') is True
        assert '[ROUTE DONE] body' in ann.take_pending(root), ann.take_pending(root)
        assert typed == ['hx: 1 note pending'], typed
        assert ctx_guard.note_when_idle('%9', 'more', 'ROUTE DONE') is True
        assert typed[1:] == ['hx: 2 notes pending'], typed
    # a failed append types the full text with the caller's own stale callback
    for failure in ({'side_effect': OSError('disk full')}, {'return_value': False}):
        with _note_env() as (root, typed), mock.patch.object(ann, 'append_pending', **failure):
            assert ctx_guard.note_when_idle('%9', 'body', 'ROUTE DONE', stale=lambda: None) is True
            assert typed == ['body'], typed


def test_note_when_idle_delivered_note_drops_wake():
    ann = ctx_guard._announce_mod()
    real, reasons = ctx_guard.type_when_idle, []

    def spy(pane, text, what, wait=None, stale=None):
        ann.clear_pending(ctx_guard.ROOT)              # a hook delivered the note while the helper waited

        def check():
            reasons.append(stale())
            return reasons[-1]
        return real(pane, text, what, wait=wait, stale=check)
    with _note_env() as (_root, typed), mock.patch.object(ctx_guard, 'type_when_idle', side_effect=spy):
        assert ctx_guard.note_when_idle('%9', 'body', 'ROUTE DONE') is None
        assert typed == [], typed
    assert len(reasons) == 1 and isinstance(reasons[0], str) and reasons[0], reasons


def test_note_when_idle_stale_queues_nothing():
    calls = []

    def batch():
        calls.append('batch')
        return 'body'

    def stale():
        calls.append('stale')
        return 'the run is already marked applied'
    with _note_env() as (root, typed):
        assert ctx_guard.note_when_idle('%9', batch, 'ROUTE DONE', stale=stale) is None
        assert calls == ['batch', 'stale'], calls
        assert ctx_guard._announce_mod().take_pending(root) == ''
        assert typed == [], typed


def test_note_when_idle_parked_types_nothing():
    ann = ctx_guard._announce_mod()
    with _note_env() as (root, typed):
        ann.append_pending(root, 'an older note')
        before = ann.take_pending(root)
        open(ctx_guard.PARKED, 'w').write('0 owner\n')
        assert ctx_guard._quiet_session('%9') is True
        assert ctx_guard.note_when_idle('%9', 'body', 'ROUTE DONE') is None
        assert typed == [], typed
        assert ann.take_pending(root) == before        # nothing new queued, the waiting note is kept
    # session parked while a wake with no caller stale() waits: drop the wake and keep the queued note pending
    real, reasons = ctx_guard.type_when_idle, []

    def park_mid_wait(pane, text, what, wait=None, stale=None):
        open(ctx_guard.PARKED, 'w').write('0 owner\n')

        def check():
            reasons.append(stale())
            return reasons[-1]
        return real(pane, text, what, wait=wait, stale=check)
    with _note_env() as (root, typed), mock.patch.object(ctx_guard, 'type_when_idle', side_effect=park_mid_wait):
        assert ctx_guard.note_when_idle('%9', 'fix released', 'harness bug nudge') is None
        assert typed == [], typed
        assert '[harness bug nudge] fix released' in ann.take_pending(root), ann.take_pending(root)
    assert len(reasons) == 1 and isinstance(reasons[0], str) and reasons[0], reasons


def test_stop_hook_blocks_once_with_pending():
    ann = ctx_guard._announce_mod()
    header = 'PENDING (notes that arrived while this session was quiet):\n'
    with _note_env() as (root, _typed):
        ann.append_pending(root, '[ROUTE DONE] body')
        block = header + ann.take_pending(root).rstrip('\n')
        out = json.loads(_stop(1000))
        assert out['decision'] == 'block' and block in out['reason'], out
        assert '[ROUTE DONE] body' in ann.take_pending(root)          # shown, cleared by the next Stop
        assert '"block"' not in _stop(1000)
        assert ann.take_pending(root) == ''
        # concurrent append landing after _pending_block reads pending.md and before it writes .injected:
        # even when .injected is newer than pending.md, the next Stop still delivers the new note and does not drop it
        ann.append_pending(root, 'first')
        real_open = open
        raced = []

        def race_append(path, mode='r', *args, **kwargs):
            if path == ann.pending_path(root) + '.injected' and mode == 'w' and not raced:
                raced.append(True)
                ann.append_pending(root, 'second')
            return real_open(path, mode, *args, **kwargs)
        with mock.patch.object(ctx_guard, 'open', side_effect=race_append, create=True):
            first_out = json.loads(_stop(1000))
        assert first_out['decision'] == 'block' and 'first' in first_out['reason'] and 'second' not in first_out['reason']
        second_out = json.loads(_stop(1000))
        assert second_out['decision'] == 'block' and 'second' in second_out['reason'], second_out
        assert '"block"' not in _stop(1000) and ann.take_pending(root) == ''
        # The prompt hook's marker still clears the entire pending file.
        ann.append_pending(root, 'alpha')
        assert 'alpha' in ctx_guard._pending_block()
        with open(ann.pending_path(root) + '.injected') as marker:
            assert marker.read() == '1\n'
        ann.append_pending(root, 'beta')
        ctx_guard._clear_pending_if_injected()
        assert ann.take_pending(root) == ''
        ann.append_pending(root, 'shown by the prompt hook')
        assert 'shown by the prompt hook' in ctx_guard._pending_block()
        assert '"block"' not in _stop(1000) and ann.take_pending(root) == ''
        # quiet: no block, the note waits
        ann.append_pending(root, 'while parked')
        open(ctx_guard.PARKED, 'w').write('0 owner\n')
        assert '"block"' not in _stop(1000) and 'while parked' in ann.take_pending(root)
        os.remove(ctx_guard.PARKED)
        # an accepted /compact: the notes first, the compaction at the next Stop
        open(ctx_guard.COMPACT_REQ, 'w').write('%9')
        with mock.patch('subprocess.Popen') as popen:
            def compacts():
                return [c for c in popen.call_args_list if 'sendcompact' in c[0][0]]
            out = json.loads(_stop(1000))
            assert out['decision'] == 'block' and 'while parked' in out['reason'], out
            assert not compacts() and os.path.exists(ctx_guard.COMPACT_REQ)
            assert '"block"' not in _stop(1000)
            assert len(compacts()) == 1 and not os.path.exists(ctx_guard.COMPACT_REQ)
        assert ann.take_pending(root) == ''


if __name__ == '__main__':
    tests =[(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('guard tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
