#!/usr/bin/env python3
"""Tests for harness-bug --reporter proposer in harness.py. Temp HARNESS_SOURCE and temp project root only.
Run: python3 templates/harness/tests/test_harness_bug_reporter.py"""
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
os.environ['HX_TICKETS_DIR'] = tempfile.mkdtemp(prefix='hx-tickets-')  # never the real ticket store
from unittest import mock

HARNESS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, HARNESS)
import harness  # noqa: E402


DETAIL = 'class: exception\nRun the daemon tick twice to reproduce the crash'
ARGS = ['Proposer fault', '--detail', DETAIL, '--reporter', 'proposer', '--incident', 'proposer:exception:abc123def456',
        '--no-wait']


@contextlib.contextmanager
def _env(root_is_home=False):
    """Yield (fake_home, root, inbox, state): a temp harness repo found through HARNESS_SOURCE and a temp
    project root (the harness repo itself when root_is_home)."""
    base = tempfile.mkdtemp(prefix='test_harness_bug_reporter_')
    try:
        fake_home = os.path.realpath(os.path.join(base, 'home'))
        os.makedirs(fake_home)
        with open(os.path.join(fake_home, 'install.py'), 'w', encoding='utf-8') as f:
            f.write("VERSION = '9.9.9'\n")
        root = fake_home
        if not root_is_home:
            root = os.path.realpath(os.path.join(base, 'myproj'))
            os.makedirs(root)
        state = os.path.join(base, 'state')
        env = {'HARNESS_SOURCE': fake_home, 'HARNESS_STATE_DIR': state, 'TMUX_PANE': ''}
        with mock.patch.object(harness, 'ROOT', root), \
                mock.patch.object(harness, '_state_dir', return_value=state), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.2.3'}), \
                mock.patch.object(harness, 'pane_alive', return_value=False), \
                mock.patch.object(harness, 'spawn_nudge'), \
                mock.patch.dict(os.environ, env), \
                contextlib.redirect_stderr(io.StringIO()):
            assert harness.home() == fake_home, harness.home()
            yield fake_home, root, os.path.join(fake_home, 'docs', 'inbox'), state
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _run(args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            rc = harness.cmd_harness_bug(args)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue()


def _tickets(inbox):
    return sorted(n for n in os.listdir(inbox) if n.endswith('.md')) if os.path.isdir(inbox) else []


def test_reporter_files_ticket_as_proposer():
    with _env() as (fake_home, root, inbox, state):
        assert os.path.basename(root) != 'proposer'
        rc, out = _run(ARGS)
        assert rc == 0, (rc, out)
        files = _tickets(inbox)
        assert len(files) == 1, files
        tid = files[0][:-3]
        assert re.fullmatch(r'\d{8}-\d{6}-proposer', tid), tid
        assert 'HARNESS_BUG_ID=' + tid in out.splitlines() or tid in out, out
        ticket = harness._read_ticket(os.path.join(inbox, files[0]))
        assert ticket['project'] == 'proposer', ticket
        assert ticket['root'] == root, ticket
        assert ticket['status'] == 'open', ticket
        assert ticket['title'] == 'Proposer fault', ticket
        assert ticket['incident'] == 'proposer:exception:abc123def456', ticket
        assert ticket['detail'] == DETAIL, ticket


def test_reporter_allowed_from_harness_repo():
    with _env(root_is_home=True) as (fake_home, root, inbox, state):
        assert root == fake_home
        # without --reporter the harness repo is still refused
        rc, out = _run(['Proposer fault', '--detail', DETAIL, '--incident', 'k1', '--no-wait'])
        assert rc == 1 and 'this is the harness repo: fix it here' in out, (rc, out)
        assert _tickets(inbox) == []
        rc, out = _run(ARGS)
        assert rc == 0, (rc, out)
        assert 'this is the harness repo' not in out, out
        files = _tickets(inbox)
        assert len(files) == 1, files
        assert re.fullmatch(r'\d{8}-\d{6}-proposer', files[0][:-3]), files
        ticket = harness._read_ticket(os.path.join(inbox, files[0]))
        assert ticket['project'] == 'proposer', ticket
        assert ticket['root'] == fake_home, ticket


def test_reporter_refused_without_incident_or_no_wait():
    head = ['Proposer fault', '--detail', DETAIL]
    bad = (
        ['--reporter', 'proposer'],
        ['--reporter', 'proposer', '--incident', 'k1'],
        ['--reporter', 'proposer', '--no-wait'],
        ['--reporter=proposer', '--no-wait'],
        ['--reporter', 'someone', '--incident', 'k1', '--no-wait'],
        ['--reporter=', '--incident', 'k1', '--no-wait'],
        ['--reporter', '--incident', 'k1', '--no-wait'],
        ['--reporter', 'proposer', '--reporter', 'proposer', '--incident', 'k1', '--no-wait'],
    )
    with _env() as (fake_home, root, inbox, state):
        for tail in bad:
            rc, out = _run(head + tail)
            assert rc == 2, (tail, rc, out)
            assert out == harness.HARNESS_BUG_USAGE + '\n', (tail, out)
            assert _tickets(inbox) == [], tail
            assert not os.path.exists(state), tail
        assert '--reporter proposer' in harness.HARNESS_BUG_USAGE
        # the equals form with both companions is accepted
        rc, out = _run(head + ['--reporter=proposer', '--incident=k1', '--no-wait'])
        assert rc == 0, (rc, out)
        assert len(_tickets(inbox)) == 1


def test_reporter_dedupes_open_incident():
    with _env() as (fake_home, root, inbox, state):
        rc, out = _run(ARGS)
        assert rc == 0, (rc, out)
        files = _tickets(inbox)
        assert len(files) == 1, files
        tid = files[0][:-3]
        path = os.path.join(inbox, files[0])
        original = open(path, encoding='utf-8').read()
        rc, out = _run(ARGS)
        assert rc == 0, (rc, out)
        assert out.splitlines()[-1] == 'HARNESS_BUG_ID=' + tid, out
        assert _tickets(inbox) == files
        assert open(path, encoding='utf-8').read() == original
        assert not os.path.exists(os.path.join(inbox, tid + '.waiters'))
        # a different key is a new ticket
        rc, out = _run(ARGS[:5] + ['--incident', 'proposer:writeback:000000000000', '--no-wait'])
        assert rc == 0, (rc, out)
        assert len(_tickets(inbox)) == 2


def test_reporter_writes_no_wait_state():
    for root_is_home in (False, True):
        with _env(root_is_home=root_is_home) as (fake_home, root, inbox, state):
            rc, out = _run(ARGS)
            assert rc == 0, (rc, out)
            assert len(_tickets(inbox)) == 1
            assert not os.path.exists(os.path.join(state, 'harness_wait'))
            assert not os.path.exists(state)
            rc, out = _run(ARGS)   # the dedupe path writes none either
            assert rc == 0, (rc, out)
            assert not os.path.exists(os.path.join(state, 'harness_wait'))
            assert not os.path.exists(os.path.join(root, '.claude', 'harness', 'state', 'harness_wait'))


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('harness-bug reporter tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
