#!/usr/bin/env python3
"""Tests for the `hx graph` subcommand in harness.py. No real graphify, no real build, no network.
Run: python3 templates/harness/tests/test_graph.py"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
import time
import traceback
from unittest import mock

HARNESS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, HARNESS)
import harness  # noqa: E402

TOOL = '/usr/bin/graphify'


@contextlib.contextmanager
def _env(git_dir=True):
    base = tempfile.mkdtemp(prefix='test_graph_')
    try:
        root = os.path.join(base, 'proj')
        os.makedirs(root)
        if git_dir:
            os.makedirs(os.path.join(root, '.git'))
        state = os.path.join(base, 'state')
        os.makedirs(state)
        paths = (os.path.join(state, 'graph.pid'), os.path.join(state, 'graph.log'))
        with mock.patch.object(harness, '_graph_paths', return_value=paths):
            yield root, paths
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _write_graph(root, mtime):
    out = os.path.join(root, 'graphify-out')
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, 'graph.json')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('{}')
    os.utime(path, (mtime, mtime))
    return path


def _which_tool(name):
    return TOOL if name == 'graphify' else None


def _git_repo(root, commit_ts):
    ident = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.com',
             'GIT_AUTHOR_DATE': '@%d +0000' % commit_ts,
             'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.com',
             'GIT_COMMITTER_DATE': '@%d +0000' % commit_ts}
    env = dict(os.environ, **ident)
    subprocess.run(['git', 'init', '-q', root], check=True, env=env, capture_output=True)
    subprocess.run(['git', '-C', root, '-c', 'commit.gpgsign=false', 'commit', '-q',
                    '--allow-empty', '-m', 'x'], check=True, env=env, capture_output=True)


def test_status_off():
    with _env() as (root, _p), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        st = harness.graph_status(root, {'graph': {'enabled': False}})
        assert st['state'] == 'off', st
        assert st['pid'] is None


def test_status_no_tool():
    with _env() as (root, _p), mock.patch.object(harness.shutil, 'which', return_value=None):
        st = harness.graph_status(root, {})
        assert st['state'] == 'no_tool', st


def test_status_not_repo():
    with _env(git_dir=False) as (root, _p), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        st = harness.graph_status(root, {})
        assert st['state'] == 'not_repo', st


def test_status_missing():
    with _env() as (root, _p), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        st = harness.graph_status(root, {})
        assert st['state'] == 'missing', st
        assert st['age_s'] is None


def test_status_stale_by_age():
    with _env() as (root, _p), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        now = time.time()
        _write_graph(root, now - 4 * 86400)
        with mock.patch.object(harness.subprocess, 'run', side_effect=OSError('no git')):
            st = harness.graph_status(root, {}, now=now)
        assert st['state'] == 'stale', st
        assert abs(st['age_s'] - 4 * 86400) < 5
        # a longer configured max age makes the same file fresh
        with mock.patch.object(harness.subprocess, 'run', side_effect=OSError('no git')):
            st = harness.graph_status(root, {'graph': {'max_age_days': 10}}, now=now)
        assert st['state'] == 'fresh', st


def test_status_stale_by_newer_commit():
    with _env(git_dir=False) as (root, _p), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        now = time.time()
        _git_repo(root, int(now))
        _write_graph(root, now - 1000)
        st = harness.graph_status(root, {}, now=now)
        assert st['state'] == 'stale', st


def test_status_fresh():
    with _env(git_dir=False) as (root, _p), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        now = time.time()
        _git_repo(root, int(now - 10000))
        _write_graph(root, now - 1000)
        st = harness.graph_status(root, {}, now=now)
        assert st['state'] == 'fresh', st
        assert st['pid'] is None
        assert abs(st['age_s'] - 1000) < 5


def test_status_building_live_pid():
    with _env() as (root, (pidfile, _log)), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write(str(os.getpid()))
        st = harness.graph_status(root, {})
        assert st['state'] == 'building', st
        assert st['pid'] == os.getpid()
        assert os.path.exists(pidfile)


def test_status_dead_pid_file_removed():
    with _env() as (root, (pidfile, _log)), mock.patch.object(harness.shutil, 'which', side_effect=_which_tool):
        with open(pidfile, 'w', encoding='utf-8') as f:
            f.write('99999')
        with mock.patch.object(harness.os, 'kill', side_effect=ProcessLookupError):
            st = harness.graph_status(root, {})
        assert st['state'] != 'building', st
        assert not os.path.exists(pidfile)


def test_start_writes_graphifyignore_when_absent():
    with _env() as (root, _p), mock.patch.object(harness.subprocess, 'Popen') as popen, \
            mock.patch.object(harness.shutil, 'which', return_value=None):
        popen.return_value.pid = 4242
        harness.graph_start(root, {})
        with open(os.path.join(root, '.graphifyignore'), encoding='utf-8') as f:
            assert f.read() == harness.GRAPH_IGNORE_DEFAULT


def test_start_never_overwrites_graphifyignore():
    with _env() as (root, _p), mock.patch.object(harness.subprocess, 'Popen') as popen, \
            mock.patch.object(harness.shutil, 'which', return_value=None):
        popen.return_value.pid = 4242
        path = os.path.join(root, '.graphifyignore')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('mine/\n')
        harness.graph_start(root, {})
        with open(path, encoding='utf-8') as f:
            assert f.read() == 'mine/\n'


def test_start_command():
    with _env() as (root, (pidfile, logfile)):
        with mock.patch.object(harness.subprocess, 'Popen') as popen, \
                mock.patch.object(harness.shutil, 'which', side_effect=lambda n: '/usr/bin/' + n if n == 'ionice' else None):
            popen.return_value.pid = 4242
            pid = harness.graph_start(root, {})
        assert pid == 4242
        args, kwargs = popen.call_args
        argv = args[0]
        assert argv[:2] == ['sh', '-c'], argv
        s = argv[2]
        for want in ('timeout', '1800', 'nice -n 19', 'graphify update', root, 'ionice -c3'):
            assert want in s, (want, s)
        assert kwargs['start_new_session'] is True
        assert kwargs['cwd'] == root
        assert kwargs['stdin'] is subprocess.DEVNULL
        assert kwargs['stderr'] is subprocess.STDOUT
        with open(pidfile, encoding='utf-8') as f:
            assert f.read().strip() == '4242'

        with mock.patch.object(harness.subprocess, 'Popen') as popen, \
                mock.patch.object(harness.shutil, 'which', return_value=None):
            popen.return_value.pid = 4243
            harness.graph_start(root, {'graph': {'timeout_s': 60}})
        s = popen.call_args[0][0][2]
        assert 'ionice' not in s, s
        assert 'timeout 60 nice -n 19' in s, s


def _state(state, reason='r', age=None, pid=None):
    return {'state': state, 'age_s': age, 'reason': reason, 'pid': pid}


ALL_STATES = ('off', 'no_tool', 'not_repo', 'building', 'missing', 'stale', 'fresh')


def _call(args, status=None, status_exc=None):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(harness, 'ROOT', '/nonexistent/root'), \
            mock.patch.object(harness, 'config', return_value={}), \
            mock.patch.object(harness, 'graph_status', side_effect=status_exc, return_value=status) as gs, \
            mock.patch.object(harness, 'graph_start', return_value=777) as start, \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = harness.cmd_graph(args)
    return rc, out.getvalue(), err.getvalue(), start, gs


def test_hook_silent_and_zero_in_every_state():
    for name in ALL_STATES:
        rc, out, err, _s, _g = _call(['--hook'], status=_state(name, pid=5 if name == 'building' else None))
        assert rc == 0, name
        assert out == '' and err == '', (name, out, err)
    rc, out, err, _s, _g = _call(['--hook'], status_exc=RuntimeError('boom'))
    assert rc == 0 and out == '' and err == ''
    # a failing start is swallowed too
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(harness, 'ROOT', '/nonexistent/root'), \
            mock.patch.object(harness, 'config', return_value={}), \
            mock.patch.object(harness, 'graph_status', return_value=_state('missing')), \
            mock.patch.object(harness, 'graph_start', side_effect=OSError('x')), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = harness.cmd_graph(['--hook'])
    assert rc == 0 and out.getvalue() == '' and err.getvalue() == ''


def test_hook_starts_only_when_missing_or_stale():
    for name in ALL_STATES:
        _rc, _o, _e, start, _g = _call(['--hook'], status=_state(name, pid=5 if name == 'building' else None))
        if name in ('missing', 'stale'):
            assert start.called, name
        else:
            assert not start.called, name


def test_check_exit_codes():
    for name in ALL_STATES:
        rc, out, _e, start, _g = _call(['--check'], status=_state(name, reason='why', age=3600.0))
        assert not start.called, name
        assert out.count('\n') == 1, out
        if name == 'fresh':
            assert rc == 0
            assert out.startswith('graph: fresh ('), out
        else:
            assert rc == 1, name
            assert out.startswith('graph: %s (' % name), out


def test_no_flag_behaviour():
    rc, out, _e, start, _g = _call([], status=_state('building', pid=321))
    assert rc == 0 and 'build already running (pid 321' in out, out
    assert not start.called
    for name in ('off', 'no_tool', 'not_repo'):
        rc, out, _e, start, _g = _call([], status=_state(name, reason='because'))
        assert rc == 1, name
        assert out.strip() == 'graph: because', out
        assert not start.called, name
    for name in ('missing', 'stale', 'fresh'):
        rc, out, _e, start, _g = _call([], status=_state(name, age=10.0))
        assert rc == 0, name
        assert start.called, name
        assert 'building in the background (pid 777' in out, out


def test_help_and_unknown_flag_exit_2():
    for args in (['--help'], ['--bogus'], ['--check', '--hook'], ['a', 'b']):
        rc, out, _e, start, gs = _call(args, status=_state('fresh'))
        assert rc == 2, args
        assert out.strip() == 'usage: hx graph [--check|--hook]', out
        assert not start.called


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    passed = 0
    failed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
        except Exception:
            failed += 1
            print('FAIL %s' % name)
            traceback.print_exc()
    if failed:
        print('%d passed, %d failed' % (passed, failed))
        sys.exit(1)
    print('%d passed' % passed)
