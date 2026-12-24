#!/usr/bin/env python3
"""Tests for agent_watch route run helpers. Run: python3 templates/harness/tests/test_agent_watch.py"""
import os
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agent_watch  # noqa: E402


def fresh_root():
    agent_watch.ROOT = tempfile.mkdtemp()
    return agent_watch.ROOT


def runs_dir(root):
    return os.path.join(root, '.claude', 'harness', 'state', 'route', 'runs')


FULL = {
    'request': '\n\n  Show route run work in the worker feed.\nSecond line\nThird line\n',
    'status': 'done',
    'applied': True,
    'slices': [{'slice_id': 's1', 'author': 'sonnet', 'attempts': 1, 'review': 'pass', 'status': 'done'}],
    'report': {'calls': [
        {'agent': 'router', 'model': 'haiku'},
        {'agent': 'planner', 'model': 'fable'},
        {'agent': 'brief_check', 'model': 'flash_lite'},
        {'agent': 'worker', 'model': 'sonnet'},
        {'agent': 'judge', 'model': 'neon'},
        {'agent': 'conductor', 'model': 'opus'},
    ]},
}


def test_route_runs_missing_dir():
    fresh_root()
    assert agent_watch.route_runs() == []


def test_route_runs_sorted_oldest_first():
    root = fresh_root()
    base = runs_dir(root)
    a, b = '20261121-031847-2372834', '20261121-041000-2372999'
    for name, t in ((b, 2000000000), (a, 1900000000)):
        os.makedirs(os.path.join(base, name))
        os.utime(os.path.join(base, name), (t, t))
    with open(os.path.join(base, 'stray.txt'), 'w') as f:
        f.write('x')
    got = agent_watch.route_runs()
    assert got == [(1900000000, os.path.join(base, a), 'route run ' + a),
                   (2000000000, os.path.join(base, b), 'route run ' + b)], got


def test_route_summary_full():
    fresh_root()
    lines = agent_watch.route_summary(FULL)
    assert lines == [
        'task: Show route run work in the worker feed.',
        's1: worker sonnet, 1 attempt(s), review pass, done',
        'models: router haiku · planner fable · brief_check flash_lite · worker sonnet · judge neon · conductor opus',
        'result: done, applied',
    ], lines
    assert not any('\x1b' in l for l in lines)


def test_route_summary_never_raises():
    for bad in ({}, {'slices': 'x', 'report': 5}, 5, None, 'x', [1]):
        lines = agent_watch.route_summary(bad)
        assert lines[0].startswith('task:')
        assert any(l.startswith('models:') for l in lines)
        assert lines[-1].startswith('result:') and lines[-1].endswith(', not applied'), lines
    assert agent_watch.route_summary({})[-1] == 'result: ?, not applied'


def test_route_summary_skips_call_without_model():
    rep = {'report': {'calls': [{'agent': 'router'}, {'agent': 'worker', 'model': 'sonnet'}, 'x', {'model': 'm'}]}}
    models = [l for l in agent_watch.route_summary(rep) if l.startswith('models:')]
    assert models == ['models: worker sonnet'], models


def test_headers():
    h = agent_watch.fallback_header('do thing', '03:18:47')
    assert 'fallback' in h and 'do thing' in h
    assert agent_watch.route_header('route run X', '03:18:47') == '== worker: route run X  03:18:47'


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
    print('agent_watch: %d passed' % len(tests))


if __name__ == '__main__':
    main()
