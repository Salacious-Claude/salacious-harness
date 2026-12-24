"""Tests for quota_forecast_for in templates/console/backend.py. Run: python3 tests/console/test_backend_quota.py"""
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

import quota_forecast  # noqa: E402

spec = importlib.util.spec_from_file_location('backend', CONSOLE / 'backend.py')
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
HOUR = 3600
DAY = 24 * HOUR


def sample_fields():
    """The provider fields of a 'limits' reply with a fresh reading for each of the seven meters."""
    return dict(
        claude=dict(as_of=NOW - 60, plan='Max', windows=[
            dict(name='Current session', used_percent=11, resets='', resets_at=NOW + HOUR),
            dict(name='This week', used_percent=22, resets='', resets_at=NOW + DAY),
            dict(name='Fable', used_percent=33, resets='', resets_at=NOW + 2 * DAY)]),
        codex=dict(as_of='2027-01-15T07:59:30Z',
                   primary=dict(used_percent=44, window_minutes=300, resets_at=NOW + 2 * HOUR),
                   secondary=dict(used_percent=55, window_minutes=10080, resets_at=NOW + 3 * DAY)),
        gemini=None,
        gemini_plan=dict(asof=NOW - 60, rows=[
            dict(group='Claude and GPT models', window='5h', used=99.0, resets='2027-01-15T10:00:00Z'),
            dict(group='Gemini Models', window='5h', used=66.0, resets='2027-01-15T09:00:00Z'),
            dict(group='Gemini Models', window='wk', used=77.0, resets='2027-01-18T08:00:00Z')]),
        colab=dict(available=False))


EXPECTED = {
    'claude5h': (11, NOW + HOUR),
    'claudewk': (22, NOW + DAY),
    'fablewk': (33, NOW + 2 * DAY),
    'codex5h': (44, NOW + 2 * HOUR),
    'codexwk': (55, NOW + 3 * DAY),
    'geminipro5h': (66, NOW + HOUR),
    'geminiprowk': (77, NOW + 3 * DAY),
}


class QuotaForecastForTests(unittest.TestCase):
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

    def samples(self):
        return json.loads((self.state / 'samples.json').read_text(encoding='utf-8'))

    def test_maps_reply_to_keys_and_writes_samples(self):
        got = backend.quota_forecast_for(sample_fields(), NOW)
        self.assertEqual({key: (row['pct'], row['reset_at']) for key, row in got.items()}, EXPECTED)
        for row in got.values():
            self.assertEqual(set(row), {'state', 'eta_s', 'rate_per_h', 'pct', 'reset_at'})
        self.assertEqual(self.samples(), {key: [[NOW, pct, reset_at]] for key, (pct, reset_at) in EXPECTED.items()})

    def test_stale_meter_pct_none_no_sample(self):
        fields = sample_fields()
        # Stale capture; the session row reads 0 because its reset has passed, which is still no fresh reading.
        fields['claude']['as_of'] = NOW - backend.MAX_AGE_S['claude'] - 1
        fields['claude']['windows'][0].update(used_percent=0, resets_at=NOW - 10)
        fields['codex']['primary'].update(used_percent=None, resets_at=NOW - 10)  # null reading, reset elapsed
        fields['gemini_plan'] = None
        got = backend.quota_forecast_for(fields, NOW)
        self.assertEqual({key: row['pct'] for key, row in got.items()},
                         {**dict.fromkeys(EXPECTED), 'codexwk': 55})
        self.assertEqual(got['codex5h']['reset_at'], NOW - 10)
        self.assertIsNone(got['geminipro5h']['reset_at'])
        self.assertEqual(self.samples(), {'codexwk': [[NOW, 55, NOW + 3 * DAY]]})
        # Stale Codex with numeric readings: pct stays None even when reset_at elapsed, and reset_at is preserved.
        backend._QUOTA_FC_LAST_RUN = None
        backend._QUOTA_FC_LAST = {}
        stale_codex = sample_fields()
        stale_codex['claude'] = None
        stale_codex['gemini_plan'] = None
        stale_codex['codex']['as_of'] = '2027-01-15T07:58:59Z'  # NOW - MAX_AGE_S['codex'] - 1
        stale_codex['codex']['primary'].update(used_percent=44, resets_at=NOW - 10)
        got_stale = backend.quota_forecast_for(stale_codex, NOW)
        self.assertEqual({key: row['pct'] for key, row in got_stale.items()}, dict.fromkeys(EXPECTED))
        self.assertEqual(got_stale['codex5h']['reset_at'], NOW - 10)
        self.assertEqual(got_stale['codexwk']['reset_at'], NOW + 3 * DAY)
        self.assertEqual(self.samples(), {'codexwk': [[NOW, 55, NOW + 3 * DAY]]})

    def test_second_call_within_60s_no_resample(self):
        first = backend.quota_forecast_for(sample_fields(), NOW)
        self.assertEqual(set(first), set(EXPECTED))
        before = self.samples()
        changed = sample_fields()
        changed['codex']['as_of'] = '2027-01-15T08:00:30Z'
        changed['codex']['primary']['used_percent'] = 50
        self.assertEqual(backend.quota_forecast_for(changed, NOW + 59), first)
        self.assertEqual(self.samples(), before)
        self.assertEqual(backend.quota_forecast_for(changed, NOW + 60)['codex5h']['pct'], 50)
        self.assertEqual(len(self.samples()['codex5h']), 2)

    def test_evaluate_exception_returns_empty(self):
        with mock.patch.object(quota_forecast, 'evaluate', side_effect=RuntimeError('boom')) as evaluate:
            self.assertEqual(backend.quota_forecast_for(sample_fields(), NOW), {})
        evaluate.assert_called_once()
        self.assertIsNone(backend._QUOTA_FC_LAST_RUN)
        self.assertEqual(backend._QUOTA_FC_LAST, {})

    def test_reply_compute_limits_has_forecast(self):
        fields = sample_fields()
        service = backend.Service.__new__(backend.Service)
        with mock.patch.multiple(
                backend, claude_quota_refresh=lambda: False, gemini_plan_refresh=lambda: False,
                codex_limits=lambda now=None: fields['codex'], claude_usage=lambda now=None: fields['claude'],
                gemini_usage_reply=lambda: fields['gemini'], gemini_plan_reply=lambda now=None: fields['gemini_plan'],
                colab_limits=lambda: fields['colab']):
            reply = service.reply_compute('limits', '$1', now=NOW)
        self.assertIn('forecast', reply)
        forecast = reply.pop('forecast')
        self.assertEqual({key: (row['pct'], row['reset_at']) for key, row in forecast.items()}, EXPECTED)
        self.assertEqual(reply, backend.telemetry_reply('limits', fields))


if __name__ == '__main__':
    unittest.main()
