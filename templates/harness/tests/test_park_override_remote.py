"""Tests for park_override.unpark_remote and parked_projects.

Run: python3 templates/harness/tests/test_park_override_remote.py
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
import traceback
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import park_override  # noqa: E402

MESSAGE = ('hx: park lifted by the owner for 30 minutes. '
           'Run ./hx unpark if parked, then carry on from the checkpoint.')
ALL_MESSAGE = ('hx: park lifted by the owner (/unpark all). '
               'Run ./hx unpark if parked, then carry on from the checkpoint.')


def _temp_state():
    d = tempfile.mkdtemp(prefix='park-override-state-')
    os.environ['HARNESS_ANNOUNCE_DIR'] = d
    return d


def _state_dir(project):
    return os.path.join(project, '.claude', 'harness', 'state')


def _parked_file(project):
    return os.path.join(_state_dir(project), 'parked')


def _project(parked=None):
    p = tempfile.mkdtemp(prefix='park-override-proj-')
    os.makedirs(_state_dir(p))
    if parked is not None:
        with open(_parked_file(p), 'w', encoding='utf-8') as f:
            f.write(parked)
    return p


def _session(tmux, pane, project, busy=False):
    return {'tmux': tmux, 'pane': pane, 'project': project, 'busy': busy}


def _without(rec, key):
    return {k: v for k, v in rec.items() if k != key}


def _unpark_argv(project):
    return [sys.executable, os.path.join(project, '.claude', 'harness', 'ctx_guard.py'), 'unpark']


class _Runner:
    """Fake run: records (argv, env) and starts nothing."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, env=None, **kwargs):
        self.calls.append((argv, env))

    def argvs(self):
        return [argv for argv, _ in self.calls]


class _Typer:
    """Fake type_fn: records (pane, text) and never calls tmux."""

    def __init__(self):
        self.calls = []

    def __call__(self, pane, text):
        self.calls.append((pane, text))


def test_unpark_lifts_owner_park_and_types():
    _temp_state()
    now = int(time.time())
    timed_epoch = now + 7200
    owner = _project('%d owner\n' % now)
    timed = _project('%d\n' % timed_epoch)
    park_override.grant()
    run, typer = _Runner(), _Typer()

    res = park_override.unpark_remote(
        sessions=[_session('own', '%1', owner), _session('timed', '%2', timed)],
        type_fn=typer, run=run)

    assert res['refused'] is False, res
    assert res['unparked'] == ['own', 'timed'], res
    assert res['skipped'] == [], res
    assert not os.path.exists(_parked_file(owner))
    assert not os.path.exists(_parked_file(timed))

    assert run.argvs() == [_unpark_argv(owner), _unpark_argv(timed)], run.argvs()
    assert [env['HARNESS_STATE_DIR'] for _, env in run.calls] == [_state_dir(owner), _state_dir(timed)]

    assert sorted(res['restore']) == ['own', 'timed'], res
    assert res['restore']['own'] == './hx park --owner', res
    restore = res['restore']['timed']
    assert restore.startswith('./hx park --until "'), restore
    assert re.fullmatch(r'\./hx park --until "\d{4}-\d{2}-\d{2} \d{2}:\d{2}"', restore), restore
    stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(timed_epoch))
    assert restore == './hx park --until "%s"' % stamp, restore

    assert typer.calls == [('%1', MESSAGE), ('%2', MESSAGE)], typer.calls


def test_busy_session_lifted_not_typed():
    _temp_state()
    proj = _project('0 owner\n')
    park_override.grant()
    run, typer = _Runner(), _Typer()

    res = park_override.unpark_remote(
        sessions=[_session('busy1', '%1', proj, busy=True)], type_fn=typer, run=run)

    assert res['refused'] is False, res
    assert not os.path.exists(_parked_file(proj))
    assert res['unparked'] == ['busy1'], res
    assert res['skipped'] == ['busy1'], res
    assert run.argvs() == [_unpark_argv(proj)], run.argvs()
    assert typer.calls == [], typer.calls


def test_only_filter():
    _temp_state()
    a = _project('0 owner\n')
    b = _project('0 owner\n')
    sessions = [_session('a', '%1', a), _session('b', '%2', b)]
    park_override.grant()

    run, typer = _Runner(), _Typer()
    res = park_override.unpark_remote(only=['a'], sessions=sessions, type_fn=typer, run=run)
    assert res['unparked'] == ['a'], res
    assert not os.path.exists(_parked_file(a))
    assert os.path.exists(_parked_file(b))
    assert run.argvs() == [_unpark_argv(a)], run.argvs()
    assert typer.calls == [('%1', MESSAGE)], typer.calls

    run, typer = _Runner(), _Typer()
    res = park_override.unpark_remote(only=[b], sessions=sessions, type_fn=typer, run=run)
    assert res['unparked'] == ['b'], res
    assert not os.path.exists(_parked_file(b))
    assert run.argvs() == [_unpark_argv(b)], run.argvs()
    assert typer.calls == [('%2', MESSAGE)], typer.calls


def test_unpark_skips_malformed_record():
    _temp_state()
    good = _project('0 owner\n')
    no_tmux = _project('0 owner\n')
    no_pane = _project('0 owner\n')
    no_busy = _project('0 owner\n')
    str_busy = _project('0 owner\n')
    no_project = _project('0 owner\n')
    sessions = [
        _without(_session('m-tmux', '%1', no_tmux), 'tmux'),
        _without(_session('m-pane', '%2', no_pane), 'pane'),
        _without(_session('m-busy', '%3', no_busy), 'busy'),
        _without(_session('m-project', '%4', no_project), 'project'),
        _session('m-strbusy', '%5', str_busy, busy='no'),
        'not-a-dict',
        _session('good', '%6', good),
    ]
    park_override.grant()
    run, typer = _Runner(), _Typer()

    res = park_override.unpark_remote(sessions=sessions, type_fn=typer, run=run)

    assert res['refused'] is False, res
    assert res['unparked'] == ['good'], res
    # Label: tmux name, else project path, else repr of the entry.
    assert res['skipped'] == [
        no_tmux, 'm-pane', 'm-busy', 'm-project', 'm-strbusy', repr('not-a-dict')], res
    for proj in (no_tmux, no_pane, no_busy, str_busy):
        assert os.path.exists(_parked_file(proj)), proj
    assert not os.path.exists(_parked_file(good))
    assert run.argvs() == [_unpark_argv(good)], run.argvs()
    assert typer.calls == [('%6', MESSAGE)], typer.calls


def test_parked_projects_requires_all_four_keys():
    _temp_state()
    good = _session('good', '%1', _project('0 owner\n'))
    no_pane = _without(_session('nopane', '%2', _project('0 owner\n')), 'pane')
    str_busy = _session('strbusy', '%3', _project('0 owner\n'), busy='no')
    not_parked = _session('notparked', '%4', _project())

    got = park_override.parked_projects(sessions=[no_pane, str_busy, not_parked, good])
    assert got == [good], got


def test_unpark_all_lifts_owner_and_timed_park_without_window():
    _temp_state()
    now = int(time.time())
    owner = _project('%d owner\n' % now)
    timed = _project('%d\n' % (now + 7200))
    assert not park_override.active()
    run, typer = _Runner(), _Typer()

    res = park_override.unpark_all(
        sessions=[_session('own', '%1', owner), _session('timed', '%2', timed)],
        type_fn=typer, run=run)

    assert sorted(res) == ['archived', 'reason', 'refused', 'restore', 'skipped', 'unparked'], res
    assert res['refused'] is False, res
    assert res['unparked'] == ['own', 'timed'], res
    assert res['skipped'] == [], res
    assert res['archived'] == [], res
    assert not os.path.exists(_parked_file(owner))
    assert not os.path.exists(_parked_file(timed))
    assert run.argvs() == [_unpark_argv(owner), _unpark_argv(timed)], run.argvs()
    assert typer.calls == [('%1', ALL_MESSAGE), ('%2', ALL_MESSAGE)], typer.calls


def test_unpark_all_leaves_archived_parked():
    _temp_state()
    arch = _project('0 owner\n')
    other = _project('0 owner\n')
    park_override.announce.write_archived(['arch'])
    run, typer = _Runner(), _Typer()

    res = park_override.unpark_all(
        sessions=[_session('arch', '%1', arch), _session('other', '%2', other)],
        type_fn=typer, run=run)

    assert res['archived'] == ['arch'], res
    assert res['unparked'] == ['other'], res
    assert res['skipped'] == [], res
    assert os.path.exists(_parked_file(arch))
    assert not os.path.exists(_parked_file(other))
    assert run.argvs() == [_unpark_argv(other)], run.argvs()
    assert typer.calls == [('%2', ALL_MESSAGE)], typer.calls


def test_unpark_all_skips_skip_pane():
    _temp_state()
    own = _project('0 owner\n')
    other = _project('0 owner\n')
    run, typer = _Runner(), _Typer()

    res = park_override.unpark_all(
        sessions=[_session('own', '%1', own), _session('other', '%2', other)],
        type_fn=typer, run=run, skip_pane='%1')

    assert res['unparked'] == ['other'], res
    assert res['skipped'] == [], res
    assert res['archived'] == [], res
    with open(_parked_file(own), encoding='utf-8') as f:
        assert f.read() == '0 owner\n'
    assert run.argvs() == [_unpark_argv(other)], run.argvs()
    assert typer.calls == [('%2', ALL_MESSAGE)], typer.calls


def _note_with_stub(prompts):
    """unpark_all_note for each prompt, with unpark_all stubbed and HARNESS_STATE_DIR unset: (lines, stub calls)."""
    calls = []

    def stub(**kwargs):
        calls.append(kwargs)
        return {'refused': False, 'reason': '', 'unparked': ['a', 'b'], 'restore': {},
                'skipped': ['b', 'c'], 'archived': ['z']}

    saved = os.environ.get('HARNESS_STATE_DIR')
    real = park_override.unpark_all
    try:
        # ctx_guard fixes its state directory on import: scratch, never the live one.
        os.environ['HARNESS_STATE_DIR'] = tempfile.mkdtemp(prefix='park-override-guard-')
        import ctx_guard
        del os.environ['HARNESS_STATE_DIR']
        park_override.unpark_all = stub
        return [ctx_guard.unpark_all_note(p) for p in prompts], calls
    finally:
        park_override.unpark_all = real
        if saved is None:
            os.environ.pop('HARNESS_STATE_DIR', None)
        else:
            os.environ['HARNESS_STATE_DIR'] = saved


def test_unpark_all_note_ignores_other_prompts():
    lines, calls = _note_with_stub(['/unpark', '/unpark all now'])
    assert lines == ['', ''], lines
    assert calls == [], calls


def test_unpark_all_note_calls_unpark_all():
    lines, calls = _note_with_stub(['/unpark all'])
    assert len(calls) == 1, calls
    assert calls[0] == {'skip_pane': os.environ.get('TMUX_PANE') or None}, calls
    assert lines[0].startswith('UNPARK ALL: unparked'), lines
    # 'b' was busy (lifted, not typed into): only 'c' failed.
    assert lines == ['UNPARK ALL: unparked a, b; archived left parked: z; failed: c'], lines


def _marker_file(project):
    return os.path.join(_state_dir(project), 'park_requested')


def _park_all(sessions, typer, shell_panes=(), **kwargs):
    """park_all with a fake tmux pane listing: every session's pane runs claude, except those in shell_panes."""
    api = park_override.announce.session_api
    rows = [{'pane': s['pane'], 'session': s['tmux'],
             'command': 'bash' if s['pane'] in shell_panes else 'claude'} for s in sessions]
    real = api.panes
    try:
        api.panes = lambda run=None: rows
        return park_override.park_all(sessions=sessions, type_fn=typer, **kwargs)
    finally:
        api.panes = real


def _park_result(**entries):
    res = {'parked': [], 'queued': [], 'already_parked': [], 'archived': [], 'failed': [], 'skipped': []}
    res.update(entries)
    return res


def test_park_all_idle_typed():
    _temp_state()
    idle, shell = _project(), _project()
    typer = _Typer()

    res = _park_all([_session('idle', '%1', idle), _session('shell', '%2', shell)], typer, shell_panes=('%2',))

    assert typer.calls == [('%1', '/park')], typer.calls
    assert res == _park_result(parked=['idle'], failed=['shell']), res
    assert not os.path.exists(_marker_file(idle))
    assert not os.path.exists(_marker_file(shell))

    def broken(pane, text):
        raise OSError('no tmux')

    res = _park_all([_session('idle', '%1', idle)], broken)
    assert res == _park_result(failed=['idle']), res


def test_park_all_busy_marked_not_typed():
    _temp_state()
    proj = _project()
    typer = _Typer()

    res = _park_all([_session('busy1', '%1', proj, busy=True)], typer)

    assert typer.calls == [], typer.calls
    assert os.path.exists(_marker_file(proj))
    assert park_override.park_requested(proj) is True
    assert res == _park_result(queued=['busy1']), res


def test_park_all_skips_archived_parked_skip_pane():
    _temp_state()
    park_override.announce.write_archived(['arch'])
    # Idle ones would be typed into, busy ones marked: neither may happen.
    for busy in (False, True):
        arch, parked, own = _project(), _project('0 owner\n'), _project()
        typer = _Typer()

        res = _park_all([_session('arch', '%1', arch, busy), _session('parked', '%2', parked, busy),
                         _session('own', '%3', own, busy)], typer, skip_pane='%3')

        assert typer.calls == [], typer.calls
        for proj in (arch, parked, own):
            assert not os.path.exists(_marker_file(proj)), proj
        assert res == _park_result(archived=['arch'], already_parked=['parked'], skipped=['own']), res


def test_is_park_all_prompt():
    assert park_override.is_park_all('/park all') is True
    assert park_override.is_park_all('  /park all\n') is True
    for prompt in ('/park', '/park 2026-11-23 09:00', '/unpark all', '/park all now', ''):
        assert park_override.is_park_all(prompt) is False, prompt


def test_park_requested_expires_and_clears():
    proj = _project()
    now = int(time.time())
    assert park_override.park_requested(proj) is False
    park_override.clear_park_request(proj)   # no marker: no error

    park_override.request_park(proj)
    assert park_override.park_requested(proj, now=now + 3600) is True
    assert os.path.exists(_marker_file(proj))
    assert park_override.park_requested(proj, now=now + 3700) is False
    assert not os.path.exists(_marker_file(proj))

    park_override.request_park(proj)
    with open(_parked_file(proj), 'w', encoding='utf-8') as f:
        f.write('0 owner\n')
    assert park_override.park_requested(proj) is False
    assert not os.path.exists(_marker_file(proj))

    park_override.request_park(proj)
    park_override.clear_park_request(proj)
    assert not os.path.exists(_marker_file(proj))


def _ctx_guard():
    """ctx_guard, first imported on a scratch state directory (it fixes the directory on import)."""
    with mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': tempfile.mkdtemp(prefix='park-override-guard-')}):
        import ctx_guard
    return ctx_guard


def _guard_main(project, argv, payload=None, **fakes):
    """ctx_guard.main() on a temporary project, in pane %9, with tmux, subprocess and the spend guard stubbed.
    A Mock in fakes replaces the function itself, another value is its result: (printed JSON or {}, Popen argvs)."""
    guard = _ctx_guard()
    state = _state_dir(project)
    fakes = dict({
        'pane_real': True, 'pane_runs_me': True, 'inspect': (1000, 0), 'zone': 0, 'last_cp': ('CP1', ''),
        'set_turn': None, 'write_session_record': None, 'mark_attention': None, 'effort_from_prompt': None,
        'rescue_tmp': None, 'model_switch_block': '', 'pending_note': '', 'park_note': '', 'inbox_note': '',
        'wait_note': '', 'mode_note': '', 'rename_note': '', 'proposer_note': '', 'codex_long_wait': ('', 0),
        'cpu_overload_note': '', 'disk_block': '', 'clog': None, 'nudge_log': None}, **fakes)
    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, {
            'HARNESS_STATE_DIR': state, 'HARNESS_ANNOUNCE_DIR': tempfile.mkdtemp(prefix='park-override-ann-'),
            'HARNESS_LIVE_NOTES': '0', 'TMUX': '', 'TMUX_PANE': '%9'}))
        os.environ.pop('HX_TICKETS_DIR', None)
        import spend_guard
        stack.enter_context(mock.patch.object(guard, 'ROOT', project))
        stack.enter_context(mock.patch.object(guard, 'STATE', state))
        for name in ('PARKED', 'COMPACT_REQ', 'COMPACT_QUEUED', 'OWNER_PARK', 'OVER_SEEN', 'GAVE_UP', 'SCREEN_WARN',
                     'NOTES_SAID', 'TURN_STATE'):
            stack.enter_context(mock.patch.object(guard, name, os.path.join(state, 'test_' + name.lower())))
        stack.enter_context(mock.patch.dict(guard.CONFIG, {'idle_watch': False, 'updates': {'claude_restart': False}}))
        for name, value in fakes.items():
            new = value if isinstance(value, mock.Mock) else mock.Mock(return_value=value)
            stack.enter_context(mock.patch.object(guard, name, new))
        for name, value in (('_guard', object()), ('start_watcher', None), ('tripped', False), ('gate_event', ''),
                            ('check', {'status': 'ok', 'reason': ''})):
            stack.enter_context(mock.patch.object(spend_guard, name, return_value=value))
        typed = [stack.enter_context(mock.patch.object(guard.session_api, name)) for name in ('send', 'keys')]
        stack.enter_context(mock.patch('subprocess.run', return_value=mock.Mock(returncode=1, stdout='')))
        popen = stack.enter_context(mock.patch('subprocess.Popen'))
        stack.enter_context(mock.patch.object(sys, 'argv', ['ctx_guard.py'] + argv))
        stack.enter_context(mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(
            dict({'session_id': 'park-test', 'transcript_path': ''}, **(payload or {}))))))
        stack.enter_context(contextlib.redirect_stdout(out))
        assert guard.main() == 0
        assert not any(t.called for t in typed), 'typed inside the hook process'
    text = out.getvalue().strip()
    return (json.loads(text) if text else {}), [c[0][0] for c in popen.call_args_list]


def _context(printed):
    return printed.get('hookSpecificOutput', {}).get('additionalContext', '')


def test_park_all_note_calls_park_all_only_for_park_all():
    guard = _ctx_guard()
    res = _park_result(parked=['a', 'b'], queued=['c'], already_parked=['d'], archived=['e'], skipped=['own'])
    with mock.patch.dict(os.environ, {'TMUX_PANE': '%7'}), \
            mock.patch.object(park_override, 'park_all', return_value=res) as park_all:
        os.environ.pop('HARNESS_STATE_DIR', None)
        for prompt in ('/unpark all', '/park', 'please park all sessions', ''):
            assert guard.park_all_note(prompt) == '', prompt
        assert guard.park_all_note('/park all', agent=True) == ''
        with mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': '/nonexistent'}):
            assert guard.park_all_note('/park all') == ''
        assert park_all.call_count == 0, park_all.call_args_list

        line = guard.park_all_note('/park all')
        assert park_all.call_args_list == [mock.call(skip_pane='%7')], park_all.call_args_list
        assert line == ('PARK ALL: parked now: a, b; queued for turn end: c; already parked: d; '
                        'archived left alone: e; failed: none'), line

        with mock.patch.object(guard, 'clog'):
            park_all.side_effect = OSError('no\ntmux')
            assert guard.park_all_note('/park all') == 'PARK ALL failed: no tmux'

    # The prompt hook adds the line to the prompt's context; an agent's prompt never reaches it.
    note = mock.Mock(return_value='PARK ALL: stub')
    printed, _ = _guard_main(_project(), ['prompt'], {'prompt': '/park all'}, park_all_note=note)
    assert 'PARK ALL: stub' in _context(printed).split('\n'), printed
    assert note.call_args_list == [mock.call('/park all')], note.call_args_list
    _guard_main(_project(), ['prompt'], {'prompt': '/park all', 'agent_id': 'a1'}, park_all_note=note)
    assert note.call_count == 1, note.call_args_list


def test_tool_time_note_only_with_live_marker():
    guard = _ctx_guard()
    proj = _project()
    tool = {'tool_name': 'Read', 'tool_input': {}}
    assert guard.park_request_note(proj) == ''
    assert 'PARK REQUESTED' not in _context(_guard_main(proj, ['tool'], tool)[0])

    park_override.request_park(proj)
    note = guard.park_request_note(proj)
    for part in ('the owner asked for park all', 'Checkpoint', 'end the turn now', 'start no new work'):
        assert part in note, note
    assert guard.park_request_note(proj, agent=True) == ''
    printed, _ = _guard_main(proj, ['tool'], tool)
    assert note in _context(printed), printed
    # A note only: no decision of any kind.
    assert list(printed) == ['hookSpecificOutput'], printed
    assert sorted(printed['hookSpecificOutput']) == ['additionalContext', 'hookEventName'], printed
    printed, _ = _guard_main(proj, ['tool'], dict(tool, agent_id='a1'))
    assert 'PARK REQUESTED' not in _context(printed), printed

    park_override.clear_park_request(proj)
    assert guard.park_request_note(proj) == ''


def test_turn_end_starts_typing_helper_once_and_clears_marker():
    proj = _project()
    assert _guard_main(proj, ['stop'])[1] == []          # no marker

    park_override.request_park(proj)
    for blocked in ({'_stop_pending_block': 'a pending note'}, {'zone': 2, 'inspect': (900000, 3)}):
        printed, started = _guard_main(proj, ['stop'], **blocked)
        assert printed.get('decision') == 'block', printed
        assert started == [], started
        assert park_override.park_requested(proj) is True

    _, started = _guard_main(proj, ['stop'])
    assert len(started) == 1, started
    assert started[0][1].endswith('ctx_guard.py') and started[0][2:4] == ['nudge', '%9'], started
    with open(started[0][4], encoding='utf-8') as f:
        assert f.read() == '/park'
    assert park_override.park_requested(proj) is False
    assert _guard_main(proj, ['stop'])[1] == []          # once

    # The helper, given those arguments, types /park itself (not a pending-note wake line).
    typer = mock.Mock(return_value=True)
    _guard_main(proj, started[0][2:], type_when_idle=typer)
    assert [c[0][:2] for c in typer.call_args_list] == [('%9', '/park')], typer.call_args_list

    # A turn that ends with a queued /compact is a real end too.
    park_override.request_park(proj)
    with open(os.path.join(_state_dir(proj), 'test_compact_req'), 'w', encoding='utf-8') as f:
        f.write('%9\n')
    _, started = _guard_main(proj, ['stop'])
    assert [argv[2] for argv in started] == ['sendcompact', 'nudge'], started
    assert park_override.park_requested(proj) is False


def test_owner_prompt_clears_park_marker():
    proj = _project()
    park_override.request_park(proj)
    _guard_main(proj, ['prompt'], {'prompt': 'from an agent', 'agent_id': 'a1'})
    assert park_override.park_requested(proj) is True
    _guard_main(proj, ['prompt'], {'prompt': 'carry on with the next task'})
    assert park_override.park_requested(proj) is False


def test_marker_cleared_when_session_parked():
    guard = _ctx_guard()
    proj = _project()
    park_override.request_park(proj)
    with mock.patch.object(guard, 'ROOT', proj), mock.patch.object(guard, 'STATE', _state_dir(proj)), \
            mock.patch.object(guard, 'PARKED', _parked_file(proj)):
        guard.write_parked(0, True)
    assert os.path.exists(_parked_file(proj))
    # The file itself: park_requested() is false for any parked project.
    assert not os.path.exists(_marker_file(proj))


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
