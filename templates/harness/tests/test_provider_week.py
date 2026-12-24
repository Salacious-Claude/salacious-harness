#!/usr/bin/env python3
"""Tests for provider_week.py. Run: python3 templates/harness/tests/test_provider_week.py"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import provider_week  # noqa: E402


def _write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_gemini_week_parses_weekly_row_from_cache():
    old_cache = os.environ.get('HARNESS_GEMINI_PLAN_CACHE')
    old_home = os.environ.get('HOME')
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ['HOME'] = tmp
            os.environ.pop('HARNESS_GEMINI_PLAN_CACHE', None)
            own_harness = os.path.join(tmp, 'harness')
            proj_tsv = os.path.join(tmp, 'proj', '.claude', 'harness', 'state', 'gemini', 'plan.tsv')
            _write(proj_tsv, 'Gemini Pro\tWeekly limit\t80%\t2026-12-07T00:00:00Z\n', mtime=1000.0)
            paths = provider_week.gemini_plan_paths(harness_dir=own_harness)
            assert paths == [os.path.join(own_harness, 'state', 'gemini', 'plan.tsv'), proj_tsv], paths

            cache = os.path.join(tmp, 'cache', 'plan.tsv')
            _write(
                cache,
                '\n'.join([
                    'Gemini Pro\tFive hour\t10%\t2026-12-01T15:00:00Z',
                    'Gemini Flash\tThis WEEK\t85%\t2026-12-08T00:00:00Z',
                    'Gemini Pro\tWeekly quota\t47%\t2026-12-07T00:00:00Z',
                    'malformed\tline',
                ]) + '\n',
                mtime=2000.0,
            )
            os.environ['HARNESS_GEMINI_PLAN_CACHE'] = cache
            assert provider_week.gemini_plan_paths(harness_dir=own_harness) == [cache]
            got = provider_week.gemini_week(now=2500.0)
            assert got == {'used': 53.0, 'asof': 2000.0, 'resets': '2026-12-07T00:00:00Z'}, got

            # Newest file wins across explicit paths, and clamping stays within 0..100.
            older = os.path.join(tmp, 'older.tsv')
            newer = os.path.join(tmp, 'newer.tsv')
            _write(older, 'Pro\tWeekly\t10%\t2026-12-06T00:00:00Z\n', mtime=1500.0)
            _write(newer, 'Pro\tWeekly\t-5%\t2026-12-07T00:00:00Z\n', mtime=3000.0)
            clamped_hi = provider_week.gemini_week(paths=[older, newer], now=3100.0)
            assert clamped_hi == {'used': 100.0, 'asof': 3000.0, 'resets': '2026-12-07T00:00:00Z'}, clamped_hi

            _write(newer, 'Pro\tWeekly\t120%\t2026-12-07T00:00:00Z\n', mtime=3000.0)
            clamped_lo = provider_week.gemini_week(paths=[newer], now=3100.0)
            assert clamped_lo == {'used': 0.0, 'asof': 3000.0, 'resets': '2026-12-07T00:00:00Z'}, clamped_lo
    finally:
        if old_cache is None:
            os.environ.pop('HARNESS_GEMINI_PLAN_CACHE', None)
        else:
            os.environ['HARNESS_GEMINI_PLAN_CACHE'] = old_cache
        if old_home is None:
            os.environ.pop('HOME', None)
        else:
            os.environ['HOME'] = old_home


def test_gemini_week_none_when_missing_or_stale():
    with tempfile.TemporaryDirectory() as tmp:
        missing = os.path.join(tmp, 'nope.tsv')
        assert provider_week.gemini_week(paths=[missing], now=1000.0) is None
        assert provider_week.gemini_week(paths=[], now=1000.0) is None

        five_h_only = os.path.join(tmp, 'fiveh.tsv')
        _write(five_h_only, 'Gemini Pro\tFive hour\t40%\t2026-12-01T15:00:00Z\n', mtime=1000.0)
        assert provider_week.gemini_week(paths=[five_h_only], now=1100.0) is None

        bad = os.path.join(tmp, 'bad.tsv')
        _write(bad, 'not\ta\tvalid\trow\nPro\tWeekly\tNaN%\tr\n', mtime=1000.0)
        assert provider_week.gemini_week(paths=[bad], now=1100.0) is None

        fresh = os.path.join(tmp, 'fresh.tsv')
        _write(fresh, 'Gemini Pro\tWeekly\t60%\t2026-12-07T00:00:00Z\n', mtime=1000.0)
        assert provider_week.gemini_week(paths=[fresh], now=1000.0 + 21600) == {
            'used': 40.0, 'asof': 1000.0, 'resets': '2026-12-07T00:00:00Z',
        }
        assert provider_week.gemini_week(paths=[fresh], now=1000.0 + 21601) is None


def test_codex_week_reads_newest_rate_limits():
    old_codex = os.environ.get('CODEX_HOME')
    try:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ['CODEX_HOME'] = tmp
            assert provider_week.codex_week(now=1700000000.0) is None

            day = os.path.join(tmp, 'sessions', '2026', '12', '01')
            # 6th oldest file has a newer timestamp but must be outside the 5 newest files.
            f_old = os.path.join(day, 's0.jsonl')
            _write(
                f_old,
                json.dumps({
                    'timestamp': '2026-12-01T11:30:00Z',
                    'payload': {'rate_limits': {
                        'primary': {'used_percent': 1, 'window_minutes': 300},
                        'secondary': {'used_percent': 99, 'window_minutes': 10080},
                    }},
                }) + '\n',
                mtime=1000.0,
            )

            # File 1: primary has larger window_minutes -> primary wins (18.0).
            f1 = os.path.join(day, 's1.jsonl')
            _write(
                f1,
                json.dumps({
                    'timestamp': '2026-12-01T10:00:00Z',
                    'payload': {'rate_limits': {
                        'primary': {'used_percent': 18, 'window_minutes': 10080},
                        'secondary': {'used_percent': 60, 'window_minutes': 300},
                    }},
                }) + '\n',
                mtime=2000.0,
            )
            # File 2: secondary has larger window_minutes -> secondary wins (24.5), newer ts.
            f2 = os.path.join(day, 's2.jsonl')
            _write(
                f2,
                json.dumps({
                    'timestamp': '2026-12-01T11:00:00Z',
                    'payload': {'rate_limits': {
                        'primary': {'used_percent': 75, 'window_minutes': 300},
                        'secondary': {'used_percent': 24.5, 'window_minutes': 10080},
                    }},
                }) + '\n',
                mtime=2100.0,
            )
            # File 3: null premium record is skipped.
            f3 = os.path.join(day, 's3.jsonl')
            _write(
                f3,
                json.dumps({
                    'timestamp': '2026-12-01T12:00:00Z',
                    'payload': {'rate_limits': {'primary': None, 'secondary': None}},
                }) + '\n',
                mtime=2200.0,
            )
            # File 4 & 5: padding files with no rate_limits, newer mtime so f_old is #6.
            f4 = os.path.join(day, 's4.jsonl')
            _write(f4, json.dumps({'timestamp': '2026-12-01T12:01:00Z', 'payload': {}}) + '\n', mtime=2300.0)
            f5 = os.path.join(day, 's5.jsonl')
            _write(f5, json.dumps({'timestamp': '2026-12-01T12:02:00Z', 'payload': {}}) + '\n', mtime=2400.0)

            expected_ts = 1796122800.0  # 2026-12-01T11:00:00Z
            got = provider_week.codex_week(now=expected_ts + 60.0)
            assert got == {'used': 24.5, 'asof': expected_ts}, got
            # Stale when past max_age.
            assert provider_week.codex_week(now=expected_ts + 21601.0) is None

            # Primary larger window_minutes wins when it is the newest record.
            _write(
                f4,
                json.dumps({
                    'timestamp': '2026-12-01T12:05:00Z',
                    'payload': {'rate_limits': {
                        'primary': {'used_percent': 18, 'window_minutes': 10080},
                        'secondary': {'used_percent': 60, 'window_minutes': 300},
                    }},
                }) + '\n',
                mtime=2500.0,
            )
            ts_primary = 1796126700.0  # 2026-12-01T12:05:00Z
            got_p = provider_week.codex_week(home=tmp, now=ts_primary + 10.0)
            assert got_p == {'used': 18.0, 'asof': ts_primary}, got_p

            # Absent window_minutes falls back to secondary.
            _write(
                f5,
                json.dumps({
                    'timestamp': '2026-12-01T12:10:00Z',
                    'payload': {'rate_limits': {
                        'primary': {'used_percent': 80},
                        'secondary': {'used_percent': 33},
                    }},
                }) + '\n',
                mtime=2600.0,
            )
            ts_sec = 1796127000.0  # 2026-12-01T12:10:00Z
            got_s = provider_week.codex_week(home=tmp, now=ts_sec + 10.0)
            assert got_s == {'used': 33.0, 'asof': ts_sec}, got_s

            # Record buried before the 256 KB tail is ignored.
            with tempfile.TemporaryDirectory() as big_home:
                big_path = os.path.join(big_home, 'sessions', '2026', '12', '01', 'big.jsonl')
                early = json.dumps({
                    'timestamp': ts_sec,
                    'payload': {'rate_limits': {'secondary': {'used_percent': 77}}},
                }) + '\n'
                filler = ('{"pad": "' + ('x' * 1000) + '"}\n') * 300
                _write(big_path, early + filler, mtime=ts_sec)
                assert provider_week.codex_week(home=big_home, now=ts_sec + 10.0) is None
    finally:
        if old_codex is None:
            os.environ.pop('CODEX_HOME', None)
        else:
            os.environ['CODEX_HOME'] = old_codex


def test_first_writer_lower_week_use_else_neon():
    assert provider_week.first_writer(50, 20) == 'sol'
    assert provider_week.first_writer(50.0, 49.9) == 'sol'
    assert provider_week.first_writer(1, 0) == 'sol'
    assert provider_week.first_writer(20, 50) == 'neon'
    assert provider_week.first_writer(30, 30) == 'neon'
    assert provider_week.first_writer(0, 0) == 'neon'
    assert provider_week.first_writer(None, 10) == 'neon'
    assert provider_week.first_writer(80, None) == 'neon'
    assert provider_week.first_writer(None, None) == 'neon'
    assert provider_week.first_writer('80', 10) == 'neon'
    assert provider_week.first_writer(True, False) == 'neon'
    assert provider_week.first_writer(float('nan'), 10) == 'neon'


def test_balanced_cells_swap_and_neon_pause():
    refactor = [('neon', 'high'), ('sol', 'high'), ('fable', 'medium')]
    same = provider_week.balanced_cells(refactor)
    assert same == refactor and same is not refactor

    swapped = provider_week.balanced_cells(refactor, first='sol')
    assert swapped == [('sol', 'high'), ('neon', 'high'), ('fable', 'medium')], swapped
    assert refactor == [('neon', 'high'), ('sol', 'high'), ('fable', 'medium')]

    # Each position keeps its own effort on swap.
    mixed_effort = [('neon', 'medium'), ('sol', 'high'), ('fable', 'low')]
    assert provider_week.balanced_cells(mixed_effort, first='sol') == [
        ('sol', 'medium'), ('neon', 'high'), ('fable', 'low'),
    ]

    # neon_paused drops every neon cell and pads to 3 with ('sol', cells[0] effort).
    assert provider_week.balanced_cells(refactor, neon_paused=True) == [
        ('sol', 'high'), ('fable', 'medium'), ('sol', 'high'),
    ]
    assert provider_week.balanced_cells(refactor, first='sol', neon_paused=True) == [
        ('sol', 'high'), ('fable', 'medium'), ('sol', 'high'),
    ]
    edit = [('opus', 'medium'), ('neon', 'high'), ('sol', 'high')]
    assert provider_week.balanced_cells(edit, neon_paused=True) == [
        ('opus', 'medium'), ('sol', 'high'), ('sol', 'medium'),
    ]
    debug = [('neon', 'high', 'carbon'), ('sol', 'high'), ('opus', 'high')]
    assert provider_week.balanced_cells(debug, neon_paused=True) == [
        ('sol', 'high'), ('opus', 'high'), ('sol', 'high'),
    ]

    # Missing either neon or sol leaves cells unchanged on first='sol'.
    long_job = [('fable', 'medium'), ('fable', 'high'), ('astra', 'high')]
    assert provider_week.balanced_cells(long_job, first='sol') == long_job
    assert provider_week.balanced_cells(long_job, neon_paused=True) == long_job
    neon_only = [('neon', 'high'), ('opus', 'high'), ('fable', 'medium')]
    assert provider_week.balanced_cells(neon_only, first='sol') == neon_only


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_') and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except Exception as err:  # noqa: BLE001
            failed += 1
            print('FAIL %s: %s: %s' % (name, type(err).__name__, err))
    print('provider_week tests: %d passed, %d failed' % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
