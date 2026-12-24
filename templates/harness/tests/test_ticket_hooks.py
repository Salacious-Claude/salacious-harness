#!/usr/bin/env python3
"""Run with python3 templates/harness/tests/test_ticket_hooks.py."""
import atexit
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import time

os.environ['HX_TICKETS_DIR'] = tempfile.mkdtemp()
STORE = Path(os.environ['HX_TICKETS_DIR'])
atexit.register(shutil.rmtree, STORE, ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ctx_guard  # noqa: E402
import tickets  # noqa: E402

PROJECT = str(STORE / 'project')
SESSION = 'ticket-hooks'


def test_owner_vs_harness_source():
    prompts = [
        ('Please review the change.', 'owner'),
        (ctx_guard.CONTINUE_PROMPT, 'harness'),
        ('ROUTE DONE: run r1 is complete', 'harness'),
        ('ROUTE PAUSED: run r2 waits for an answer', 'harness'),
        ('STALL: this session has been idle', 'harness'),
        ('<task-notification><task-id>r1</task-id></task-notification>', 'harness'),
        ('/compact', 'harness'),
    ]
    for prompt, source in prompts:
        before = len(tickets.read_events())
        ctx_guard.log_owner_message(PROJECT, SESSION, prompt)
        record, = tickets.read_events()[before:]
        assert record['type'] == 'owner_message'
        assert record['data'] == {'text': prompt, 'source': source}
        assert record['ticket'] == ''
        assert record['project'] == PROJECT
        assert record['session'] == SESSION


def test_subagent_skipped():
    before = tickets.read_events()
    ctx_guard.log_owner_message(PROJECT, SESSION, 'Subagent prompt', is_subagent=True)
    assert tickets.read_events() == before


def test_fallback_vs_decision_including_flat_response():
    cases = [
        ({'questions': [{'header': 'Fallback', 'question': 'Approve a fallback?'}]},
         {'answers': {'Other question': 'No', 'Approve a fallback?': 'Yes'}},
         'fallback_ask', {'header': 'Fallback', 'question': 'Approve a fallback?', 'answer': 'Yes'}),
        ({'questions': [{'header': 'Design', 'question': 'Which layout?'}]},
         {'answers': ['Grid']}, 'decision', {'header': 'Design', 'question': 'Which layout?', 'answer': 'Grid'}),
        ({}, {'header': 'Fallback', 'question': 'How long?', 'answer': 'Five minutes'},
         'fallback_ask', {'header': 'Fallback', 'question': 'How long?', 'answer': 'Five minutes'}),
        ({'header': 'Design', 'question': 'Which color?'}, 'Blue',
         'decision', {'header': 'Design', 'question': 'Which color?', 'answer': 'Blue'}),
    ]
    for tool_input, tool_response, etype, data in cases:
        before = len(tickets.read_events())
        ctx_guard.log_ask_event(PROJECT, SESSION, tool_input, tool_response)
        record, = tickets.read_events()[before:]
        assert record['type'] == etype
        assert record['data'] == data


def test_malformed_payload_and_import_failure_do_not_raise():
    for malformed in (None, 'plain text', [], {}):
        before = len(tickets.read_events())
        ctx_guard.log_ask_event(PROJECT, SESSION, malformed, malformed)
        decision, = tickets.read_events()[before:]
        answer = malformed if isinstance(malformed, str) else ''
        assert decision['type'] == 'decision'
        assert decision['data'] == {'header': '', 'question': '', 'answer': answer}

        ctx_guard.log_owner_message(PROJECT, SESSION, malformed)
        message, = tickets.read_events()[before + 1:]
        assert message['type'] == 'owner_message'
        assert message['data'] == {'text': malformed, 'source': 'owner'}

    before = tickets.read_events()
    original = sys.modules['tickets']
    sys.modules['tickets'] = None
    try:
        ctx_guard.log_owner_message(PROJECT, SESSION, 'Message during import failure')
        ctx_guard.log_ask_event(PROJECT, SESSION, {}, {})
    finally:
        sys.modules['tickets'] = original
    assert tickets.read_events() == before


def test_held_lock_spools_within_one_second():
    def interrupt_blocking_flock(signum, frame):
        raise TimeoutError('event blocked on flock')

    spool = STORE / 'spool'
    before = set(spool.glob('*.json'))
    data = {'text': 'Message while the log is locked', 'source': 'owner'}
    with (STORE / 'events.jsonl').open('a', encoding='utf-8') as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        previous_handler = signal.signal(signal.SIGALRM, interrupt_blocking_flock)
        try:
            signal.alarm(2)
            started = time.monotonic()
            assert tickets.event('owner_message', ticket='', data=data, session=SESSION, project=PROJECT) is False
            assert time.monotonic() - started < 1
            record, = set(spool.glob('*.json')) - before
            assert json.loads(record.read_text(encoding='utf-8'))['data'] == data
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous_handler)
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)


TESTS = [
    test_owner_vs_harness_source,
    test_subagent_skipped,
    test_fallback_vs_decision_including_flat_response,
    test_malformed_payload_and_import_failure_do_not_raise,
    test_held_lock_spools_within_one_second,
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
