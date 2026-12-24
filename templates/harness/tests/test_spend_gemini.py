#!/usr/bin/env python3
"""Tests for Gemini weekly allowance watching in spend_guard.py.

Run: python3 templates/harness/tests/test_spend_gemini.py
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import providers  # noqa: E402
import spend_guard  # noqa: E402


def _write_plan(path, remaining_pct, mtime):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'Gemini Models\tFive Hour Limit Remaining\t95%%\t2026-12-02T10:00:00Z\n'
        'Gemini Models\tWeekly Limit Remaining\t%s%%\t2026-12-08T00:00:00Z\n' % remaining_pct,
        encoding='utf-8',
    )
    os.utime(path, (mtime, mtime))


def _make_guard(root, cache_path, now_box, **cfg):
    root = Path(root)
    config = {
        'usage_cache': None,
        'gemini_plan_cache': str(cache_path) if cache_path is not None else None,
        'alerts_dir': str(root / 'alerts'),
    }
    config.update(cfg)
    return spend_guard.Guard(root, config=config, transcripts=root / 'transcripts', clock=lambda: now_box[0])


def test_check_stores_each_new_gemini_reading_once():
    assert spend_guard.DEFAULTS['gemini_plan_cache'] is None
    assert spend_guard.DEFAULTS['week_max_age'] == 21600

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cache = root / 'gemini' / 'plan.tsv'
        now = [10050.0]
        g = _make_guard(root, cache, now)

        # With no plan.tsv, check() gives the same status and reason as before and numbers has no gemini_week key.
        empty = g.check('test')
        assert empty['status'] == 'ok', empty
        assert empty['reason'] == 'below spend thresholds', empty
        assert 'gemini_week' not in empty['numbers'], empty
        readings_path = g.directory / 'week_readings.jsonl'
        assert not readings_path.exists()

        # First reading is stored once and exposed in numbers['gemini_week'].
        _write_plan(cache, 60, mtime=10000.0)
        r1 = g.check('test')
        assert r1['status'] == 'ok', r1
        assert r1['numbers']['gemini_week'] == 40.0, r1
        lines = [json.loads(line) for line in readings_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        assert lines == [{'provider': 'gemini', 'used': 40.0, 'asof': 10000.0, 'ts': 10050.0}], lines

        # Repeated check with unchanged asof does not append another line.
        now[0] = 10060.0
        r2 = g.check('test')
        assert r2['numbers']['gemini_week'] == 40.0, r2
        lines = [json.loads(line) for line in readings_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        assert len(lines) == 1, lines

        # Updated cache with new asof appends one new line.
        _write_plan(cache, 30, mtime=10200.0)
        now[0] = 10210.0
        r3 = g.check('test')
        assert r3['numbers']['gemini_week'] == 70.0, r3
        lines = [json.loads(line) for line in readings_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        assert len(lines) == 2 and lines[-1] == {
            'provider': 'gemini', 'used': 70.0, 'asof': 10200.0, 'ts': 10210.0,
        }, lines

        # File is kept to the last 500 lines.
        seed = [
            json.dumps({'provider': 'gemini', 'used': 10.0, 'asof': float(i), 'ts': float(i)}, separators=(',', ':'))
            for i in range(1, 501)
        ]
        readings_path.write_text('\n'.join(seed) + '\n', encoding='utf-8')
        _write_plan(cache, 25, mtime=10500.0)
        now[0] = 10510.0
        g.check('test')
        kept = [json.loads(line) for line in readings_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        assert len(kept) == 500, len(kept)
        assert kept[0]['asof'] == 2.0 and kept[-1]['asof'] == 10500.0 and kept[-1]['used'] == 75.0

        # A missing or broken provider_week module returns None and never breaks the guard.
        with mock.patch.dict(sys.modules, {'provider_week': None}):
            assert g.gemini_week() is None
            res = g.check('test')
            assert res['status'] == 'ok' and 'gemini_week' not in res['numbers'], res


def test_gemini_week_high_only_above_week_percent():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cache = root / 'plan.tsv'
        now = [20000.0]
        g = _make_guard(root, cache, now)

        assert g.gemini_week() is None
        assert g.gemini_week_high() is False

        # At 50% used: not high.
        _write_plan(cache, 50, mtime=19900.0)
        assert g.gemini_week_high() is False

        # At exactly week_percent (90% used): strict > means False.
        _write_plan(cache, 10, mtime=19950.0)
        assert g.gemini_week()['used'] == 90.0
        assert g.gemini_week_high() is False

        # Above week_percent (91% used) and fresh: True.
        _write_plan(cache, 9, mtime=19960.0)
        assert g.gemini_week()['used'] == 91.0
        assert g.gemini_week_high() is True

        # Module-level gemini_week_high() delegates to default guard.
        old_default = spend_guard._default
        try:
            spend_guard._default = g
            assert spend_guard.gemini_week_high() is True
        finally:
            spend_guard._default = old_default

        # Freshness boundary: age == week_max_age (21600) is still fresh; 21601 is stale.
        now[0] = 19960.0 + 21600.0
        assert g.gemini_week_high() is True
        now[0] = 19960.0 + 21601.0
        assert g.gemini_week() is None
        assert g.gemini_week_high() is False

        # Custom week_percent threshold.
        now[0] = 20000.0
        g_custom = _make_guard(root / 'c', cache, now, week_percent=80)
        _write_plan(cache, 20, mtime=19990.0)  # 80% used
        assert g_custom.gemini_week_high() is False
        _write_plan(cache, 19, mtime=19995.0)  # 81% used
        assert g_custom.gemini_week_high() is True


def test_gemini_week_warns_and_sets_no_latch():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cache = root / 'plan.tsv'
        now = [30000.0]
        g = _make_guard(root, cache, now)

        # At threshold (90%): ok, no warning, no latch.
        _write_plan(cache, 10, mtime=29900.0)
        at_line = g.check('test')
        assert at_line['status'] == 'ok', at_line
        assert at_line['reason'] == 'below spend thresholds', at_line
        assert at_line['numbers']['gemini_week'] == 90.0
        assert not g.tripped() and not g.latch.exists()

        # Above threshold (94%): warn with exact message, no trip, no latch.
        _write_plan(cache, 6, mtime=29950.0)
        over = g.check('test')
        assert over['status'] == 'warn', over
        assert over['reason'] == 'Gemini week allowance above threshold (94%); Neon writes paused', over
        assert over['numbers']['gemini_week'] == 94.0
        assert not g.tripped()
        assert not g.latch.exists()


def test_status_reports_gemini_week():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cache = root / 'plan.tsv'
        now = [40000.0]
        g = _make_guard(root, cache, now)

        st_none = spend_guard.status(g)
        assert 'gemini_week' in st_none and st_none['gemini_week'] is None, st_none

        _write_plan(cache, 47, mtime=39900.0)  # 53% used
        st_ok = spend_guard.status(g)
        assert st_ok['gemini_week'] == {'used': 53.0, 'asof': 39900.0, 'high': False}, st_ok

        _write_plan(cache, 7, mtime=39950.0)  # 93% used
        st_high = spend_guard.status(g)
        assert st_high['gemini_week'] == {'used': 93.0, 'asof': 39950.0, 'high': True}, st_high

        now[0] = 39950.0 + 21601.0
        st_stale = spend_guard.status(g)
        assert st_stale['gemini_week'] is None, st_stale


def test_gemini_refresh_runs_usage_when_stale_and_rate_limited():
    tsv_60 = 'Gemini Models\tWeekly Limit Remaining\t40%\t2026-12-08T00:00:00Z\n'
    tsv_75 = 'Gemini Models\tWeekly Limit Remaining\t25%\t2026-12-08T00:00:00Z\n'

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cache = root / 'cache' / 'plan.tsv'
        now = [50000.0]
        g = _make_guard(root, cache, now)
        calls = []
        outcome = [subprocess.CompletedProcess(['/fake/agy', '-p', '/usage'], 0, stdout=tsv_60, stderr='')]

        def fake_runner(cmd, cwd='/tmp', timeout=90):
            calls.append((list(cmd), cwd, timeout))
            val = outcome[0]
            if isinstance(val, BaseException):
                raise val
            return val

        g.gemini_runner = fake_runner

        with mock.patch.object(shutil, 'which', return_value='/fake/agy'), \
                mock.patch.object(providers, 'off_providers', return_value=set()):
            # Missing cache triggers refresh and atomically writes plan.tsv.
            assert g.gemini_refresh() is True
            assert calls == [(['/fake/agy', '-p', '/usage'], '/tmp', 90)], calls
            assert cache.exists()
            assert [p.name for p in cache.parent.iterdir()] == ['plan.tsv']
            assert (g.directory / 'gemini_refresh.stamp').exists()
            assert g.gemini_week()['used'] == 60.0

            # Reading <= 3600 s old does not refresh.
            now[0] += 3600.0
            assert g.gemini_refresh() is False
            assert len(calls) == 1

            # Reading > 3600 s old triggers refresh; runner error is ignored and cache stays intact.
            now[0] += 1.0
            outcome[0] = RuntimeError('usage failed')
            assert g.gemini_refresh() is False
            assert len(calls) == 2
            assert g.gemini_week()['used'] == 60.0

            # Rate-limited to at most once per 300 s via state/spend/gemini_refresh.stamp.
            outcome[0] = subprocess.CompletedProcess(['/fake/agy', '-p', '/usage'], 0, stdout=tsv_75, stderr='')
            now[0] += 299.0
            assert g.gemini_refresh() is False
            assert len(calls) == 2

            # After 300 s, refresh runs again and updates cache.
            now[0] += 1.0
            assert g.gemini_refresh() is True
            assert len(calls) == 3
            assert g.gemini_week()['used'] == 75.0

        # Skips when agy is not on PATH.
        now[0] += 4000.0
        with mock.patch.object(shutil, 'which', return_value=None), \
                mock.patch.object(providers, 'off_providers', return_value=set()):
            assert g.gemini_refresh() is False
            assert len(calls) == 3

        # Skips when gemini provider is off.
        with mock.patch.object(shutil, 'which', return_value='/fake/agy'), \
                mock.patch.object(providers, 'off_providers', return_value={'gemini'}):
            assert g.gemini_refresh() is False
            assert len(calls) == 3

        # Default cache path falls back to this harness's state/gemini/plan.tsv when gemini_plan_cache is None.
        root2 = root / 'default-cache-proj'
        now2 = [60000.0]
        g2 = _make_guard(root2, None, now2)
        g2.gemini_runner = fake_runner
        env_patch = {'HOME': str(root2)}
        with mock.patch.dict(os.environ, env_patch, clear=False), \
                mock.patch.object(shutil, 'which', return_value='/fake/agy'), \
                mock.patch.object(providers, 'off_providers', return_value=set()):
            old_env_cache = os.environ.pop('HARNESS_GEMINI_PLAN_CACHE', None)
            try:
                assert g2.gemini_refresh() is True
                expected_cache = root2 / '.claude' / 'harness' / 'state' / 'gemini' / 'plan.tsv'
                assert expected_cache.exists()
                assert g2.gemini_week()['used'] == 75.0
            finally:
                if old_env_cache is not None:
                    os.environ['HARNESS_GEMINI_PLAN_CACHE'] = old_env_cache


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('spend_gemini tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
