"""Tests for week_notice.py: synthetic jsonl in a temporary directory and a fake guard."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import week_notice  # noqa: E402

NOW = 1_800_000_000.0
H = 3600.0


def _reading(used, ts, provider='gemini'):
    return {'provider': provider, 'used': used, 'asof': ts - 60, 'ts': ts}


def _write_jsonl(path, records):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as out:
        for rec in records:
            out.write((rec if isinstance(rec, str) else json.dumps(rec)) + '\n')


def _attempt(model, fresh, out=0, cached=0, ts=NOW - H, **extra):
    rec = {'event': 'attempt', 'run': 'r1', 'slice': 's1', 'attempt': 1, 'ts': ts, 'status': 'pass',
           'writer_model': model, 'tokens': {'fresh': fresh, 'cached': cached, 'out': out}}
    rec.update(extra)
    return rec


class FakeGuard:
    def __init__(self, root, used, config=None):
        self.root = root
        self.directory = os.path.join(root, '.claude', 'harness', 'state', 'spend')
        self.config = {'week_percent': 90} if config is None else config
        self.used = used

    def gemini_week(self):
        return None if self.used is None else {'used': self.used, 'asof': NOW - 60}


class WeekNoticeTest(unittest.TestCase):
    def test_forecast_linear_eta(self):
        readings = [_reading(0, NOW - 30 * H),        # outside the 24 h window
                    _reading(70, NOW - 2 * H), _reading(75, NOW - H), _reading(80, NOW),
                    _reading(5, NOW - H / 2, provider='codex')]
        fc = week_notice.forecast(readings, NOW)
        self.assertIsNotNone(fc)
        self.assertAlmostEqual(fc['rate_per_h'], 5.0)
        self.assertAlmostEqual(fc['eta_line'], NOW + 2 * H, places=3)
        self.assertAlmostEqual(fc['eta_100'], NOW + 4 * H, places=3)
        fc = week_notice.forecast([_reading(88, NOW - H), _reading(92, NOW)], NOW, line=90)
        self.assertAlmostEqual(fc['rate_per_h'], 4.0)
        self.assertIsNone(fc['eta_line'])
        self.assertAlmostEqual(fc['eta_100'], NOW + 2 * H, places=3)

    def test_reset_drop_ignored(self):
        readings = [_reading(85, NOW - 3 * H), _reading(95, NOW - 2 * H),
                    _reading(10, NOW - H), _reading(20, NOW)]
        fc = week_notice.forecast(readings, NOW)
        self.assertAlmostEqual(fc['rate_per_h'], 10.0)
        self.assertAlmostEqual(fc['eta_line'], NOW + 7 * H, places=3)
        self.assertAlmostEqual(fc['eta_100'], NOW + 8 * H, places=3)
        # only one reading after the drop: no forecast
        self.assertIsNone(week_notice.forecast(
            [_reading(50, NOW - 3 * H), _reading(60, NOW - 2 * H), _reading(5, NOW)], NOW))

    def test_too_few_readings_no_forecast(self):
        self.assertIsNone(week_notice.forecast([], NOW))
        self.assertIsNone(week_notice.forecast([_reading(80, NOW)], NOW))
        self.assertIsNone(week_notice.forecast([_reading(80, NOW - 30 * 60), _reading(85, NOW)], NOW))
        self.assertIsNone(week_notice.forecast([_reading(50, NOW - 2 * H), _reading(50, NOW)], NOW))
        self.assertIsNone(week_notice.forecast(
            [_reading(50, NOW - 30 * H), _reading(60, NOW)], NOW))   # one reading outside the window

    def test_neon_share_of_worker_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'route_log.jsonl')
            self.assertEqual(week_notice.neon_share(path, NOW), 0.0)
            _write_jsonl(path, [])
            self.assertEqual(week_notice.neon_share(path, NOW), 0.0)
            _write_jsonl(path, [
                _attempt('neon', 300, out=50, cached=500),           # 300 + 50 + 50 = 400
                _attempt('sol', 600),                                # 600
                _attempt('neon', 5000, role='judge'),                # not a worker
                dict(_attempt('neon', 7000), event='done'),          # not an attempt
                _attempt('neon', 9000, ts=NOW - 8 * 86400),          # older than 7 days
                'not json {',
                '[1, 2]',
            ])
            self.assertAlmostEqual(week_notice.neon_share(path, NOW), 0.4)

    def test_notice_only_between_percent_and_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = FakeGuard(tmp, 85)
            _write_jsonl(os.path.join(guard.directory, 'week_readings.jsonl'),
                         [_reading(75, NOW - 2 * H), _reading(80, NOW - H), _reading(85, NOW)])
            _write_jsonl(os.path.join(tmp, '.claude', 'harness', 'state', 'route', 'route_log.jsonl'),
                         [_attempt('neon', 100), _attempt('sol', 300)])
            n = week_notice.notice(guard, now=NOW)
            self.assertEqual(set(n), {'used', 'line', 'forecast', 'neon_share'})
            self.assertEqual(n['used'], 85)
            self.assertEqual(n['line'], 90)
            self.assertAlmostEqual(n['forecast']['rate_per_h'], 5.0)
            self.assertAlmostEqual(n['forecast']['eta_line'], NOW + H, places=3)
            self.assertAlmostEqual(n['neon_share'], 0.25)
            self.assertIsNone(week_notice.notice(FakeGuard(tmp, 75), now=NOW))
            self.assertIsNone(week_notice.notice(FakeGuard(tmp, 95), now=NOW))
            self.assertIsNone(week_notice.notice(FakeGuard(tmp, None), now=NOW))
            # cfg overrides: notice percent and forecast window
            low = week_notice.notice(FakeGuard(tmp, 75), now=NOW, cfg={'gemini_notice_percent': 70})
            self.assertEqual(low['used'], 75)
            _write_jsonl(os.path.join(guard.directory, 'week_readings.jsonl'),
                         [_reading(60, NOW - 30 * H), _reading(64, NOW - 26 * H)])
            self.assertIsNone(week_notice.notice(guard, now=NOW)['forecast'])
            wide = week_notice.notice(guard, now=NOW, cfg={'gemini_notice_window_h': 48})
            self.assertAlmostEqual(wide['forecast']['rate_per_h'], 1.0)
            # the line is the guard's week_percent
            high = week_notice.notice(FakeGuard(tmp, 93, config={'week_percent': 95}), now=NOW)
            self.assertEqual(high['line'], 95)


if __name__ == '__main__':
    unittest.main()
