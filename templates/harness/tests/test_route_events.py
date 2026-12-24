#!/usr/bin/env python3
"""Tests for route_events.py (F3 per-run event stream).
Run: python3 templates/harness/tests/test_route_events.py"""
import json
import os
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import route_events  # noqa: E402


def lines_of(run_dir):
    with open(os.path.join(run_dir, 'events.jsonl'), encoding='utf-8') as fh:
        return [json.loads(line) for line in fh.read().splitlines() if line.strip()]


def test_emit_writes_typed_record_with_seq():
    d = tempfile.mkdtemp()
    es = route_events.EventStream(d, 'run-1')
    assert es.emit('start', slice='s1')
    assert es.emit('attempt', slice='s1', attempt=1)
    recs = lines_of(d)
    assert len(recs) == 2, recs
    assert [r['type'] for r in recs] == ['start', 'attempt'], recs
    assert [r['run'] for r in recs] == ['run-1', 'run-1'], recs
    assert [r['seq'] for r in recs] == [1, 2], recs
    assert recs[1]['attempt'] == 1 and recs[0]['slice'] == 's1', recs
    assert all('ts' in r for r in recs), recs
    # a new stream on the same dir continues the seq
    assert route_events.EventStream(d, 'run-1').emit('done')
    assert lines_of(d)[-1]['seq'] == 3


def test_unknown_type_rejected_without_raise():
    d = tempfile.mkdtemp()
    es = route_events.EventStream(d, 'run-1')
    assert not es.emit('bogus', x=1)
    assert not os.path.exists(os.path.join(d, 'events.jsonl'))
    assert es.emit('diag')
    assert lines_of(d)[0]['seq'] == 1


def test_strings_truncated_to_500():
    d = tempfile.mkdtemp()
    es = route_events.EventStream(d, 'run-1')
    assert es.emit('error', msg='x' * 900, short='ok')
    rec = lines_of(d)[0]
    assert rec['msg'] == 'x' * 500, len(rec['msg'])
    assert rec['short'] == 'ok'


def test_write_error_never_raises():
    d = os.path.join(tempfile.mkdtemp(), 'missing', 'run')
    es = route_events.EventStream(d, 'run-1')
    result = es.emit('start')
    assert not result
    assert not os.path.exists(d)


def test_read_after_seq_skips_bad_lines():
    d = tempfile.mkdtemp()
    es = route_events.EventStream(d, 'run-1')
    assert es.emit('start')
    assert es.emit('test')
    with open(os.path.join(d, 'events.jsonl'), 'a', encoding='utf-8') as fh:
        fh.write('not json {\n\n[1, 2]\n{"seq": "x"}\n')
    assert es.emit('judge')
    assert es.emit('done')
    got = route_events.read(d, after_seq=2)
    assert [r['seq'] for r in got] == [3, 4], got
    assert [r['type'] for r in got] == ['judge', 'done'], got
    assert [r['seq'] for r in route_events.read(d)] == [1, 2, 3, 4]
    assert [r['seq'] for r in route_events.read(d, after_seq=0, limit=1)] == [1]
    assert route_events.read(os.path.join(d, 'nope')) == []


TESTS = [test_emit_writes_typed_record_with_seq, test_unknown_type_rejected_without_raise,
         test_strings_truncated_to_500, test_write_error_never_raises,
         test_read_after_seq_skips_bad_lines]


if __name__ == '__main__':
    failed = 0
    for t in TESTS:
        try:
            t()
            print('PASS', t.__name__)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print('FAIL', t.__name__, type(exc).__name__, exc)
    print('%d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    sys.exit(1 if failed else 0)
