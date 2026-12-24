#!/usr/bin/env python3
"""Tests for the ticket system wiring in harness.py: header lines, dispatch, filing and closing a harness bug.
Run: python3 templates/harness/tests/test_ticket_harness_bug.py"""

import contextlib
import io
import os
import shutil
import sys
import tempfile
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
HARNESS_DIR = os.path.dirname(TESTS_DIR)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
if HARNESS_DIR not in sys.path:
    sys.path.insert(0, HARNESS_DIR)

import scratch_tmp  # noqa: F401,E402
os.environ['HX_TICKETS_DIR'] = tempfile.mkdtemp(prefix='ticket-harness-bug-')   # never the real user store
import harness  # noqa: E402
import ticket_cli  # noqa: E402
import tickets  # noqa: E402

DETAIL = 'Run the hook twice to reproduce the crash'
TESTED = 'ran the hook tests twice on this machine'


@contextlib.contextmanager
def _filing_env():
    """Yield (fake_home, inbox): a temp harness home, project, state dir and ticket store."""
    base = os.path.realpath(tempfile.mkdtemp(prefix='ticket-filing-'))
    fake_home = os.path.join(base, 'home')
    fake_proj = os.path.join(base, 'myproj')
    state = os.path.join(base, 'state')
    os.makedirs(fake_home)
    os.makedirs(fake_proj)
    with open(os.path.join(fake_home, 'install.py'), 'w', encoding='utf-8') as fh:
        fh.write("VERSION = '9.9.9'\n")
    env = {'HX_TICKETS_DIR': os.path.join(base, 'tickets'), 'HARNESS_STATE_DIR': state, 'TMUX_PANE': ''}
    try:
        with mock.patch.object(harness, 'ROOT', fake_proj), \
                mock.patch.object(harness, '_state_dir', return_value=state), \
                mock.patch.object(harness, 'home', return_value=fake_home), \
                mock.patch.object(harness, 'config', return_value={'harness_version': '1.2.3'}), \
                mock.patch.object(harness, 'pane_alive', return_value=False), \
                mock.patch.object(harness, 'spawn_nudge'), \
                mock.patch.dict(os.environ, env):
            yield fake_home, os.path.join(fake_home, 'docs', 'inbox')
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _run(args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = harness.cmd_harness_bug(args)
    return rc, out.getvalue()


def _file_bug(inbox):
    """File one bug; return its path in the inbox."""
    rc, out = _run(['Hook crashes', '--detail', DETAIL, '--tested', TESTED])
    assert rc == 0, (rc, out)
    names = [n for n in os.listdir(inbox) if n.endswith('.md')]
    assert len(names) == 1, names
    return os.path.join(inbox, names[0])


def _read(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


def test_write_read_roundtrip_with_id_kind_links():
    tmp = tempfile.mkdtemp(prefix='ticket-roundtrip-')
    try:
        path = os.path.join(tmp, 'bug.md')
        ticket = {
            'title': 'Hook crashes', 'status': 'open', 'project': 'myproj', 'root': '/tmp/myproj',
            'version': '1.2.3', 'filed': '2026-12-22 10:00', 'pane': '%7', 'fixed_in': '', 'note': '',
            'tested': TESTED, 'id': 'T-0042', 'kind': 'bug', 'links': 'commit:abc123, route:run1',
            'incident': 'step:42', 'detail': DETAIL,
        }
        harness._write_ticket(path, ticket)
        parsed = harness._read_ticket(path)
        assert parsed['id'] == 'T-0042', parsed
        assert parsed['kind'] == 'bug', parsed
        assert parsed['links'] == 'commit:abc123, route:run1', parsed
        assert parsed == ticket, parsed
        head = _read(path).split('\n\n', 1)[0].split('\n')
        assert [ln.split(':', 1)[0] for ln in head[1:]] == [
            'status', 'project', 'root', 'version', 'filed', 'pane', 'fixed_in', 'note', 'tested',
            'id', 'kind', 'links', 'incident'], head
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_old_ticket_without_id_reads():
    tmp = tempfile.mkdtemp(prefix='ticket-old-')
    try:
        path = os.path.join(tmp, 'old.md')
        text = ('# Old bug\nstatus: open\nproject: myproj\nroot: /tmp/myproj\nversion: 1.0.0\n'
                'filed: 2026-11-20 12:00\npane:\nfixed_in:\nnote:\ntested:\nincident: step:1\n\nRepro steps\n')
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(text)
        ticket = harness._read_ticket(path)
        assert ticket['title'] == 'Old bug' and ticket['status'] == 'open', ticket
        assert ticket['incident'] == 'step:1' and ticket['detail'] == 'Repro steps\n', ticket
        assert not {'id', 'kind', 'links'} & set(ticket), ticket
        harness._write_ticket(path, ticket)
        assert _read(path) == text, _read(path)
        # an empty id counts as no id, whatever kind and links hold
        harness._write_ticket(path, dict(ticket, id='', kind='bug', links='x'))
        assert _read(path) == text, _read(path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_ticket_dispatch_usage_exit_2():
    cwd = os.getcwd()
    try:
        with contextlib.redirect_stdout(io.StringIO()) as direct:
            expected = ticket_cli.main([])
        with mock.patch.object(sys, 'argv', [sys.argv[0], 'ticket']), \
                contextlib.redirect_stdout(io.StringIO()) as dispatched:
            rc = harness.main()   # changes the working directory to ROOT
    finally:
        os.chdir(cwd)
    assert expected == 2, expected
    assert rc == expected, rc
    assert dispatched.getvalue() == direct.getvalue(), dispatched.getvalue()


def test_filing_bug_emits_filed_event_and_sets_id():
    with _filing_env() as (_fake_home, inbox):
        path = _file_bug(inbox)
        ticket = harness._read_ticket(path)
        assert ticket.get('id'), ticket
        assert 'kind: bug' in _read(path).split('\n\n', 1)[0].split('\n'), _read(path)
        assert os.path.isfile(os.path.join(os.environ['HX_TICKETS_DIR'], 'events.jsonl'))
        filed = [ev for ev in tickets.read_events() if ev['type'] == 'filed']
        assert len(filed) == 1, filed
        assert filed[0]['ticket'] == ticket['id'], filed
        assert filed[0]['project'] == 'myproj', filed
        data = filed[0]['data']
        assert (data['kind'], data['title'], data['detail']) == ('bug', 'Hook crashes', DETAIL), data


def test_close_emits_status_event():
    with _filing_env() as (fake_home, inbox):
        path = _file_bug(inbox)
        tid = harness._read_ticket(path)['id']
        with mock.patch.object(harness, 'ROOT', fake_home):
            rc, out = _run(['close', os.path.basename(path)[:-3], '--note', 'released'])
        assert rc == 0, (rc, out)
        closed = harness._read_ticket(path)
        assert closed['status'] == 'fixed' and closed['id'] == tid and closed['kind'] == 'bug', closed
        events = [ev for ev in tickets.read_events() if ev['type'] == 'status']
        assert len(events) == 1, events
        assert events[0]['ticket'] == tid and events[0]['project'] == 'myproj', events
        assert events[0]['data'] == {'status': 'fixed', 'note': 'released'}, events
        assert tickets.show_ticket(tid)['status'] == 'fixed'


TESTS = [
    test_write_read_roundtrip_with_id_kind_links,
    test_old_ticket_without_id_reads,
    test_ticket_dispatch_usage_exit_2,
    test_filing_bug_emits_filed_event_and_sets_id,
    test_close_emits_status_event,
]


if __name__ == '__main__':
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print('PASS', fn.__name__)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print('FAIL', fn.__name__, type(exc).__name__, exc)
    print('%d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    sys.exit(1 if failed else 0)
