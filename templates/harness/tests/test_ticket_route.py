#!/usr/bin/env python3
"""Run with python3 templates/harness/tests/test_ticket_route.py."""
import atexit
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

os.environ['HX_TICKETS_DIR'] = tempfile.mkdtemp()
STORE = Path(os.environ['HX_TICKETS_DIR'])
atexit.register(shutil.rmtree, STORE, ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ticket_cli  # noqa: E402
import ticket_route  # noqa: E402
import tickets  # noqa: E402


def test_decision_record_shape():
    current = STORE / 'current_ticket'
    tickets.set_current_ticket(str(current), 'T-0042')
    before = len(tickets.read_events())
    ticket_route.log_decision(
        'run-1',
        's1',
        'claude-opus-5-5',
        ['claude-sonnet-4-6', 'gemini-neon'],
        'edit tier 30-100 lines',
        str(current),
    )
    record, = tickets.read_events()[before:]
    assert record['type'] == 'route_decision'
    assert record['ticket'] == 'T-0042'
    assert record['project'] == str(current)
    data = record['data']
    assert data['run'] == 'run-1'
    assert data['run_id'] == 'run-1'
    assert data['slice'] == 's1'
    assert data['phase'] == 'pick'
    assert data['model'] == 'claude-opus-5-5'
    assert data['pick'] == 'claude-opus-5-5'
    assert data['alternatives'] == ['claude-sonnet-4-6', 'gemini-neon']
    assert data['reason'] == 'edit tier 30-100 lines'

    before = len(tickets.read_events())
    ticket_route.log_decision('run-1b', 's1', 'gemini-neon', [], 'no current ticket', 'demo-project')
    fallback_rec, = tickets.read_events()[before:]
    assert fallback_rec['ticket'] == ''


def test_outcome_joins_by_run_id():
    before = len(tickets.read_events())
    ticket_route.log_decision(
        'run-join',
        's2',
        'gemini-neon',
        ['claude-opus-5-5'],
        'fallback after opus',
        'proj-a',
    )
    ticket_route.log_outcome(
        'run-join',
        's2',
        'gemini-neon',
        'done',
        'approved',
        ['D-1'],
        'proj-a',
    )
    pick_rec, out_rec = tickets.read_events()[before:]
    assert pick_rec['type'] == 'route_decision'
    assert out_rec['type'] == 'route_decision'
    assert pick_rec['data']['phase'] == 'pick'
    assert out_rec['data']['phase'] == 'outcome'
    assert pick_rec['data']['run'] == out_rec['data']['run'] == 'run-join'
    assert pick_rec['data']['run_id'] == out_rec['data']['run_id'] == 'run-join'
    assert pick_rec['data']['slice'] == out_rec['data']['slice'] == 's2'
    assert out_rec['data']['model'] == 'gemini-neon'
    assert out_rec['data']['status'] == 'done'
    assert out_rec['data']['review'] == 'approved'
    assert out_rec['data']['defects'] == ['D-1']

    export_dir = STORE / 'export'
    assert ticket_cli.main(['export', '--jsonl', '--out', str(export_dir)]) == 0
    rows = [
        json.loads(line)
        for line in (export_dir / 'router.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    joined = [row for row in rows if row.get('run_id') == 'run-join']
    assert len(joined) == 1
    row = joined[0]
    assert row['pick'] == 'gemini-neon'
    assert row['reason'] == 'fallback after opus'
    assert row['inputs'] == {'slice': 's2', 'alternatives': ['claude-opus-5-5']}
    assert row['outcome'] is not None
    assert row['outcome']['run'] == 'run-join'
    assert row['outcome']['slice'] == 's2'
    assert row['outcome']['model'] == 'gemini-neon'
    assert row['outcome']['status'] == 'done'
    assert row['outcome']['review'] == 'approved'
    assert row['outcome']['defects'] == ['D-1']


def test_run_record_shape():
    before = len(tickets.read_events())
    ticket_route.log_run('run-3', 'done', 4, {'in': 1200, 'out': 400}, 18.5, 'proj-b')
    record, = tickets.read_events()[before:]
    assert record['type'] == 'route_run'
    assert record['ticket'] == ''
    assert record['project'] == 'proj-b'
    assert record['data'] == {
        'run': 'run-3',
        'status': 'done',
        'slices': 4,
        'tokens': {'in': 1200, 'out': 400},
        'wall_s': 18.5,
    }


def test_tickets_import_failure_does_not_raise():
    before = tickets.read_events()
    original = sys.modules.get('tickets')
    sys.modules['tickets'] = None
    try:
        ticket_route.log_decision('run-err', 's1', 'opus', ['neon'], 'reason', 'proj')
        ticket_route.log_outcome('run-err', 's1', 'opus', 'failed', 'rejected', 2, 'proj')
        ticket_route.log_run('run-err', 'failed', 1, 100, 1.2, 'proj')
    finally:
        if original is None:
            sys.modules.pop('tickets', None)
        else:
            sys.modules['tickets'] = original
    assert tickets.read_events() == before


def test_no_bodies_stored():
    long_reason = 'reason start ' + ('A' * 500) + ' END_REASON_BODY'
    long_review = 'rejected\n' + ('B' * 500) + ' END_REVIEW_BODY'
    long_defects = [
        {'id': 'D-9', 'body': ('C' * 500) + ' END_DEFECT_BODY'},
        'D-10 ' + ('D' * 500) + ' END_DEFECT_STR',
    ]
    before = len(tickets.read_events())
    ticket_route.log_decision('run-body', 's1', 'opus', ['neon'], long_reason, 'proj')
    ticket_route.log_outcome('run-body', 's1', 'opus', 'failed', long_review, long_defects, 'proj')
    ticket_route.log_outcome('run-body-cnt', 's1', 'opus', 'failed', 'rejected', 3, 'proj')
    pick_rec, out_rec, count_rec = tickets.read_events()[before:]

    raw = json.dumps([pick_rec, out_rec])
    assert 'END_REASON_BODY' not in raw
    assert 'END_REVIEW_BODY' not in raw
    assert 'END_DEFECT_BODY' not in raw
    assert 'END_DEFECT_STR' not in raw
    assert len(pick_rec['data']['reason']) < len(long_reason)
    assert out_rec['data']['review'] == 'rejected'
    assert out_rec['data']['defects'][0] == 'D-9'
    assert len(out_rec['data']['defects'][1]) < len(long_defects[1])
    assert count_rec['data']['defects'] == 3


TESTS = [
    test_decision_record_shape,
    test_outcome_joins_by_run_id,
    test_run_record_shape,
    test_tickets_import_failure_does_not_raise,
    test_no_bodies_stored,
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
