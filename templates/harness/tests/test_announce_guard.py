#!/usr/bin/env python3
"""Tests for announce integration in ctx_guard.py. No live state, no real tmux.
Run: python3 templates/harness/tests/test_announce_guard.py"""
import contextlib
import io
import json
import os
import sys
import tempfile
import traceback
from unittest import mock

_INIT_STATE = tempfile.mkdtemp(prefix='announce-guard-init-')
os.environ['HARNESS_STATE_DIR'] = _INIT_STATE
os.environ['HARNESS_GEMINI_PLAN_CACHE'] = os.path.join(_INIT_STATE, 'no-gemini-plan.tsv')
os.environ['HARNESS_NO_TMUX'] = '1'

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HARNESS)
import announce  # noqa: E402
import ctx_guard  # noqa: E402
import disk_guard  # noqa: E402
import spend_guard  # noqa: E402
import tool_updates  # noqa: E402

spend_guard._run_gemini_usage = lambda *a, **k: ''


def _run_hook(mode, root, ann_dir, session_id='sess-1', env=None, payload=None):
    state = os.path.join(root, '.claude', 'harness', 'state')
    os.makedirs(state, exist_ok=True)
    merged_env = {
        'HARNESS_ANNOUNCE_DIR': ann_dir,
        'HARNESS_STATE_DIR': state,
        'HARNESS_NO_TMUX': '1',
        'HARNESS_LIVE_NOTES': '1',
        'TMUX': '',
        'TMUX_PANE': '',
    }
    if env:
        merged_env.update(env)
    fakes = {
        'inspect': (1000, 0),
        'zone': 0,
        'set_turn': None,
        'write_session_record': None,
        'mark_attention': None,
        'start_continue': None,
        'start_screen_check': None,
        'effort_from_prompt': None,
        'last_cp': ('', ''),
        'pending_note': '',
        'codex_long_wait': ('', None),
        'park_note': '',
        'inbox_note': '',
        'wait_note': '',
        'mode_note': '',
        'rename_note': '',
        'proposer_note': '',
        'proposer_ensure': None,
        'behind_note': '',
        'model_notes': [],
        'recover_crash': None,
        'restore_tmp': [],
        'rescue_tmp': None,
        'gemini_week_note': '',
        'disk_note': '',
        'note_owner_park': None,
        'model_switch_block': '',
    }
    body = dict({'session_id': session_id, 'transcript_path': ''}, **(payload or {}))
    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, merged_env))
        stack.enter_context(mock.patch.object(ctx_guard, 'ROOT', root))
        stack.enter_context(mock.patch.object(ctx_guard, 'STATE', state))
        stack.enter_context(mock.patch.object(ctx_guard, 'PARKED', os.path.join(state, 'parked')))
        stack.enter_context(mock.patch.object(ctx_guard, 'NOTES_SAID', os.path.join(state, 'notes_said.json')))
        stack.enter_context(mock.patch.object(ctx_guard, 'TURN_STATE', os.path.join(state, 'turn_state')))
        stack.enter_context(mock.patch.object(ctx_guard, 'GAVE_UP', os.path.join(state, 'compact_gaveup')))
        stack.enter_context(mock.patch.object(ctx_guard, 'SCREEN_WARN', os.path.join(state, 'screen_warning')))
        stack.enter_context(mock.patch.object(ctx_guard, 'COMPACT_REQ', os.path.join(state, 'compact_request')))
        stack.enter_context(mock.patch.dict(ctx_guard.CONFIG, {}, clear=True))
        for name, value in fakes.items():
            stack.enter_context(mock.patch.object(ctx_guard, name, return_value=value))
        for name, value in (('_guard', object()), ('start_watcher', None), ('tripped', False), ('gate_event', ''),
                            ('check', {'status': 'ok', 'reason': ''})):
            stack.enter_context(mock.patch.object(spend_guard, name, return_value=value))
        stack.enter_context(mock.patch.object(disk_guard, 'check', return_value={'status': 'ok'}))
        stack.enter_context(mock.patch('subprocess.run', return_value=mock.Mock(returncode=1, stdout='')))
        stack.enter_context(mock.patch.object(sys, 'argv', ['ctx_guard.py', mode]))
        stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(body))))
        with contextlib.redirect_stdout(out):
            rc = ctx_guard.main()
    assert rc == 0, rc
    text = out.getvalue().strip()
    if not text:
        return ''
    data = json.loads(text)
    if mode == 'stop':
        return data.get('systemMessage', '')
    return data.get('hookSpecificOutput', {}).get('additionalContext', '')


def test_prompt_hook_shows_announce_once():
    with tempfile.TemporaryDirectory() as ann_dir, tempfile.TemporaryDirectory() as root:
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}):
            announce.add('RAM hold lifted', now=100)
        first = _run_hook('prompt', root, ann_dir, session_id='sess-once')
        assert 'ANNOUNCE 1: RAM hold lifted' in first, first
        second = _run_hook('prompt', root, ann_dir, session_id='sess-once')
        assert second == '', second
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}):
            announce.add('build green', now=200)
        stop_out = _run_hook('stop', root, ann_dir, session_id='sess-once')
        assert 'ANNOUNCE 2: build green' in stop_out, stop_out
        assert _run_hook('stop', root, ann_dir, session_id='sess-once') == ''
        assert _run_hook('prompt', root, ann_dir, session_id='sess-once') == ''


def test_hold_note_on_every_prompt_until_cleared():
    with tempfile.TemporaryDirectory() as ann_dir, tempfile.TemporaryDirectory() as root:
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}):
            rec = announce.add('hold deploys', hold=True, now=100)
        want = 'ANNOUNCE %d (hold, until cleared): hold deploys' % rec['id']
        for _ in range(3):
            out = _run_hook('prompt', root, ann_dir, session_id='sess-hold')
            assert want in out, out
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}):
            announce.clear(rec['id'])
        after = _run_hook('prompt', root, ann_dir, session_id='sess-hold')
        assert 'hold deploys' not in after, after


def test_pending_note_injected_when_not_quiet_and_emptied_at_stop():
    header = 'PENDING (notes that arrived while this session was quiet):'
    with tempfile.TemporaryDirectory() as ann_dir, tempfile.TemporaryDirectory() as root:
        state = os.path.join(root, '.claude', 'harness', 'state')
        os.makedirs(state, exist_ok=True)
        parked = os.path.join(state, 'parked')
        with open(parked, 'w') as f:
            f.write('0 owner\n')
        announce.append_pending(root, 'ANNOUNCE 1: missed while parked')

        # SessionStart while quiet must not inject or consume pending.md.
        start_quiet = _run_hook('start', root, ann_dir, session_id='sess-pend')
        assert header not in start_quiet, start_quiet
        assert 'missed while parked' in announce.take_pending(root)

        # Stop without a prior injection must not empty pending.md.
        _run_hook('stop', root, ann_dir, session_id='sess-pend')
        assert 'missed while parked' in announce.take_pending(root)

        # UserPromptSubmit injects pending even while quiet, and does not clear before Stop.
        prompt_quiet = _run_hook('prompt', root, ann_dir, session_id='sess-pend')
        assert header in prompt_quiet and 'missed while parked' in prompt_quiet, prompt_quiet
        assert 'missed while parked' in announce.take_pending(root)
        _run_hook('stop', root, ann_dir, session_id='sess-pend')
        assert announce.take_pending(root) == ''

        # Unparked (not quiet): UserPromptSubmit injects PENDING, Stop empties pending.md.
        os.remove(parked)
        announce.append_pending(root, 'ANNOUNCE 2: while away')
        prompt_out = _run_hook('prompt', root, ann_dir, session_id='sess-pend')
        assert header in prompt_out and 'ANNOUNCE 2: while away' in prompt_out, prompt_out
        assert 'ANNOUNCE 2: while away' in announce.take_pending(root)
        _run_hook('stop', root, ann_dir, session_id='sess-pend')
        assert announce.take_pending(root) == ''
        assert header not in _run_hook('prompt', root, ann_dir, session_id='sess-pend')


def test_nudge_mode_quiet_target_writes_pending_types_nothing():
    with tempfile.TemporaryDirectory() as ann_dir, tempfile.TemporaryDirectory() as root:
        state = os.path.join(root, '.claude', 'harness', 'state')
        os.makedirs(state, exist_ok=True)
        nudge_log = os.path.join(state, 'nudges.log')
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir, 'HARNESS_NO_TMUX': '1'}):
            announce.write_archived(['quiet-target'])
            nudge_file = os.path.join(root, 'nudge.txt')
            with open(nudge_file, 'w') as f:
                f.write('FIX RELEASED: run ./hx update')
            with mock.patch.object(ctx_guard, 'ROOT', root), \
                    mock.patch.object(ctx_guard, 'STATE', state), \
                    mock.patch.object(ctx_guard, 'NUDGE_LOG', nudge_log), \
                    mock.patch.object(ctx_guard, '_pane_tmux_session', return_value='quiet-target'), \
                    mock.patch.object(ctx_guard, 'type_when_idle', return_value=True) as typed, \
                    mock.patch.object(sys, 'argv', ['ctx_guard.py', 'nudge', '%9', nudge_file]):
                assert ctx_guard.main() == 0
            assert not typed.called
            assert 'FIX RELEASED: run ./hx update' in announce.take_pending(root)

            rd_file = os.path.join(root, 'done.txt')
            with open(rd_file, 'w') as f:
                f.write('ROUTE DONE: run r1')
            with mock.patch.object(ctx_guard, 'ROOT', root), \
                    mock.patch.object(ctx_guard, 'STATE', state), \
                    mock.patch.object(ctx_guard, 'NUDGE_LOG', nudge_log), \
                    mock.patch.object(ctx_guard, '_pane_tmux_session', return_value='quiet-target'), \
                    mock.patch.object(ctx_guard, 'route_done', return_value=0) as rd, \
                    mock.patch.object(sys, 'argv', ['ctx_guard.py', 'routedone', '%9', rd_file, 'route done r1', '100.0']):
                assert ctx_guard.main() == 0
            assert not rd.called
            assert 'ROUTE DONE: run r1' in announce.take_pending(root)

            nudge_file2 = os.path.join(root, 'nudge2.txt')
            with open(nudge_file2, 'w') as f:
                f.write('WAKE ACTIVE')
            with mock.patch.object(ctx_guard, 'ROOT', root), \
                    mock.patch.object(ctx_guard, 'STATE', state), \
                    mock.patch.object(ctx_guard, 'NUDGE_LOG', nudge_log), \
                    mock.patch.object(ctx_guard, '_pane_tmux_session', return_value='active-target'), \
                    mock.patch.object(ctx_guard, 'type_when_idle', return_value=True) as typed2, \
                    mock.patch.object(sys, 'argv', ['ctx_guard.py', 'nudge', '%9', nudge_file2]):
                assert ctx_guard.main() == 0
            assert typed2.call_count == 1


def test_stall_and_idle_restart_skip_quiet_session():
    with tempfile.TemporaryDirectory() as ann_dir, tempfile.TemporaryDirectory() as root:
        state = os.path.join(root, '.claude', 'harness', 'state')
        os.makedirs(state, exist_ok=True)
        resume = os.path.join(root, 'RESUME.md')
        with open(resume, 'w') as f:
            f.write('# R\n## CP2 work\n- Next: run slice 4\n')
        transcript = os.path.join(root, 't.jsonl')
        with open(transcript, 'w') as f:
            f.write(json.dumps({'type': 'assistant', 'message': {'content': [
                {'type': 'text', 'text': 'Started.'}]}}) + '\n')
        update = json.dumps(dict(pid='123', command='claude --resume idle-sess', version='2.1', running='2.0'))
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {
                'HARNESS_ANNOUNCE_DIR': ann_dir,
                'HARNESS_NO_TMUX': '1',
                'HARNESS_IDLE_SESSION': 'idle-sess',
                'HARNESS_IDLE_CLAUDE_PID': '123',
            }))
            stack.enter_context(mock.patch.object(ctx_guard, 'ROOT', root))
            stack.enter_context(mock.patch.object(ctx_guard, 'STATE', state))
            stack.enter_context(mock.patch.object(ctx_guard, 'PARKED', os.path.join(state, 'parked')))
            stack.enter_context(mock.patch.object(ctx_guard, 'COMPACT_DONE', os.path.join(state, 'compact_done')))
            stack.enter_context(mock.patch.object(ctx_guard, 'RESUME', resume))
            stack.enter_context(mock.patch.object(ctx_guard, 'STALL_NUDGED', os.path.join(state, 'sn')))
            stack.enter_context(mock.patch.object(ctx_guard, 'NUDGE_LOG', os.path.join(state, 'nudges.log')))
            stack.enter_context(mock.patch.dict(ctx_guard.CONFIG, {'idle_restart': True, 'updates': {}}, clear=True))
            stack.enter_context(mock.patch.object(ctx_guard, '_pane_tmux_session', return_value='quiet-sess'))
            stack.enter_context(mock.patch.object(ctx_guard, 'turn_idle', return_value=True))
            stack.enter_context(mock.patch.object(ctx_guard, 'agents_live', return_value=0))
            stack.enter_context(mock.patch.object(ctx_guard, 'input_empty', return_value=True))
            stack.enter_context(mock.patch.object(ctx_guard, 'pane_screen', return_value=''))
            stack.enter_context(mock.patch.object(ctx_guard, '_helper_waiting', return_value=False))
            stack.enter_context(mock.patch.object(ctx_guard, 'wait_note', return_value=''))
            stack.enter_context(mock.patch.object(ctx_guard, 'live_work', return_value=0))
            stack.enter_context(mock.patch.object(ctx_guard, 'idle_minutes', return_value=9))
            stack.enter_context(mock.patch.object(ctx_guard, 'proposer_note', return_value=''))
            stack.enter_context(mock.patch.object(ctx_guard, 'clog', return_value=None))
            stack.enter_context(mock.patch.object(spend_guard, 'tripped', return_value=False))
            stack.enter_context(mock.patch.object(tool_updates, 'codex_job_running', return_value=False))
            stack.enter_context(mock.patch.object(tool_updates, 'claude_restart', return_value=update))
            typed = stack.enter_context(mock.patch.object(ctx_guard, 'type_when_idle', return_value=True))
            restart = stack.enter_context(mock.patch.object(ctx_guard, 'send_restart', return_value=0))

            announce.write_archived(['quiet-sess'])
            assert ctx_guard.stall_nudge('%9', transcript, 5) is False and not typed.called
            assert ctx_guard.idle_restart_safe('%9', transcript) is False
            assert ctx_guard.idle_update_restart('%9', transcript) is False and not restart.called

            announce.write_archived([])
            assert ctx_guard.idle_restart_safe('%9', transcript) is True
            assert ctx_guard.idle_update_restart('%9', transcript) is True and restart.call_count == 1
            assert ctx_guard.stall_nudge('%9', transcript, 5) is True and typed.call_count == 1


if __name__ == '__main__':
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print('PASS', name)
            except Exception:
                failed += 1
                print('FAIL', name)
                traceback.print_exc()
    sys.exit(1 if failed else 0)
