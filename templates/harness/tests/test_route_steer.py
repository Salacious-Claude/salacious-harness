#!/usr/bin/env python3
"""Tests for route_steer.py (per-run steer queue). Plain script, no pytest.
Run: python3 templates/harness/tests/test_route_steer.py"""
import json
import os
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import route_steer  # noqa: E402


def _make_run(state, name='r1'):
    run_dir = os.path.join(state, 'runs', name)
    os.makedirs(run_dir)
    return run_dir


def _queue_bytes(run_dir):
    with open(os.path.join(run_dir, 'steer.jsonl'), 'rb') as fh:
        return fh.read()


def _write_report(run_dir, obj):
    with open(os.path.join(run_dir, 'report.json'), 'w', encoding='utf-8') as fh:
        json.dump(obj, fh)


def test_sixth_entry_refused_queue_unchanged():
    with tempfile.TemporaryDirectory(prefix='hx-test-steer-') as state:
        run_dir = _make_run(state)
        notes = ['note 0', 'note\u2028with\u0085seps', 'note 2', 'note 3', 'note 4']
        for text in notes:
            ok, msg = route_steer.add(run_dir, text)
            assert ok is True and isinstance(msg, str) and msg, (ok, msg)
        before = _queue_bytes(run_dir)
        ok, reason = route_steer.add(run_dir, 'note 5')
        assert ok is False and isinstance(reason, str) and reason, (ok, reason)
        assert _queue_bytes(run_dir) == before
        lines = [ln for ln in before.decode('utf-8').split('\n') if ln]
        assert [json.loads(ln)['text'] for ln in lines] == notes
        assert os.listdir(run_dir) == ['steer.jsonl']


def test_take_empties_pending_in_order():
    with tempfile.TemporaryDirectory(prefix='hx-test-steer-') as state:
        run_dir = _make_run(state)
        assert route_steer.take(run_dir) == []
        assert route_steer.take(os.path.join(state, 'runs', 'missing')) == []
        notes = ['first', 'second\u2028and\u0085keep', 'third']
        for text in notes:
            ok, msg = route_steer.add(run_dir, text)
            assert ok is True, msg
        assert route_steer.take(run_dir) == notes
        assert route_steer.take(run_dir) == []


def test_clear_removes_queue():
    with tempfile.TemporaryDirectory(prefix='hx-test-steer-') as state:
        run_dir = _make_run(state)
        route_steer.clear(run_dir)
        route_steer.clear(os.path.join(state, 'runs', 'missing'))
        for text in ('one', 'two', 'three'):
            ok, msg = route_steer.add(run_dir, text)
            assert ok is True, msg
        route_steer.clear(run_dir)
        assert route_steer.take(run_dir) == []
        for i in range(5):
            ok, msg = route_steer.add(run_dir, 'again %d' % i)
            assert ok is True, msg
        ok, _ = route_steer.add(run_dir, 'sixth')
        assert ok is False


def test_add_refused_for_final_or_missing_run():
    with tempfile.TemporaryDirectory(prefix='hx-test-steer-') as state:
        missing = os.path.join(state, 'runs', 'missing')
        ok, reason = route_steer.add(missing, 'hello')
        assert ok is False and isinstance(reason, str) and reason
        assert not os.path.exists(missing)

        run_dir = _make_run(state)
        ok, msg = route_steer.add(run_dir, 'no report yet')
        assert ok is True, msg
        assert route_steer.take(run_dir) == ['no report yet']

        _write_report(run_dir, {'status': 'done'})
        ok, reason = route_steer.add(run_dir, 'final run')
        assert ok is False and isinstance(reason, str) and reason
        assert not os.path.exists(os.path.join(run_dir, 'steer.jsonl'))

        _write_report(run_dir, {'status': 'done', 'partial': False})
        ok, reason = route_steer.add(run_dir, 'partial false')
        assert ok is False and isinstance(reason, str) and reason
        assert not os.path.exists(os.path.join(run_dir, 'steer.jsonl'))

        _write_report(run_dir, {'status': 'running', 'partial': True})
        ok, msg = route_steer.add(run_dir, 'partial true')
        assert ok is True, msg
        assert route_steer.take(run_dir) == ['partial true']


def test_cli_exit_codes():
    with tempfile.TemporaryDirectory(prefix='hx-test-steer-') as state:
        run_dir = _make_run(state, 'r1')
        final_dir = _make_run(state, 'r_final')
        _write_report(final_dir, {'status': 'done'})

        for i in range(5):
            code, msg = route_steer.cli(state, ['r1', 'steer %d' % i])
            assert code == 0 and isinstance(msg, str) and msg, (code, msg)
        before = _queue_bytes(run_dir)
        code, msg = route_steer.cli(state, ['r1', 'steer 5'])
        assert code == 2 and isinstance(msg, str) and msg, (code, msg)
        assert _queue_bytes(run_dir) == before

        code, msg = route_steer.cli(state, ['missing', 'hello'])
        assert code == 2 and isinstance(msg, str) and msg, (code, msg)

        code, msg = route_steer.cli(state, ['r_final', 'hello'])
        assert code == 2 and isinstance(msg, str) and msg, (code, msg)
        assert not os.path.exists(os.path.join(final_dir, 'steer.jsonl'))

        for bad in ([], ['r1'], ['', 'hi'], ['r1', ''], ['r1', '   '],
                    ['r1', 'extra', 'arg'], ['../r1', 'hi'], None):
            code, msg = route_steer.cli(state, bad)
            assert code == 2 and isinstance(msg, str) and msg, (bad, code, msg)

        assert route_steer.take(run_dir) == ['steer %d' % i for i in range(5)]


TESTS = [
    test_sixth_entry_refused_queue_unchanged,
    test_take_empties_pending_in_order,
    test_clear_removes_queue,
    test_add_refused_for_final_or_missing_run,
    test_cli_exit_codes,
]


if __name__ == '__main__':
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print('PASS', fn.__name__)
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (fn.__name__, type(err).__name__, err))
    print('route_steer tests: %d passed, %d failed' % (len(TESTS) - failed, failed))
    sys.exit(1 if failed else 0)
