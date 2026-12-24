"""Tests for park_override.py. Run: python3 templates/harness/tests/test_park_override.py"""
import json
import os
import subprocess
import sys
import tempfile
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import park_override  # noqa: E402


def _temp_state():
    d = tempfile.mkdtemp(prefix='park-override-state-')
    os.environ['HARNESS_ANNOUNCE_DIR'] = d
    return d


def test_grant_clamps_and_active_expires():
    d = _temp_state()
    assert park_override.DEFAULT_MIN == 30
    assert park_override.MAX_MIN == 120
    assert park_override.path() == os.path.join(d, 'park_override.json')

    until_low = park_override.grant(0, now=1000)
    assert until_low == 1060

    until_high = park_override.grant(999, now=1000)
    assert until_high == 1000 + park_override.MAX_MIN * 60

    try:
        park_override.grant('abc', now=1000)
    except ValueError:
        pass
    else:
        raise AssertionError('grant accepted non-numeric minutes')

    until = park_override.grant(10, now=2000)
    assert until == 2600
    assert park_override.active(now=2599) == until
    assert park_override.active(now=2600) == 0
    assert park_override.active(now=2601) == 0


def test_corrupt_file_is_inactive():
    _temp_state()
    assert park_override.active(now=1000) == 0

    bad_payloads = [
        json.dumps({'until': '9999', 'set_at': 1000}),
        json.dumps({'until': True, 'set_at': 1000}),
        json.dumps({'set_at': 1000}),
        '{not valid json',
        json.dumps([1, 2, 3]),
        json.dumps({'until': 9999, 'set_at': '1000'}),
        json.dumps({'until': 9999, 'set_at': True}),
    ]
    for raw in bad_payloads:
        with open(park_override.path(), 'w', encoding='utf-8') as f:
            f.write(raw)
        assert park_override.active(now=0) == 0, 'expected 0 for %r' % (raw,)


def test_revoke():
    _temp_state()
    until = park_override.grant(30, now=1000)
    assert park_override.active(now=1000) == until
    park_override.revoke()
    assert park_override.active(now=1000) == 0
    assert not os.path.exists(park_override.path())
    park_override.revoke()
    assert park_override.active(now=1000) == 0


def test_owner_command_matches_only_real_invocations():
    _temp_state()
    real = [
        {'tool_name': 'Bash', 'tool_input': {'command': 'hx park-override 30'}},
        {'tool_name': 'Bash', 'tool_input': {'command': './hx park-override'}},
        {'tool_name': 'Bash', 'tool_input': {'command': 'cd x && ./hx park-override 30'}},
        {'tool_name': 'Bash', 'tool_input': {'command': 'hg park-override'}},
        {'tool_name': 'Bash', 'tool_input': {'command': '/usr/local/bin/hx park-override 15'}},
        {'tool_name': 'ctx_execute', 'tool_input': {'language': 'shell', 'code': './hx park-override 30'}},
    ]
    for payload in real:
        assert park_override.owner_command(payload) is True, 'expected True for %r' % (payload,)

    not_real = [
        {'tool_name': 'Bash', 'tool_input': {'command': "grep 'hx park-override' f"}},
        {'tool_name': 'Bash', 'tool_input': {'command': 'echo hx park-override'}},
        {'tool_name': 'Bash', 'tool_input': {'command': 'cat hx park-override'}},
        {'tool_name': 'Bash', 'tool_input': {'command': 'git commit -m "add hx park-override helper"'}},
        {'tool_name': 'ctx_execute', 'tool_input': {'language': 'python', 'code': "grep 'hx park-override' f"}},
        {'tool_name': 'ctx_execute', 'tool_input': {'language': 'python', 'code': 'hx park-override 30'}},
        {'tool_name': 'ctx_execute', 'tool_input': {'language': 'shell', 'code': "grep 'hx park-override' f"}},
        {'tool_name': 'Write', 'tool_input': {'file_path': '/tmp/x', 'content': 'hx park-override 30'}},
        'hx park-override 30',
        None,
        {},
    ]
    for payload in not_real:
        assert park_override.owner_command(payload) is False, 'expected False for %r' % (payload,)


def test_unpark_refused_without_override():
    _temp_state()
    proj = tempfile.mkdtemp(prefix='park-override-proj-')
    state_dir = os.path.join(proj, '.claude', 'harness', 'state')
    os.makedirs(state_dir)
    parked_file = os.path.join(state_dir, 'parked')
    with open(parked_file, 'w', encoding='utf-8') as f:
        f.write('0 owner\n')

    run_calls = []
    type_calls = []
    sessions = [{'tmux': 'proj1', 'pane': '%1', 'project': proj, 'busy': False}]

    res = park_override.unpark_remote(
        sessions=sessions,
        now=1000,
        type_fn=lambda pane, text: type_calls.append((pane, text)),
        run=lambda cmd, **kw: run_calls.append((cmd, kw)),
    )
    assert res == {
        'refused': True,
        'reason': 'no owner override active: the owner types ! ./hx park-override 30',
        'unparked': [],
        'restore': {},
        'skipped': [],
    }
    assert os.path.exists(parked_file)
    assert run_calls == []
    assert type_calls == []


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
    remote = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'test_park_override_remote.py')
    if os.path.isfile(remote):
        proc = subprocess.run([sys.executable, remote])
        if proc.returncode != 0:
            failed += 1
    sys.exit(1 if failed else 0)
