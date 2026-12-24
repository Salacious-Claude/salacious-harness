"""Retry and missing-reading tests for quota_forecast_for in templates/console/backend.py.
Run: python3 tests/console/test_backend_quota_review.py"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

CONSOLE = Path(__file__).resolve().parents[2] / 'templates/console'
sys.path.insert(0, str(CONSOLE))

import quota_autooff  # noqa: E402
import quota_forecast  # noqa: E402

spec = importlib.util.spec_from_file_location('backend', CONSOLE / 'backend.py')
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
HOUR = 3600
DAY = 24 * HOUR


def sample_fields():
    """The Claude and Codex fields of a 'limits' reply, each with a fresh reading."""
    return dict(
        claude=dict(as_of=NOW - 60, plan='Max', windows=[
            dict(name='Current session', used_percent=11, resets='', resets_at=NOW + HOUR),
            dict(name='This week', used_percent=22, resets='', resets_at=NOW + DAY)]),
        codex=dict(as_of='2027-01-15T07:59:30Z',
                   primary=dict(used_percent=44, window_minutes=300, resets_at=NOW + 2 * HOUR),
                   secondary=dict(used_percent=55, window_minutes=10080, resets_at=NOW + 3 * DAY)),
        gemini=None, gemini_plan=None, colab=dict(available=False))


class QuotaForecastReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / 'quota'
        env = mock.patch.dict(os.environ, HARNESS_QUOTA_DIR=str(self.state),
                              HARNESS_PROVIDERS_FILE=str(Path(temp.name) / 'providers-off.json'))
        env.start()
        self.addCleanup(env.stop)
        backend._QUOTA_FC_LAST_RUN = None
        backend._QUOTA_FC_LAST = {}

    def test_step_raises_returns_empty_and_cache_unchanged(self):
        with mock.patch.object(quota_forecast, 'evaluate', wraps=quota_forecast.evaluate) as evaluate:
            with mock.patch.object(quota_autooff, 'step', side_effect=RuntimeError('boom')) as step:
                self.assertEqual(backend.quota_forecast_for(sample_fields(), NOW), {})
            step.assert_called_once()
            self.assertEqual(evaluate.call_count, 1)
            self.assertIsNone(backend._QUOTA_FC_LAST_RUN)
            self.assertEqual(backend._QUOTA_FC_LAST, {})
            # Same now: the failed call was not throttled, so evaluate runs again.
            got = backend.quota_forecast_for(sample_fields(), NOW)
            self.assertEqual(evaluate.call_count, 2)
        self.assertEqual({key: row['pct'] for key, row in got.items()},
                         {**dict.fromkeys(quota_forecast.KEYS), 'claude5h': 11, 'claudewk': 22,
                          'codex5h': 44, 'codexwk': 55})
        # A filled cache also survives a failing step.
        self.assertEqual(backend._QUOTA_FC_LAST_RUN, NOW)
        with mock.patch.object(quota_autooff, 'step', side_effect=RuntimeError('boom')) as step:
            self.assertEqual(backend.quota_forecast_for(sample_fields(), NOW + 60), {})
        step.assert_called_once()
        self.assertEqual(backend._QUOTA_FC_LAST_RUN, NOW)
        self.assertIs(backend._QUOTA_FC_LAST, got)

    def test_codex_missing_used_percent_stays_none_after_reset(self):
        fields = sample_fields()
        del fields['codex']['primary']['used_percent']
        fields['codex']['primary']['resets_at'] = NOW - 10
        fields['codex']['secondary'].update(used_percent=None, resets_at=NOW - 20)
        with mock.patch.object(quota_forecast, 'evaluate', wraps=quota_forecast.evaluate) as evaluate:
            got = backend.quota_forecast_for(fields, NOW)
        evaluate.assert_called_once()
        meters = evaluate.call_args.args[0]
        self.assertEqual(meters['codex5h'], dict(pct=None, reset_at=NOW - 10))
        self.assertEqual(meters['codexwk'], dict(pct=None, reset_at=NOW - 20))
        self.assertIsNone(got['codex5h']['pct'])
        self.assertIsNone(got['codexwk']['pct'])
        samples = json.loads((self.state / 'samples.json').read_text(encoding='utf-8'))
        self.assertEqual(set(samples), {'claude5h', 'claudewk'})  # no codex5h or codexwk sample


if __name__ == '__main__':
    unittest.main()
