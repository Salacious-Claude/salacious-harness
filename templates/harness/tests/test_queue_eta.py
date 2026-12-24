#!/usr/bin/env python3
"""Exercise queue_eta: ETA parsing, history trim per key, effective ETA sources and the HRRN pick."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import queue_eta  # noqa: E402


class QueueEtaTest(unittest.TestCase):
    def test_parse_eta_units_and_rejects(self):
        self.assertEqual(queue_eta.parse_eta('90s'), 90)
        self.assertEqual(queue_eta.parse_eta('5m'), 300)
        self.assertEqual(queue_eta.parse_eta('2h'), 7200)
        self.assertEqual(queue_eta.parse_eta('7'), 420)
        self.assertEqual(queue_eta.parse_eta(' 3M '), 180)
        for bad in ('', 'abc', '5x', '5 minutes', '-5m', 'm', '1.2.3h', None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                queue_eta.parse_eta(bad)
        for zero in ('0', '0s', '0m', '0h', '0.0'):
            with self.assertRaises(ValueError, msg=repr(zero)):
                queue_eta.parse_eta(zero)

    def test_history_keeps_last_20_per_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'cpu'
            self.assertEqual(queue_eta.history_seconds(directory, '/p/a', ['make', 'test']), [])
            for n in range(3):
                queue_eta.append_history(directory, '/p/b', 'pytest -q', 1000 + n, 500.0 + n)
            for n in range(25):
                queue_eta.append_history(directory, '/p/a', ['make', 'test'], n, 1000.0 + n)
            self.assertEqual(queue_eta.history_seconds(directory, '/p/a', ['make', 'test']), list(range(5, 25)))
            self.assertEqual(queue_eta.history_seconds(directory, '/p/b', 'pytest -q'), [1000, 1001, 1002])
            self.assertEqual(queue_eta.history_seconds(directory, '/p/b', ['make', 'test']), [])
            path = directory / 'history.jsonl'
            lines = path.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 23)
            with path.open('a', encoding='utf-8') as handle:
                handle.write('not json\n')
            self.assertEqual(queue_eta.history_seconds(directory, '/p/b', 'pytest -q'), [1000, 1001, 1002])

    def test_effective_eta_sources(self):
        self.assertEqual(queue_eta.effective_eta(600, [100, 300, 200], 900), (600, 'max'))
        self.assertEqual(queue_eta.effective_eta(60, [100, 300, 200], 900), (200, 'max'))
        self.assertEqual(queue_eta.effective_eta(120, [], 900), (120, 'declared'))
        self.assertEqual(queue_eta.effective_eta(None, [100, 300, 200], 900), (200, 'history'))
        self.assertEqual(queue_eta.effective_eta(None, [], 900), (900, 'default'))

    def test_pick_short_job_passes_long_and_tie_is_fifo(self):
        now = 10_000.0
        long_job = {'id': 'long', 't': now - 120, 'eta_s': 3 * 3600}
        short_job = {'id': 'short', 't': now - 60, 'eta_s': 120}
        self.assertGreater(queue_eta.score(60, 120), queue_eta.score(120, 3 * 3600))
        self.assertIs(queue_eta.pick([long_job, short_job], now, 3600, 900), short_job)
        first = {'id': 'a', 't': now - 100, 'eta_s': 300}
        second = {'id': 'b', 't': now - 100, 'eta_s': 300}
        self.assertIs(queue_eta.pick([first, second], now, 3600, 900), first)
        self.assertIsNone(queue_eta.pick([], now, 3600, 900))
        rows = queue_eta.annotate([long_job, short_job], now, 3600, 900)
        self.assertEqual([row['next'] for row in rows], [False, True])
        self.assertEqual(rows[1]['why'], 'highest score')
        self.assertNotIn('wait_s', long_job)

    def test_pick_skip_cap_and_legacy_ticket(self):
        now = 50_000.0
        old_a = {'id': 'a', 't': now - 5000, 'eta_s': 10 * 3600, 'skipped': 3, 'skipped_at': now - 4000}
        old_b = {'id': 'b', 't': now - 4900, 'eta_s': 10 * 3600, 'skipped': 2, 'skipped_at': now - 3900}
        fresh = {'id': 'c', 't': now - 600, 'eta_s': 60, 'skipped': 0, 'skipped_at': None}
        self.assertGreater(queue_eta.score(600, 60), queue_eta.score(5000, 10 * 3600))
        self.assertIs(queue_eta.pick([old_b, fresh], now, 3600, 900), old_b)
        self.assertIs(queue_eta.pick([old_a, old_b, fresh], now, 3600, 900), old_a)
        self.assertIs(queue_eta.pick([old_a, old_b, fresh], now, 5000, 900), fresh)

        legacy_head = {'id': 'old', 't': now - 10}
        self.assertIs(queue_eta.pick([legacy_head, fresh], now, 3600, 900), legacy_head)
        legacy_tail = {'id': 'old2', 't': now - 99_999}
        long_job = {'id': 'long', 't': now - 10, 'eta_s': 10 * 3600}
        self.assertIs(queue_eta.pick([long_job, legacy_tail], now, 3600, 900), long_job)
        legacy_tail['skipped_at'] = now - 99_000
        self.assertIs(queue_eta.pick([long_job, legacy_tail], now, 3600, 900), long_job)
        rows = queue_eta.annotate([long_job, legacy_tail], now, 3600, 900)
        self.assertEqual([row['next'] for row in rows], [True, False])

        queue = [{'id': 'x', 't': 1.0, 'eta_s': 100}, {'id': 'y', 't': 2.0}, {'id': 'z', 't': 3.0, 'eta_s': 5}]
        queue_eta.mark_skipped(queue, queue[2], now)
        self.assertEqual([(q['skipped'], q['skipped_at']) for q in queue[:2]], [(1, now), (1, now)])
        self.assertNotIn('skipped', queue[2])
        queue_eta.mark_skipped(queue, queue[2], now + 5)
        self.assertEqual((queue[0]['skipped'], queue[0]['skipped_at']), (2, now))


if __name__ == '__main__':
    unittest.main()
