#!/usr/bin/env python3
"""Tests for templates/harness/quota_note.py."""

import contextlib
import io
import json
import os
import sys
import tempfile
import traceback
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import quota_note  # noqa: E402

NOW = 1_800_000_000


def _meter(state, eta_s, rate_per_h=10, pct=50, reset_at=NOW + 90_000):
    return {
        'state': state,
        'eta_s': eta_s,
        'rate_per_h': rate_per_h,
        'pct': pct,
        'reset_at': reset_at,
    }


def _off_entry(meter_key, reset_at=NOW + 3600, since=NOW - 120, off_at=NOW - 60):
    return {
        'meter': meter_key,
        'reset_at': reset_at,
        'since': since,
        'off_at': off_at,
    }


@contextlib.contextmanager
def _state_dir(forecast=None, autooff=None, log=None):
    """Create a tempfile scratch directory, point HARNESS_QUOTA_DIR at it, and restore afterwards."""
    old = os.environ.get('HARNESS_QUOTA_DIR')
    with tempfile.TemporaryDirectory() as tmp:
        os.environ['HARNESS_QUOTA_DIR'] = tmp
        try:
            for name, content in (
                ('forecast.json', forecast),
                ('autooff.json', autooff),
                ('autooff.log.jsonl', log),
            ):
                if content is not None:
                    text = content if isinstance(content, str) else json.dumps(content)
                    with open(os.path.join(tmp, name), 'w', encoding='utf-8') as handle:
                        handle.write(text)
            yield tmp
        finally:
            if old is None:
                os.environ.pop('HARNESS_QUOTA_DIR', None)
            else:
                os.environ['HARNESS_QUOTA_DIR'] = old


def test_note_names_watch_and_hard_meters():
    meters = {
        'codex5h': _meter('watch', 7800, rate_per_h=8.5, pct=72),
        'geminiprowk': _meter('hard', 2700, rate_per_h=12.0, pct=92),
        'claudewk': _meter('ok', 360_000, rate_per_h=0.5, pct=40),
        'fablewk': _meter('ok', None, rate_per_h=None, pct=None),
    }
    with _state_dir(forecast={'as_of': NOW - 60, 'meters': meters}):
        line = quota_note.note(NOW)
    assert line.startswith('QUOTA'), line
    assert '\n' not in line and len(line.splitlines()) == 1, line
    assert 'codex5h' in line and '2h10m' in line, line
    assert 'geminiprowk' in line and '45m' in line, line
    assert 'claudewk' not in line, line
    assert 'fablewk' not in line, line


def test_note_empty_when_stale_or_missing():
    burning = {'codex5h': _meter('hard', 2700)}
    with _state_dir():
        assert quota_note.load() == ({}, {}, [])
        assert quota_note.note(NOW) == ''
    with _state_dir(autooff={'codex': _off_entry('codex5h')}):
        assert quota_note.note(NOW) == ''
    with _state_dir(forecast={'as_of': NOW - 901, 'meters': burning}):
        assert quota_note.note(NOW) == ''
        assert quota_note.note(NOW - 1) != ''
    calm = {'codex5h': _meter('ok', None, rate_per_h=None, pct=None)}
    with _state_dir(forecast={'as_of': NOW, 'meters': calm}):
        assert quota_note.note(NOW) == ''
    with _state_dir(forecast={'as_of': NOW, 'meters': calm}, autooff={'last_on': {'codex': NOW - 60}}):
        assert quota_note.note(NOW) == ''


def test_note_names_system_off_provider():
    autooff = {
        'codex': _off_entry('codex5h'),
        'last_on': {'gemini': NOW - 60},
    }
    with _state_dir(forecast={'as_of': NOW, 'meters': {'claudewk': _meter('ok', None)}}, autooff=autooff):
        line = quota_note.note(NOW)
    assert line.startswith('QUOTA'), line
    assert '\n' not in line and len(line.splitlines()) == 1, line
    assert 'codex' in line and 'switched off' in line, line
    assert 'last_on' not in line, line
    assert 'gemini' not in line, line


def test_main_prints_status_table():
    meters = {
        'codex5h': _meter('hard', 2700, rate_per_h=12.5, pct=91),
        'claudewk': _meter('ok', 360_000, rate_per_h=0.3, pct=70),
        'fablewk': _meter('ok', None, rate_per_h=None, pct=None),
    }
    autooff = {'codex': _off_entry('codex5h'), 'last_on': {}}
    log = ''.join(json.dumps({'event': f'event-{n:02d}'}) + '\n' for n in range(13))
    out, err = io.StringIO(), io.StringIO()
    with _state_dir(forecast={'as_of': NOW, 'meters': meters}, autooff=autooff, log=log):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = quota_note.main([])
    assert rc == 0, rc
    assert err.getvalue() == '', err.getvalue()
    lines = out.getvalue().splitlines()
    rows = [line.split() for line in lines]
    assert ['codex5h', '91%', '12.5/h', '45m', 'hard'] in rows, lines
    assert ['claudewk', '70%', '0.3/h', '4d4h', 'ok'] in rows, lines
    assert ['fablewk', '-', '-', '-', 'ok'] in rows, lines
    marker_idx = next(i for i, line in enumerate(lines) if 'codex: meter codex5h,' in line)
    event_idxs = [i for i, line in enumerate(lines) if 'event-' in line]
    parsed_events = [json.loads(lines[i])['event'] for i in event_idxs]
    assert parsed_events == [f'event-{n:02d}' for n in range(3, 13)], parsed_events
    assert rows.index(['fablewk', '-', '-', '-', 'ok']) < marker_idx < event_idxs[0], lines


def test_broken_files_give_empty_note():
    good_hard = {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700)}}
    good_ok = {'as_of': NOW, 'meters': {'claudewk': _meter('ok', None)}}
    good_off = {'codex': _off_entry('codex5h')}

    with _state_dir(forecast=good_hard, autooff={}):
        assert quota_note.note(NOW).startswith('QUOTA')

    bad_forecasts = [
        '{not json',
        '',
        '[]',
        '7',
        'null',
        {},
        {'as_of': 'soon', 'meters': good_hard['meters']},
        {'as_of': None, 'meters': good_hard['meters']},
        {'as_of': True, 'meters': good_hard['meters']},
        {'as_of': NOW, 'meters': [1]},
        {'as_of': NOW, 'meters': None},
        {'as_of': NOW, 'meters': {'codex5h': 'hard'}},
        {'as_of': NOW, 'meters': {'codex5h': None}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700, pct='91')}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700, pct=True)}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 'later')}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', False)}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', None)}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700, rate_per_h='10')}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700, rate_per_h=True)}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700, reset_at='tomorrow')}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700, reset_at=None)}},
        {'as_of': NOW, 'meters': {'codex5h': _meter('hard', 2700, reset_at=True)}},
        {'as_of': NOW, 'meters': {'codex5h': _meter(['hard'], 2700)}},
        {'as_of': NOW, 'meters': {'codex5h': _meter(None, 2700)}},
    ]

    bad_autooffs = [
        '{not json',
        '',
        '[]',
        '7',
        'null',
        {'codex': 'off'},
        {'codex': None},
        {'codex': _off_entry(123)},
        {'codex': _off_entry('codex5h', reset_at='later')},
        {'codex': _off_entry('codex5h', since='earlier')},
        {'codex': _off_entry('codex5h', off_at='now')},
        {'codex': _off_entry('codex5h', off_at=True)},
        {'codex': _off_entry('codex5h'), 'last_on': 'bad'},
        {'codex': _off_entry('codex5h'), 'last_on': {'gemini': 'yesterday'}},
        {'codex': _off_entry('codex5h'), 'last_on': {'gemini': True}},
        {'last_on': {'gemini': 'yesterday'}},
    ]

    fixtures = [(fc, good_off, '{not json\n') for fc in bad_forecasts]
    fixtures.extend((good_hard, ao, None) for ao in bad_autooffs)
    fixtures.append((good_ok, {'codex': _off_entry('codex5h'), 'last_on': {'gemini': 'yesterday'}}, None))

    for forecast, autooff, log in fixtures:
        with _state_dir(forecast=forecast, autooff=autooff, log=log):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                out_note, err_note = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_note), contextlib.redirect_stderr(err_note):
                    result = quota_note.note(NOW)
                    quota_note.load()
                assert result == '', f'expected empty note for {forecast!r} / {autooff!r}, got {result!r}'
                assert out_note.getvalue() == '', out_note.getvalue()
                assert err_note.getvalue() == '', err_note.getvalue()

                out_main, err_main = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_main), contextlib.redirect_stderr(err_main):
                    rc = quota_note.main([])
                assert rc == 0, rc
                assert err_main.getvalue() == '', err_main.getvalue()
                assert caught == [], [str(w.message) for w in caught]


_TESTS = (
    test_note_names_watch_and_hard_meters,
    test_note_empty_when_stale_or_missing,
    test_note_names_system_off_provider,
    test_main_prints_status_table,
    test_broken_files_give_empty_note,
)


if __name__ == '__main__':
    failed = 0
    for fn in _TESTS:
        try:
            fn()
        except Exception:
            failed += 1
            traceback.print_exc()
    sys.exit(1 if failed else 0)
