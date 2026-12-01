#!/usr/bin/env python3
"""Tests for the public-clone update path (_public_merge via cmd_update) in harness.py. Every repo lives in a
Python tempfile directory; the installer run is faked, git and install.py --print-version are real.
Run: python3 templates/harness/tests/test_public_home.py"""
import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import harness  # noqa: E402

INSTALL_PY = os.path.join(HERE, '..', '..', '..', 'install.py')
GIT = ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false']
IDENT = {'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid',
         'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'}
REAL_RUN = subprocess.run


def git(cwd, *args):
    r = subprocess.run(GIT + list(args), cwd=cwd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError('git %s failed: %s' % (' '.join(args), r.stderr))
    return r.stdout


def make_origin_and_clone(tmp):
    """Bare origin with one commit on main (PUBLIC_RELEASE + install.py at VERSION 9.9.9), cloned to tmp/clone."""
    origin = os.path.join(tmp, 'origin.git')
    seed = os.path.join(tmp, 'seed')
    clone = os.path.join(tmp, 'clone')
    os.makedirs(seed)
    git(tmp, 'init', '-q', '--bare', '--initial-branch=main', origin)
    git(seed, 'init', '-q', '--initial-branch=main')
    with open(INSTALL_PY, encoding='utf-8') as f:
        src = f.read()
    src, n = re.subn(r"^VERSION = .*$", "VERSION = '9.9.9'", src, count=1, flags=re.M)
    assert n == 1, 'no VERSION line in install.py'
    with open(os.path.join(seed, 'install.py'), 'w', encoding='utf-8') as f:
        f.write(src)
    open(os.path.join(seed, 'PUBLIC_RELEASE'), 'w').close()
    os.makedirs(os.path.join(seed, 'templates'))
    with open(os.path.join(seed, 'templates', 'CLAUDE.public-home.md'), 'w') as f:
        f.write('# Home\n\nFix in templates/, commit on local.\n')
    git(seed, 'add', 'install.py', 'PUBLIC_RELEASE', 'templates')
    git(seed, 'commit', '-q', '-m', 'initial')
    git(seed, 'push', '-q', origin, 'main:main')
    git(tmp, 'clone', '-q', '--branch', 'main', origin, clone)
    return clone


def write(path, text):
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def upstream_commit(tmp, files, version=None, msg='upstream change'):
    """Commit `files` (name -> text) in the seed repo and push it to origin main."""
    seed = os.path.join(tmp, 'seed')
    origin = os.path.join(tmp, 'origin.git')
    for name, text in files.items():
        write(os.path.join(seed, name), text)
        git(seed, 'add', name)
    if version:
        p = os.path.join(seed, 'install.py')
        text = open(p, encoding='utf-8').read()
        write(p, re.sub(r"^VERSION = .*$", "VERSION = '%s'" % version, text, count=1, flags=re.M))
        git(seed, 'add', 'install.py')
    git(seed, 'commit', '-q', '-m', msg)
    git(seed, 'push', '-q', origin, 'main:main')


def local_commit(clone, files, msg='local change'):
    for name, text in files.items():
        write(os.path.join(clone, name), text)
        git(clone, 'add', name)
    git(clone, 'commit', '-q', '-m', msg)


@contextlib.contextmanager
def public_env(public=True):
    """Yield (tmp, clone, project, calls). The clone is on branch local (tracking origin/main) with the private
    excludes a real setup would add, and holds shared.txt. calls collects the installer runs."""
    with tempfile.TemporaryDirectory(prefix='test_public_home_') as tmp:
        tmp = os.path.realpath(tmp)
        clone = make_origin_and_clone(tmp)
        upstream_commit(tmp, {'shared.txt': 'a\nb\nc\n'}, msg='add shared')
        git(clone, 'pull', '-q', '--ff-only')
        if not public:
            git(os.path.join(tmp, 'seed'), 'rm', '-q', 'PUBLIC_RELEASE')
            git(os.path.join(tmp, 'seed'), 'commit', '-q', '-m', 'drop PUBLIC_RELEASE')
            git(os.path.join(tmp, 'seed'), 'push', '-q', os.path.join(tmp, 'origin.git'), 'main:main')
            git(clone, 'pull', '-q', '--ff-only')
        else:
            git(clone, 'checkout', '-q', '-b', 'local', '--track', 'origin/main')
        with open(os.path.join(clone, '.git', 'info', 'exclude'), 'a') as f:
            f.write('CLAUDE.md\n.claude/\nhx\ndocs/inbox/\n')
        project = os.path.join(tmp, 'myproj')
        os.makedirs(project)
        calls = []

        def fake_run(cmd, *a, **kw):
            if isinstance(cmd, list) and any(str(c).endswith('install.py') for c in cmd):
                if '--project-dir' in cmd:
                    calls.append(cmd)
                    return subprocess.CompletedProcess(cmd, 0, '', '')
                if '--setup-clone' in cmd:
                    return subprocess.CompletedProcess(cmd, 0, '', '')
            return REAL_RUN(cmd, *a, **kw)

        env = dict(IDENT, HARNESS_SOURCE=clone)
        with mock.patch.object(harness, 'ROOT', project), \
                mock.patch.object(harness, 'config',
                                  return_value={'harness_version': '9.9.9', 'source': clone}), \
                mock.patch.object(harness, '_current_boot_id', return_value=''), \
                mock.patch.object(harness.subprocess, 'run', fake_run), \
                mock.patch.dict(os.environ, env):
            yield tmp, clone, project, calls


def update():
    """Run cmd_update; stdout and stderr are both returned, so a test sees an error printed on either."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = harness.cmd_update(False)
    assert rc == 0, (rc, out.getvalue())
    return out.getvalue()


def head(clone):
    return git(clone, 'rev-parse', 'HEAD').strip()


def tickets(clone):
    inbox = os.path.join(clone, 'docs', 'inbox')
    if not os.path.isdir(inbox):
        return []
    return [harness._read_ticket(os.path.join(inbox, n)) for n in sorted(os.listdir(inbox)) if n.endswith('.md')]


def merge_head(clone):
    return os.path.exists(os.path.join(clone, '.git', 'MERGE_HEAD'))


def make_clash(tmp, clone):
    upstream_commit(tmp, {'shared.txt': 'a\nupstream\nc\n'}, version='9.9.10')
    local_commit(clone, {'shared.txt': 'a\nlocal\nc\n'})


def test_clean_merge():
    with public_env() as (tmp, clone, project, calls):
        upstream_commit(tmp, {'up.txt': 'up\n'}, version='9.9.10')
        local_commit(clone, {'mine.txt': 'mine\n'})
        out = update()
        subjects = git(clone, 'log', '--format=%s').splitlines()
        assert 'upstream change' in subjects and 'local change' in subjects, subjects
        assert git(clone, 'branch', '--show-current').strip() == 'local'
        assert os.path.exists(os.path.join(clone, 'up.txt')) and os.path.exists(os.path.join(clone, 'mine.txt'))
        assert not merge_head(clone)
        assert '+local.' in out, out
        assert len(calls) == 1 and '9.9.10' in out, (calls, out)
        assert tickets(clone) == []


def test_clash_aborts_and_files():
    with public_env() as (tmp, clone, project, calls):
        make_clash(tmp, clone)
        before = head(clone)
        out = update()
        assert not merge_head(clone), out
        assert git(clone, 'status', '--porcelain').strip() == '', git(clone, 'status', '--porcelain')
        assert head(clone) == before
        found = tickets(clone)
        assert len(found) == 1, (found, out)
        assert found[0]['title'] == 'merge clash with upstream 9.9.10', found[0]
        assert 'shared.txt' in found[0]['detail'], found[0]
        assert 'upstream sha ' in found[0]['detail'], found[0]
        assert calls == [], calls
        assert 'clashed' in out, out


def test_clash_dedupe():
    with public_env() as (tmp, clone, project, calls):
        make_clash(tmp, clone)
        before = head(clone)
        update()
        update()
        found = tickets(clone)
        assert len(found) == 1, found
        assert found[0]['status'] == 'open', found[0]
        assert head(clone) == before and not merge_head(clone)
        assert calls == [], calls


def test_untracked_overwrite():
    with public_env() as (tmp, clone, project, calls):
        upstream_commit(tmp, {'new.txt': 'from upstream\n'}, version='9.9.10')
        write(os.path.join(clone, 'new.txt'), 'mine, untracked\n')
        before = head(clone)
        out = update()
        assert not merge_head(clone), out
        assert head(clone) == before
        assert open(os.path.join(clone, 'new.txt'), encoding='utf-8').read() == 'mine, untracked\n'
        assert 'abort' not in out.lower() and 'fatal' not in out.lower(), out
        found = tickets(clone)
        assert len(found) == 1, (found, out)
        assert found[0]['title'] == 'merge clash with upstream 9.9.10', found[0]
        assert 'upstream sha ' in found[0]['detail'], found[0]
        assert calls == [], calls


def test_dirty_not_updated():
    with public_env() as (tmp, clone, project, calls):
        upstream_commit(tmp, {'up.txt': 'up\n'}, version='9.9.10')
        write(os.path.join(clone, 'shared.txt'), 'a\nedited\nc\n')
        before = head(clone)
        out = update()
        assert 'not updated: uncommitted harness changes in %s' % clone in out, out
        assert head(clone) == before and not merge_head(clone)
        assert not os.path.exists(os.path.join(clone, 'up.txt'))
        assert open(os.path.join(clone, 'shared.txt'), encoding='utf-8').read() == 'a\nedited\nc\n'
        assert tickets(clone) == []


def test_fetch_fails():
    with public_env() as (tmp, clone, project, calls):
        upstream_commit(tmp, {'up.txt': 'up\n'}, version='9.9.10')
        git(clone, 'remote', 'set-url', 'origin', os.path.join(tmp, 'missing.git'))
        before = head(clone)
        out = update()
        assert 'could not reach the harness repository; using the local copy' in out, out
        assert head(clone) == before and not merge_head(clone)
        assert not os.path.exists(os.path.join(clone, 'up.txt'))
        assert tickets(clone) == []


def test_private_path_unchanged():
    with public_env(public=False) as (tmp, clone, project, calls):
        assert not os.path.exists(os.path.join(clone, 'PUBLIC_RELEASE'))
        upstream_commit(tmp, {'up.txt': 'up\n'})
        out = update()
        assert 'pulled 1 new commit(s) into %s' % clone in out, out
        assert os.path.exists(os.path.join(clone, 'up.txt'))
        # a diverged branch named local without PUBLIC_RELEASE keeps the ff-only refusal
        git(clone, 'checkout', '-q', '-b', 'local', '--track', 'origin/main')
        local_commit(clone, {'mine.txt': 'mine\n'})
        upstream_commit(tmp, {'up2.txt': 'up2\n'})
        before = head(clone)
        out = update()
        assert '1 new commit(s) upstream, not pulled: local branch has diverged in %s' % clone in out, out
        assert head(clone) == before and not merge_head(clone)
        assert not os.path.exists(os.path.join(clone, 'up2.txt'))
        assert tickets(clone) == []


TICKET_ID = '20261120-120000-myproj'


def make_open_ticket(root):
    path = os.path.join(root, 'docs', 'inbox', TICKET_ID + '.md')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    harness._write_ticket(path, {
        'title': 'Guard drops prompt', 'status': 'open', 'project': 'myproj', 'root': '/nonexistent/myproj',
        'version': '1.0.44', 'filed': '2026-11-20 12:00', 'pane': '', 'fixed_in': '', 'note': '',
        'detail': 'Detail line 1\nDetail line 2',
    })
    return path


def close_ticket(root):
    out = io.StringIO()
    with mock.patch.object(harness, 'ROOT', root), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = harness.cmd_harness_bug(['close', TICKET_ID, '--note', 'done'])
    return rc, out.getvalue()


def test_close_refuses_dirty():
    with public_env() as (tmp, clone, project, calls):
        assert os.path.exists(os.path.join(clone, 'PUBLIC_RELEASE'))
        path = make_open_ticket(clone)
        before = open(path, encoding='utf-8').read()
        write(os.path.join(clone, 'shared.txt'), 'a\nedited\nc\n')
        rc, out = close_ticket(clone)
        assert rc == 1, (rc, out)
        assert 'shared.txt' in out and 'local' in out, out
        assert open(path, encoding='utf-8').read() == before
        assert harness._read_ticket(path)['status'] == 'open'


def test_close_ok_clean():
    with public_env() as (tmp, clone, project, calls):
        path = make_open_ticket(clone)
        rc, out = close_ticket(clone)
        assert rc == 0, (rc, out)
        t = harness._read_ticket(path)
        assert t['status'] == 'fixed' and t['note'] == 'done', t


@contextlib.contextmanager
def tmux_stub(windows, exit_code=0):
    """A fake `tmux` first on PATH. It appends its argv (one line per call) to the log and, for list-windows,
    prints `windows`. Yields (clone_dir, log_path); TMUX is set."""
    with tempfile.TemporaryDirectory(prefix='test_public_home_tmux_') as tmp:
        tmp = os.path.realpath(tmp)
        bindir = os.path.join(tmp, 'bin')
        os.makedirs(bindir)
        log = os.path.join(tmp, 'tmux.log')
        script = os.path.join(bindir, 'tmux')
        write(script, '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$STUB_LOG"\n'
                      'if [ "$1" = list-windows ]; then printf \'%s\' "$STUB_WINDOWS"; fi\n'
                      'exit "$STUB_EXIT"\n')
        os.chmod(script, 0o755)
        clone = os.path.join(tmp, 'clone')
        os.makedirs(clone)
        env = {'PATH': bindir + os.pathsep + os.environ.get('PATH', ''), 'TMUX': '/tmp/stub-tmux,1,0',
               'STUB_LOG': log, 'STUB_WINDOWS': windows, 'STUB_EXIT': str(exit_code)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(harness, 'config', return_value={}), \
                mock.patch.object(harness, 'config_dir_prefix', return_value=''):
            yield clone, log


def tmux_calls(log):
    return open(log, encoding='utf-8').read().splitlines() if os.path.exists(log) else []


def test_window_no_tmux():
    with tempfile.TemporaryDirectory(prefix='test_public_home_') as tmp:
        env = {k: v for k, v in os.environ.items() if k != 'TMUX'}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(harness.subprocess, 'run') as run:
            res = harness.ensure_harness_window(tmp)
        assert res == 'cd %s && ./hx start' % tmp, res
        assert not run.called


def test_window_exists():
    with tmux_stub('main\nharness\n') as (clone, log):
        assert harness.ensure_harness_window(clone) == 'exists'
        calls = tmux_calls(log)
        assert calls == ["list-windows -F #{window_name}"], calls


def test_window_started():
    with tmux_stub('main\nharness2\n') as (clone, log):
        assert harness.ensure_harness_window(clone) == 'started'
        calls = tmux_calls(log)
        assert len(calls) == 2 and calls[0].startswith('list-windows'), calls
        assert calls[1].startswith('new-window') and '-n harness -c %s' % clone in calls[1], calls


def test_window_tmux_error():
    with tmux_stub('harness\n', exit_code=1) as (clone, log):
        assert harness.ensure_harness_window(clone) == 'cd %s && ./hx start' % clone
        assert not any(c.startswith('new-window') for c in tmux_calls(log))
    with tempfile.TemporaryDirectory(prefix='test_public_home_') as tmp:
        empty = os.path.join(tmp, 'empty')
        os.makedirs(empty)
        with mock.patch.dict(os.environ, {'PATH': empty, 'TMUX': '/tmp/stub-tmux,1,0'}):
            assert harness.ensure_harness_window(tmp) == 'cd %s && ./hx start' % tmp


def file_bug_no_live_pane(public, result='started'):
    """File a bug from a project whose home has no live pane; returns (output, ensure_harness_window mock)."""
    with tempfile.TemporaryDirectory(prefix='test_public_home_') as tmp:
        tmp = os.path.realpath(tmp)
        fake_home = os.path.join(tmp, 'home')
        proj = os.path.join(tmp, 'myproj')
        state = os.path.join(tmp, 'state')
        os.makedirs(os.path.join(fake_home, '.claude', 'harness', 'state', 'sessions'))
        os.makedirs(proj)
        if public:
            open(os.path.join(fake_home, 'PUBLIC_RELEASE'), 'w').close()
        out = io.StringIO()
        with mock.patch.object(harness, 'ROOT', proj), \
                mock.patch.object(harness, '_state_dir', return_value=state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.0.0'}), \
                mock.patch.object(harness, '_current_boot_id', return_value=''), \
                mock.patch.object(harness, 'pane_alive', return_value=False), \
                mock.patch.object(harness, 'ensure_harness_window', return_value=result) as ensure, \
                mock.patch.dict(os.environ, {'HARNESS_STATE_DIR': state}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = harness.cmd_harness_bug(['Nobody home', '--detail', 'Run the hook twice to reproduce the crash'])
        assert rc == 0, (rc, out.getvalue())
        assert os.path.isdir(os.path.join(fake_home, 'docs', 'inbox'))
        assert 'waits for the next home session' in out.getvalue()
        return out.getvalue(), ensure, fake_home


def test_bug_starts_window():
    out, ensure, fake_home = file_bug_no_live_pane(True, 'started')
    ensure.assert_called_once_with(fake_home)
    assert 'harness window' in out, out
    cmd = 'cd /x && ./hx start'
    out, ensure, fake_home = file_bug_no_live_pane(True, cmd)
    assert ensure.called and 'start the harness session: ' + cmd in out, out
    out, ensure, fake_home = file_bug_no_live_pane(True, 'exists')
    assert ensure.called and 'harness window' not in out and 'start the harness session' not in out, out
    out, ensure, fake_home = file_bug_no_live_pane(False, 'started')
    assert not ensure.called, out
    assert 'harness window' not in out and 'start the harness session' not in out, out


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('public-home tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
