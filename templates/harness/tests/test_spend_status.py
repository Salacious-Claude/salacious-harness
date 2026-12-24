#!/usr/bin/env python3
"""Tests for Gemini weekly output in harness.cmd_spend(['status']).

Run: python3 templates/harness/tests/test_spend_status.py
"""
import contextlib
import io
import os
import sys
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HARNESS)
import harness  # noqa: E402
import spend_guard  # noqa: E402


def _base_status(**extra):
    res = {
        'status': 'ok',
        'reason': 'below spend thresholds',
        'latch': {},
        'scan_age': 1.5,
        'watcher': True,
        'thresholds': {
            'claude': {'120': [1000000, 1600000]},
            'codex': {'120': [450000, 700000]},
            'week_percent': 90,
        },
        'numbers': {'claude_120': 0, 'codex_120': 0},
    }
    res.update(extra)
    return res


def _run_status(status_result, summary=False):
    fake_guard = mock.MagicMock()
    fake_guard.tripped.return_value = False
    out = io.StringIO()
    with mock.patch.object(spend_guard, '_guard', return_value=fake_guard), \
            mock.patch.object(spend_guard, 'status', return_value=status_result), \
            mock.patch.object(spend_guard, 'waste_line', return_value='waste: 0'), \
            contextlib.redirect_stdout(out):
        rc = harness.cmd_spend(['status'], summary=summary)
    return rc, out.getvalue().splitlines()


def test_spend_status_prints_gemini_week():
    normal = _base_status(gemini_week={'used': 53.0, 'asof': 1000.0, 'high': False})
    rc, lines = _run_status(normal)
    assert rc == 0, (rc, lines)
    assert len(lines) == 4, lines
    assert lines[2] == 'gemini/week=53% (line 90%)', lines

    rc, lines = _run_status(normal, summary=True)
    assert rc == 0, (rc, lines)
    assert len(lines) == 3, lines
    assert lines[2] == 'spend: gemini/week=53% (line 90%)', lines

    high = _base_status(gemini_week={'used': 95.0, 'asof': 1000.0, 'high': True})
    rc, lines = _run_status(high)
    assert rc == 0, (rc, lines)
    assert len(lines) == 4, lines
    assert lines[2] == 'gemini/week=95% (line 90%); Neon writes paused', lines

    rc, lines = _run_status(high, summary=True)
    assert rc == 0, (rc, lines)
    assert len(lines) == 3, lines
    assert lines[2] == 'spend: gemini/week=95% (line 90%); Neon writes paused', lines


def test_spend_status_prints_no_reading():
    none_status = _base_status(gemini_week=None)
    rc, lines = _run_status(none_status)
    assert rc == 0, (rc, lines)
    assert len(lines) == 4, lines
    assert lines[2] == 'gemini/week=no reading', lines

    rc, lines = _run_status(none_status, summary=True)
    assert rc == 0, (rc, lines)
    assert len(lines) == 3, lines
    assert lines[2] == 'spend: gemini/week=no reading', lines

    older_status = _base_status()
    assert 'gemini_week' not in older_status
    rc, lines = _run_status(older_status)
    assert rc == 0, (rc, lines)
    assert len(lines) == 4, lines
    assert lines[2] == 'gemini/week=no reading', lines

    rc, lines = _run_status(older_status, summary=True)
    assert rc == 0, (rc, lines)
    assert len(lines) == 3, lines
    assert lines[2] == 'spend: gemini/week=no reading', lines


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('spend status tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
