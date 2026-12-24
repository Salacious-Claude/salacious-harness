#!/usr/bin/env python3
"""Tests for harness.py announce CLI dispatch and spawn_nudge quiet gate.

Run: python3 templates/harness/tests/test_announce_cli.py
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HARNESS)
import announce  # noqa: E402
import harness  # noqa: E402


def _make_project(base, name, parked=None, busy=None, pane=None):
    proj = os.path.join(base, name)
    state = os.path.join(proj, '.claude', 'harness', 'state')
    os.makedirs(os.path.join(state, 'sessions'), exist_ok=True)
    if parked is not None:
        with open(os.path.join(state, 'parked'), 'w', encoding='utf-8') as f:
            f.write(parked)
    if busy is not None:
        with open(os.path.join(state, 'sessions', 's1.json'), 'w', encoding='utf-8') as f:
            json.dump({'pane': pane, 'busy': busy}, f)
    return proj, state


def _run_main(argv):
    out = io.StringIO()
    err = io.StringIO()
    with mock.patch.object(sys, 'argv', ['hx'] + list(argv)), \
            mock.patch.object(os, 'chdir'), \
            contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        rc = harness.main()
    return rc, out.getvalue(), err.getvalue()


def _no_subprocess(*args, **kwargs):
    raise AssertionError('unexpected subprocess call: %r %r' % (args, kwargs))


def _fmt_time(ts):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))


def test_announce_send_list_clear_dispatch():
    with tempfile.TemporaryDirectory(prefix='announce-cli-state-') as ann_dir, \
            tempfile.TemporaryDirectory(prefix='announce-cli-projs-') as base:
        p_idle, _ = _make_project(base, 'idle', busy=False, pane='%1')
        p_park, _ = _make_project(base, 'park', parked='0 owner\n')
        p_busy, _ = _make_project(base, 'busy', busy=True, pane='%3')
        pane_lines = [
            'claude\tidle\t%1\t' + p_idle,
            'claude\tpark\t%2\t' + p_park,
            'claude\tbusy\t%3\t' + p_busy,
            'python3\tidle\t%4\t' + p_idle,
            'sh\tbusy\t%5\t' + p_busy,
        ]
        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}), \
                mock.patch.object(announce.session_api, 'has_tmux', return_value=True) as has_tmux, \
                mock.patch.object(announce.session_api, 'list_panes',
                                  return_value='\n'.join(pane_lines) + '\n') as list_panes, \
                mock.patch.object(announce.session_api, 'send') as typed, \
                mock.patch.object(subprocess, 'run', side_effect=_no_subprocess), \
                mock.patch.object(subprocess, 'Popen', side_effect=_no_subprocess), \
                mock.patch.object(harness, 'tmux', side_effect=_no_subprocess), \
                mock.patch.object(announce, 'send', wraps=announce.send) as send_spy, \
                mock.patch.object(announce, 'list_all', wraps=announce.list_all) as list_spy, \
                mock.patch.object(announce, 'clear_and_resume', wraps=announce.clear_and_resume) as clear_spy:
            rc, out, err = _run_main(['announce', 'RAM hold', '--hold'])
            assert rc == 0 and err == '', (rc, out, err)
            send_spy.assert_called_once_with('RAM hold', hold=True)
            lines = out.splitlines()
            assert lines == [
                'announce 1 (hold)',
                'typed: idle',
                'pending: park',
                'busy: busy',
            ], lines
            has_tmux.assert_called_once_with()
            list_panes.assert_called_once_with('#{pane_current_command}\t#{session_name}\t#{pane_id}\t#{pane_current_path}',
                                              timeout=10, encoding=None)
            typed.assert_called_once_with('%1', 'ANNOUNCE 1: RAM hold', how='type', unchecked_timeout=10)
            assert 'ANNOUNCE 1: RAM hold' in announce.take_pending(p_park)

            send_spy.reset_mock()
            rc, out, err = _run_main(['announce', 'plain notice'])
            assert rc == 0 and err == '', (rc, out, err)
            send_spy.assert_called_once_with('plain notice', hold=False)
            lines = out.splitlines()
            assert lines == [
                'announce 2',
                'typed: idle',
                'pending: park',
                'busy: busy',
            ], lines

            list_spy.reset_mock()
            rc, out, err = _run_main(['announce', 'list'])
            assert rc == 0 and err == '', (rc, out, err)
            list_spy.assert_called_once_with()
            records = announce.list_all()
            assert len(records) == 2, records
            list_lines = out.splitlines()
            assert list_lines == [
                '#%s  %s  hold=%s  cleared=%s  %s' % (
                    r['id'], _fmt_time(r['time']), bool(r['hold']), bool(r['cleared']), r['text']
                )
                for r in records
            ], (list_lines, records)
            assert '#1' in list_lines[0] and 'hold=True' in list_lines[0]
            assert 'cleared=False' in list_lines[0] and 'RAM hold' in list_lines[0]
            assert '#2' in list_lines[1] and 'hold=False' in list_lines[1]
            assert 'cleared=False' in list_lines[1] and 'plain notice' in list_lines[1]

            rc, out, err = _run_main(['announce', 'clear', '1'])
            assert rc == 0 and err == '', (rc, out, err)
            clear_spy.assert_called_once_with(1)
            clear_lines = out.splitlines()
            assert clear_lines == [
                'cleared 1: RAM hold',
                'resume 3: typed=1 pending=1 busy=1',
            ], clear_lines

            clear_spy.reset_mock()
            rc, out, err = _run_main(['announce', 'second hold', '--hold'])
            assert rc == 0 and err == '', (rc, out, err)
            rc, out, err = _run_main(['announce', 'clear'])
            assert rc == 0 and err == '', (rc, out, err)
            clear_spy.assert_called_once_with(None)
            clear_lines = out.splitlines()
            assert clear_lines == [
                'cleared 4: second hold',
                'resume 5: typed=1 pending=1 busy=1',
            ], clear_lines

            list_spy.reset_mock()
            rc, out, err = _run_main(['announce', 'list'])
            assert rc == 0 and err == '', (rc, out, err)
            list_spy.assert_called_once_with()
            list_lines = out.splitlines()
            assert any(ln.startswith('#1  ') and 'hold=True' in ln and 'cleared=True' in ln and 'RAM hold' in ln
                       for ln in list_lines), list_lines
            assert any(ln.startswith('#4  ') and 'hold=True' in ln and 'cleared=True' in ln and 'second hold' in ln
                       for ln in list_lines), list_lines

            has_tmux.return_value = False
            list_panes.reset_mock()
            assert announce._tmux_list_panes() == []
            list_panes.assert_not_called()

            has_tmux.return_value = True
            list_panes.side_effect = announce.session_api.SessionError('list-panes failed')
            assert announce._tmux_list_panes() == []


def test_spawn_nudge_quiet_session_goes_to_pending():
    with tempfile.TemporaryDirectory(prefix='announce-cli-state-') as ann_dir, \
            tempfile.TemporaryDirectory(prefix='announce-cli-projs-') as base:
        p_arch, state_arch = _make_project(base, 'archived-proj')
        guard_arch = os.path.join(p_arch, '.claude', 'harness', 'ctx_guard.py')

        p_park, state_park = _make_project(base, 'parked-proj', parked='0 owner\n')
        guard_park = os.path.join(p_park, '.claude', 'harness', 'ctx_guard.py')

        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}):
            announce.write_archived(['arch-sess'])

            with mock.patch.object(harness, 'tmux', return_value='arch-sess\t' + p_arch) as tmux_mock, \
                    mock.patch.object(subprocess, 'run', side_effect=_no_subprocess), \
                    mock.patch.object(subprocess, 'Popen') as popen, \
                    mock.patch.object(announce, 'quiet_session', wraps=announce.quiet_session) as quiet_spy:
                harness.spawn_nudge(guard_arch, '%7', 'nudge for archived session', state_arch)
            tmux_mock.assert_called_once()
            quiet_spy.assert_called_once_with('arch-sess', p_arch)
            popen.assert_not_called()
            pending_arch = os.path.join(state_arch, 'pending.md')
            assert os.path.isfile(pending_arch), 'pending.md not written for archived session'
            text_arch = open(pending_arch, encoding='utf-8').read()
            assert 'nudge for archived session' in text_arch, text_arch
            assert not any(n.startswith('nudge_') for n in os.listdir(state_arch)), os.listdir(state_arch)

            with mock.patch.object(harness, 'tmux', return_value='other-sess\t' + p_park) as tmux_mock, \
                    mock.patch.object(subprocess, 'run', side_effect=_no_subprocess), \
                    mock.patch.object(subprocess, 'Popen') as popen, \
                    mock.patch.object(announce, 'quiet_session', wraps=announce.quiet_session) as quiet_spy:
                harness.spawn_nudge(guard_park, '%8', 'nudge for parked project', state_park)
            tmux_mock.assert_called_once()
            quiet_spy.assert_called_once_with('other-sess', p_park)
            popen.assert_not_called()
            pending_park = os.path.join(state_park, 'pending.md')
            assert os.path.isfile(pending_park), 'pending.md not written for parked project'
            text_park = open(pending_park, encoding='utf-8').read()
            assert 'nudge for parked project' in text_park, text_park
            assert not any(n.startswith('nudge_') for n in os.listdir(state_park)), os.listdir(state_park)


def test_spawn_nudge_live_session_still_spawns_helper():
    with tempfile.TemporaryDirectory(prefix='announce-cli-state-') as ann_dir, \
            tempfile.TemporaryDirectory(prefix='announce-cli-projs-') as base:
        p_live, state_live = _make_project(base, 'live-proj')
        guard_live = os.path.join(p_live, '.claude', 'harness', 'ctx_guard.py')

        with mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': ann_dir}):
            announce.write_archived(['some-other-sess'])

            with mock.patch.object(harness, 'tmux', return_value='live-sess\t' + p_live), \
                    mock.patch.object(subprocess, 'run', side_effect=_no_subprocess), \
                    mock.patch.object(subprocess, 'Popen') as popen, \
                    mock.patch.object(announce, 'quiet_session', wraps=announce.quiet_session) as quiet_spy:
                harness.spawn_nudge(guard_live, '%5', 'live nudge text', state_live)
            quiet_spy.assert_called_once_with('live-sess', p_live)
            popen.assert_called_once()
            cmd = popen.call_args[0][0]
            kwargs = popen.call_args[1]
            assert cmd[:4] == [sys.executable, guard_live, 'nudge', '%5'], cmd
            assert len(cmd) == 5 and os.path.isfile(cmd[4]), cmd
            assert os.path.dirname(cmd[4]) == state_live, cmd[4]
            assert open(cmd[4], encoding='utf-8').read() == 'live nudge text'
            assert kwargs.get('start_new_session') is True, kwargs
            assert kwargs.get('env', {}).get('HARNESS_STATE_DIR') == state_live, kwargs
            assert not os.path.exists(os.path.join(state_live, 'pending.md'))

            p_err1, state_err1 = _make_project(base, 'err-quiet-proj')
            guard_err1 = os.path.join(p_err1, '.claude', 'harness', 'ctx_guard.py')
            with mock.patch.object(harness, 'tmux', return_value='arch-sess\t' + p_err1), \
                    mock.patch.object(subprocess, 'run', side_effect=_no_subprocess), \
                    mock.patch.object(subprocess, 'Popen') as popen, \
                    mock.patch.object(announce, 'quiet_session', side_effect=RuntimeError('boom')):
                harness.spawn_nudge(guard_err1, '%6', 'fail open on quiet_session', state_err1)
            popen.assert_called_once()
            cmd = popen.call_args[0][0]
            assert cmd[:4] == [sys.executable, guard_err1, 'nudge', '%6'], cmd
            assert open(cmd[4], encoding='utf-8').read() == 'fail open on quiet_session'
            assert not os.path.exists(os.path.join(state_err1, 'pending.md'))

            p_err2, state_err2 = _make_project(base, 'err-append-proj', parked='0 owner\n')
            guard_err2 = os.path.join(p_err2, '.claude', 'harness', 'ctx_guard.py')
            with mock.patch.object(harness, 'tmux', return_value='live-sess\t' + p_err2), \
                    mock.patch.object(subprocess, 'run', side_effect=_no_subprocess), \
                    mock.patch.object(subprocess, 'Popen') as popen, \
                    mock.patch.object(announce, 'append_pending', side_effect=OSError('disk full')):
                harness.spawn_nudge(guard_err2, '%9', 'fail open on append_pending', state_err2)
            popen.assert_called_once()
            cmd = popen.call_args[0][0]
            assert cmd[:4] == [sys.executable, guard_err2, 'nudge', '%9'], cmd
            assert open(cmd[4], encoding='utf-8').read() == 'fail open on append_pending'
            assert not os.path.exists(os.path.join(state_err2, 'pending.md'))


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
