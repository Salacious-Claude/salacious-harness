"""Tests for announce.py: quiet gate, routing, pending relay, seen-once notes, holds. Run: python3 test_announce.py"""
import json
import os
import sys
import tempfile
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import announce  # noqa: E402


def _fresh_state():
    d = tempfile.mkdtemp(prefix='announce-state-')
    os.environ['HARNESS_ANNOUNCE_DIR'] = d
    return d


def _project(parked=None, busy=None, pane=None):
    p = tempfile.mkdtemp(prefix='announce-proj-')
    state = os.path.join(p, '.claude', 'harness', 'state')
    os.makedirs(os.path.join(state, 'sessions'))
    if parked is not None:
        with open(os.path.join(state, 'parked'), 'w') as f:
            f.write(parked)
    if busy is not None:
        with open(os.path.join(state, 'sessions', 's1.json'), 'w') as f:
            json.dump({'pane': pane, 'busy': busy}, f)
    return p


class _Typer:
    def __init__(self):
        self.calls = []

    def __call__(self, pane, text):
        self.calls.append((pane, text))


def test_quiet_session_archived_or_parked():
    _fresh_state()
    plain = _project()
    assert announce.quiet_session('a', plain) is False
    announce.write_archived(['a', 'a', 'b'])
    assert announce.read_archived() == ['a', 'b']
    assert announce.quiet_session('a', plain) is True
    assert announce.quiet_session('c', plain) is False
    owner = _project(parked='0 owner\n')
    assert announce.quiet_session('c', owner) is True
    timed = _project(parked='1000\n')
    assert announce.quiet_session('c', timed, now=500) is True
    assert announce.quiet_session('c', timed, now=2000) is False
    garbage = _project(parked='xyz\n')
    assert announce.quiet_session('c', garbage) is True
    for bad in (['x/y'], ['a\nb'], [''], [3], 'a'):
        try:
            announce.write_archived(bad)
        except ValueError:
            pass
        else:
            raise AssertionError('write_archived accepted %r' % (bad,))


def test_send_routes_archived_parked_idle_busy():
    _fresh_state()
    p_arch = _project()
    p_park = _project(parked='0 owner\n')
    p_idle = _project(busy='idle', pane='%3')
    p_busy = _project(busy='busy', pane='%4')
    announce.write_archived(['arch'])
    other = tempfile.mkdtemp(prefix='announce-nonharness-')
    lines = ['arch\t%1\t' + p_arch, 'park\t%2\t' + p_park,
             'idle\t%3\t' + os.path.join(p_idle, 'sub'), 'busy\t%4\t' + p_busy,
             'other\t%5\t' + other]
    os.makedirs(os.path.join(p_idle, 'sub'))
    found = announce.live_sessions(list_panes=lambda: lines)
    if announce._harness_root(other) is None:
        assert 'other' not in [s['tmux'] for s in found]
    sessions = [s for s in found if s['tmux'] != 'other']
    assert [s['tmux'] for s in sessions] == ['arch', 'park', 'idle', 'busy']
    assert sessions[2]['project'] == p_idle and sessions[2]['busy'] is False
    assert sessions[3]['busy'] is True
    typer = _Typer()
    res = announce.send('RAM hold', sessions=sessions, type_fn=typer, now=100)
    rid = res['id']
    assert rid == 1
    msg = 'ANNOUNCE %d: RAM hold' % rid
    assert res['pending'] == ['arch', 'park']
    assert msg in announce.take_pending(p_arch)
    assert msg in announce.take_pending(p_park)
    assert res['typed'] == ['idle']
    assert typer.calls == [('%3', msg)]
    assert res['busy'] == ['busy']
    assert not os.path.exists(announce.pending_path(p_busy))
    assert not os.path.exists(announce.pending_path(p_idle))
    assert announce.unseen_notes('idle') == []


def test_pending_relay_take_then_clear():
    _fresh_state()
    p = _project()
    assert announce.take_pending(p) == ''
    announce.append_pending(p, 'ANNOUNCE 1: one')
    announce.append_pending(p, 'ANNOUNCE 2: two')
    got = announce.take_pending(p)
    assert 'ANNOUNCE 1: one' in got and 'ANNOUNCE 2: two' in got
    assert got.index('one') < got.index('two')
    assert announce.take_pending(p) == got
    announce.clear_pending(p)
    assert announce.take_pending(p) == ''


def test_unseen_note_shown_once():
    _fresh_state()
    rec = announce.add('hello', now=1)
    assert rec['id'] == 1 and rec['hold'] is False and rec['cleared'] is False
    notes = announce.unseen_notes('s1')
    assert len(notes) == 1 and 'ANNOUNCE 1' in notes[0] and 'hello' in notes[0]
    assert announce.unseen_notes('s1') == []
    assert len(announce.unseen_notes('s2', mark=False)) == 1
    assert len(announce.unseen_notes('s2')) == 1
    assert announce.unseen_notes('s2') == []
    announce.add('second')
    notes = announce.unseen_notes('s1')
    assert len(notes) == 1 and 'second' in notes[0]


def test_hold_shows_until_cleared_and_clear_sends_resume():
    _fresh_state()
    rec = announce.add('hold RAM', hold=True)
    for _ in range(3):
        notes = announce.unseen_notes('s1')
        assert len(notes) == 1 and 'hold RAM' in notes[0]
    p_idle = _project(busy=False, pane='%9')
    sessions = [dict(tmux='idle', pane='%9', project=p_idle, busy=False)]
    typer = _Typer()
    out = announce.clear_and_resume(rec['id'], sessions=sessions, type_fn=typer, now=50)
    assert [r['id'] for r in out['cleared']] == [rec['id']]
    assert typer.calls == [('%9', 'ANNOUNCE 2: RESUME: hold 1 cleared: hold RAM')]
    assert all(r['cleared'] for r in announce.list_all() if r['id'] == rec['id'])
    notes = announce.unseen_notes('s1')
    assert len(notes) == 1 and 'RESUME: hold 1 cleared' in notes[0]
    assert announce.unseen_notes('s1') == []
    assert announce.clear() == []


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
