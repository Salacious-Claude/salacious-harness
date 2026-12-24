#!/usr/bin/env python3
"""Tests for the quota tiebreak of route.judge_candidates: off providers, hard providers and the default. No network.
Run: python3 .claude/harness/tests/test_route_tiebreak.py"""
import contextlib
import json
import os
import sys
import tempfile
import scratch_tmp  # noqa: F401,E402  every temp dir of this run goes under one scratch dir, removed at exit
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
# the machine-wide model pin file is never ~/.claude in a test: an empty temp dir, so MODELS == BUILTIN_MODELS
os.environ['HARNESS_MODEL_PINS_FILE'] = os.path.join(tempfile.mkdtemp(), 'harness-model-pins.json')
os.environ['HARNESS_QUOTA_DIR'] = tempfile.mkdtemp()
import route  # noqa: E402

A, O, G = 'anthropic', 'openai', 'gemini'


@contextlib.contextmanager
def anthropic_hard_gemini_ok():
    """A temporary HARNESS_QUOTA_DIR with a fresh forecast.json; the environment is restored on exit."""
    data = {
        'as_of': time.time(),
        'meters': {
            'claude5h': {'state': 'hard', 'pct': 95},
            'claudewk': {'state': 'hard', 'pct': 92},
            'geminipro5h': {'state': 'ok', 'pct': 10},
            'geminiprowk': {'state': 'ok', 'pct': 20},
        },
    }
    with tempfile.TemporaryDirectory() as directory:
        with open(os.path.join(directory, 'forecast.json'), 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        with patch.dict(os.environ, {'HARNESS_QUOTA_DIR': directory}):
            yield


def models(candidates):
    return [c['model'] for c in candidates]


class RouteTiebreakTest(unittest.TestCase):
    def test_tiebreak_off_provider_stays_filtered_out(self):
        with anthropic_hard_gemini_ok():
            self.assertEqual(route.provider_forecast_rank(A), (2, 95))
            self.assertEqual(route.provider_forecast_rank(G), (0, 20))
            # gemini has the better rank, so the sort would put it first if the filter let it through
            got = route.judge_candidates(O, off={G}, tiebreak=True)
            default = route.judge_candidates(O, off={G}, tiebreak=False)
        self.assertNotIn(G, [c['provider'] for c in got])
        self.assertNotIn(G, [c['provider'] for c in default])
        self.assertEqual(models(got), ['opus'])
        self.assertEqual(got, default)

    def test_tiebreak_hard_provider_kept_last(self):
        with anthropic_hard_gemini_ok():
            got = route.judge_candidates(O, off=(), tiebreak=True)
            default = route.judge_candidates(O, off=(), tiebreak=False)
        self.assertIn('opus', models(got))
        self.assertEqual(models(got)[-1], 'opus')
        self.assertEqual(models(got), ['neon', 'opus'])
        self.assertCountEqual(got, default)

    def test_default_tiebreak_false_never_reorders(self):
        with anthropic_hard_gemini_ok():
            # both ranks are present and differ, so only the flag keeps the table order
            self.assertGreater(route.provider_forecast_rank(A), route.provider_forecast_rank(G))
            without = route.judge_candidates(O, off=())
            explicit = route.judge_candidates(O, off=(), tiebreak=False)
        self.assertEqual(models(without), ['opus', 'neon'])
        self.assertEqual(models(explicit), ['opus', 'neon'])


if __name__ == '__main__':
    tests = [(n, RouteTiebreakTest(n).debug) for n in unittest.defaultTestLoader.getTestCaseNames(RouteTiebreakTest)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('route tiebreak tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
