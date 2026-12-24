"""Fail-open readers and write_archived validation for announce.py. Run: python3 test_announce_failopen.py"""
import json
import os
import sys
import tempfile
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import announce  # noqa: E402


def _fresh_state():
    d = tempfile.mkdtemp(prefix='announce-failopen-state-')
    os.environ['HARNESS_ANNOUNCE_DIR'] = d
    return d


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


def _check_readers(project, session, expect_records, parked=False):
    assert announce.read_archived() == [], announce.read_archived()
    records = announce.list_all()
    assert records == expect_records, records
    assert announce.is_parked(project) is parked
    assert announce.quiet_session(session, project) is parked
    pending = announce.take_pending(project)
    assert pending == '', repr(pending)
    notes = announce.unseen_notes(session)
    assert isinstance(notes, list), notes


def test_bad_files_fail_open():
    session = 'sess-a'

    # Missing files: empty state dir, project without .claude at all.
    state = _fresh_state()
    project = tempfile.mkdtemp(prefix='announce-failopen-proj-')
    _check_readers(project, session, [])

    # Garbage content in every file the readers touch.
    state = _fresh_state()
    project = tempfile.mkdtemp(prefix='announce-failopen-proj-')
    proj_state = os.path.join(project, '.claude', 'harness', 'state')
    good = {'id': 3, 'time': 1.0, 'text': 'hello', 'hold': False, 'cleared': False}
    _write(os.path.join(state, 'archived.json'), b'{not json at all')
    _write(os.path.join(state, 'announcements.jsonl'), b'\n'.join([
        b'garbage line',
        b'{"id": "x", "text": "string id"}',
        b'[1, 2, 3]',
        b'{"id": true, "text": "bool id"}',
        b'{"text": "no id"}',
        b'\xff\xfe\x00 not utf8',
        json.dumps(good).encode('utf-8'),
        b'{"id": 4, "text": "truncated',
    ]) + b'\n')
    _write(announce._seen_path(session), b'not-a-number\x00\xff')
    _write(os.path.join(proj_state, 'parked'), b'soon-ish owner\n')
    _write(os.path.join(proj_state, 'pending.md'), b'\xff\xfe\xfa\x00\x80 garbage')
    # An unreadable park file counts as parked: nothing is typed into that session.
    _check_readers(project, session, [], parked=True)  # non-utf8 byte makes the whole jsonl unreadable -> []

    # Garbage lines in a readable (utf-8) jsonl: bad lines skipped, good line kept.
    _write(os.path.join(state, 'announcements.jsonl'), b'\n'.join([
        b'garbage line',
        b'{"id": "x", "text": "string id"}',
        b'[1, 2, 3]',
        b'{"id": true, "text": "bool id"}',
        b'{"text": "no id"}',
        json.dumps(good).encode('utf-8'),
        b'{"id": 4, "text": "truncated',
    ]) + b'\n')
    _write(announce._seen_path(session), b'not-a-number')
    _check_readers(project, session, [good], parked=True)

    # Other garbage shapes for archived.json and parked.
    os.remove(os.path.join(proj_state, 'parked'))
    for archived in (b'{"a": 1}', b'[1, 2]', b'"name"', b'null', b'\xff\xfe'):
        _write(os.path.join(state, 'archived.json'), archived)
        assert announce.read_archived() == [], archived
        assert announce.quiet_session(session, project) is False, archived
    for parked in (b'', b'   \n', b'abc', b'1.5x', b'\xff\xfe'):
        _write(os.path.join(proj_state, 'parked'), parked)
        assert announce.is_parked(project) is True, parked
        assert announce.quiet_session(session, project) is True, parked


def test_write_archived_rejects_bad_names():
    state = _fresh_state()
    path = os.path.join(state, 'archived.json')
    bad_inputs = [
        'not-a-list',
        ('tuple',),
        {'a': 1},
        None,
        ['ok', 5],
        ['ok', None],
        [''],
        ['a/b'],
        ['ok', 'line\nbreak'],
    ]

    # Rejection before any valid write leaves archived.json absent.
    for bad in bad_inputs:
        try:
            announce.write_archived(bad)
        except ValueError:
            pass
        else:
            raise AssertionError('write_archived accepted %r' % (bad,))
        assert not os.path.exists(path), bad

    # Rejection after a valid write leaves archived.json byte-for-byte unchanged.
    announce.write_archived(['keep'])
    with open(path, 'rb') as f:
        before = f.read()
    for bad in bad_inputs:
        try:
            announce.write_archived(bad)
        except ValueError:
            pass
        else:
            raise AssertionError('write_archived accepted %r' % (bad,))
        with open(path, 'rb') as f:
            assert f.read() == before, bad
    assert announce.read_archived() == ['keep']

    # Valid list with duplicates: stored deduplicated, first-seen order, read back.
    announce.write_archived(['b', 'a', 'b', 'c', 'a'])
    with open(path, encoding='utf-8') as f:
        assert json.load(f) == ['b', 'a', 'c']
    assert announce.read_archived() == ['b', 'a', 'c'], announce.read_archived()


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
