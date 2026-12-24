#!/usr/bin/env python3
"""Tests for the hard allowance stop in spend_guard (week_stop_percent / session_stop_percent).

Run: python3 templates/harness/tests/test_spend_stop.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HARNESS)
import spend_guard  # noqa: E402

PARK = 'checkpoint and park until the reset'


class Fixture:
    def __init__(self, **cfg):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / 'project'
        logs = root / 'transcripts'
        logs.mkdir(parents=True)
        self.cache = root / 'quota_cache.json'
        self.now = [1800000000.0]
        config = {'usage_cache': str(self.cache), 'gemini_plan_cache': False,
                  'alerts_dir': str(Path(self.tmp.name) / 'alerts'), 'alert_methods': [], **cfg}
        self.guard = spend_guard.Guard(root, transcripts=logs, config=config, clock=lambda: self.now[0])

    def reading(self, **values):
        """Write a reading one minute later than the last one."""
        self.now[0] += 60
        self.cache.write_text(json.dumps({'ts': self.now[0], **values}))

    def check(self):
        return self.guard.check('test')

    def close(self):
        self.tmp.cleanup()


def test_defaults():
    assert spend_guard.DEFAULTS['week_stop_percent'] == 98
    assert spend_guard.DEFAULTS['session_stop_percent'] == 98
    assert spend_guard.DEFAULTS['week_percent'] == 90


def test_week_979_warns_only():
    f = Fixture()
    try:
        f.reading(session_pct=10, week_all_pct=97.9, week_reset='Dec 18, 4am')
        result = f.check()
        assert result['status'] == 'warn', result
        assert spend_guard.WEEK_WARNING in result['reason'], result
        assert PARK not in result['reason'], result
        assert not f.guard.tripped() and not f.guard.latch.exists()
    finally:
        f.close()


def test_week_98_trips():
    f = Fixture()
    try:
        f.reading(session_pct=10, week_all_pct=98, week_reset='Dec 18, 4am')
        result = f.check()
        assert result['status'] == 'trip', result
        assert f.guard.tripped() and f.guard.latch.exists()
        reason = json.loads(f.guard.latch.read_text())['reason']
        assert reason == result['reason']
        assert 'week allowance' in reason and '98%' in reason, reason
        assert 'Dec 18, 4am' in reason and PARK in reason, reason
        assert 'session' not in reason, reason
        # The same trip state as any other trip: later checks report the latch.
        assert f.check()['status'] == 'trip'
    finally:
        f.close()


def test_session_98_trips():
    f = Fixture()
    try:
        f.reading(session_pct=98, session_reset='9pm', week_all_pct=50)
        result = f.check()
        assert result['status'] == 'trip', result
        assert f.guard.tripped()
        assert '5h session allowance' in result['reason'], result
        assert '98%' in result['reason'] and '9pm' in result['reason'] and PARK in result['reason'], result
    finally:
        f.close()


def test_usage2_shape_and_unknown_reset():
    f = Fixture()
    try:
        f.reading(five_hour={'utilization': 99.5}, seven_day={'utilization': 40})
        result = f.check()
        assert result['status'] == 'trip', result
        assert '5h session allowance at 99.5%' in result['reason'], result
        assert 'resets' not in result['reason'] and PARK in result['reason'], result
    finally:
        f.close()


def test_trip_alerts_owner():
    f = Fixture()
    try:
        f.reading(session_pct=10, week_all_pct=98)
        result = f.check()
        with mock.patch.object(spend_guard, 'send_alert') as sent:
            spend_guard.alert(f.guard, result)
        assert sent.call_count == 1
        message = sent.call_args[0][1]
        assert message.startswith('SPEND TRIP: ') and PARK in message, message
    finally:
        f.close()


def test_later_reading_under_98_clears():
    f = Fixture()
    try:
        f.reading(session_pct=98, session_reset='9pm', week_all_pct=50)
        assert f.check()['status'] == 'trip'
        # The reading that tripped does not clear it, however often it is looked at.
        f.now[0] += 30
        assert f.guard.tripped()
        # A fresher reading still at the stop level keeps the trip.
        f.reading(session_pct=99, week_all_pct=50)
        assert f.guard.tripped() and f.check()['status'] == 'trip'
        # New 5h window: a fresher reading under 98 clears it, with no owner release.
        f.reading(session_pct=2, session_reset='2am', week_all_pct=50)
        assert not f.guard.tripped()
        assert not f.guard.latch.exists()
        assert f.check()['status'] == 'ok'
        history = (f.guard.directory / 'history.jsonl').read_text()
        assert 'allowance reset' in history
    finally:
        f.close()


def test_week_trip_clears_on_new_week():
    f = Fixture()
    try:
        f.reading(session_pct=10, week_all_pct=100)
        assert f.check()['status'] == 'trip'
        f.reading(session_pct=10, week_all_pct=97.9)
        result = f.check()
        assert result['status'] == 'warn', result
        assert not f.guard.tripped()
    finally:
        f.close()


def test_other_trip_needs_owner_release():
    f = Fixture()
    try:
        f.guard.trip('manual trip', {}, 'test')
        f.reading(session_pct=1, week_all_pct=1)
        assert f.guard.tripped()
        assert f.check()['status'] == 'trip'
        f.guard.resume('owner')
        assert not f.guard.tripped()
    finally:
        f.close()


def test_config_override_99():
    f = Fixture(week_stop_percent=99, session_stop_percent=99)
    try:
        f.reading(session_pct=98, week_all_pct=98)
        result = f.check()
        assert result['status'] == 'warn', result
        assert not f.guard.tripped()
        f.reading(session_pct=98, week_all_pct=99)
        result = f.check()
        assert result['status'] == 'trip', result
        assert 'week allowance at 99% (stop level 99%)' in result['reason'], result
        # Clears under the configured level, not under 98.
        f.reading(session_pct=98, week_all_pct=98.5)
        assert not f.guard.tripped()
    finally:
        f.close()


def test_allowance_stop_alerts_once_per_machine():
    with tempfile.TemporaryDirectory() as alerts, mock.patch.object(spend_guard, 'send_alert') as sent:
        a, b = Fixture(alerts_dir=alerts), Fixture(alerts_dir=alerts)
        try:
            for f, reset in ((a, '1:50pm · 3h 57m of 5h'), (b, '1:50pm · 3h 58m of 5h'), (a, '1:50pm')):
                f.guard.latch.unlink(missing_ok=True)
                f.reading(session_pct=98, week_all_pct=10, session_reset=reset)
                spend_guard.alert(f.guard, f.check())
            assert sent.call_count == 1, sent.call_args_list
            b.guard.latch.unlink()
            b.reading(session_pct=98, week_all_pct=10, session_reset='6:50pm')
            spend_guard.alert(b.guard, b.check())
            assert sent.call_count == 2, sent.call_args_list
        finally:
            a.close()
            b.close()


if __name__ == '__main__':
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith('test_') and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
        else:
            print('ok   %s' % name)
    print('%d tests, %d failed' % (len(tests), failed))
    sys.exit(1 if failed else 0)
