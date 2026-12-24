#!/usr/bin/env python3
"""Read machine-wide quota forecast state for the session QUOTA note and `./hx quota` status."""

import json
import math
import os
import sys
import time

MAX_FORECAST_AGE_S = 15 * 60
WARN_STATES = ('watch', 'hard')
LAST_ON_KEY = 'last_on'
LOG_TAIL = 10


def _state_dir():
    env = os.environ.get('HARNESS_QUOTA_DIR')
    return env if env else os.path.expanduser('~/.claude/harness-quota')


def _read_json_dict(name):
    """Return (dict, True) if valid, (None, True) if missing, or (None, False) if broken."""
    path = os.path.join(_state_dir(), name)
    try:
        with open(path, encoding='utf-8') as handle:
            value = json.load(handle)
    except FileNotFoundError:
        return None, True
    except (OSError, UnicodeDecodeError, ValueError):
        return None, False
    if not isinstance(value, dict):
        return None, False
    return value, True


def _read_log():
    """Return parsed JSON object entries from autooff.log.jsonl, skipping malformed lines."""
    path = os.path.join(_state_dir(), 'autooff.log.jsonl')
    entries = []
    try:
        with open(path, encoding='utf-8') as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    entries.append(obj)
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    return entries


def load():
    """Read forecast.json, autooff.json and autooff.log.jsonl; missing or broken files yield empty values."""
    forecast, _ = _read_json_dict('forecast.json')
    autooff, _ = _read_json_dict('autooff.json')
    return forecast or {}, autooff or {}, _read_log()


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_optional_number(value):
    return value is None or _is_number(value)


def _valid_meter(entry):
    if not isinstance(entry, dict):
        return False
    if not isinstance(entry.get('state'), str):
        return False
    for field in ('pct', 'eta_s', 'rate_per_h'):
        if not _is_optional_number(entry.get(field)):
            return False
    if not _is_number(entry.get('reset_at')):
        return False
    return True


def _valid_forecast(data):
    if not isinstance(data, dict):
        return False
    if not _is_number(data.get('as_of')):
        return False
    meters = data.get('meters')
    if not isinstance(meters, dict):
        return False
    for key, entry in meters.items():
        if not isinstance(key, str) or not _valid_meter(entry):
            return False
    return True


def _valid_provider_entry(entry):
    if not isinstance(entry, dict):
        return False
    if not isinstance(entry.get('meter'), str):
        return False
    for field in ('reset_at', 'since', 'off_at'):
        if not _is_number(entry.get(field)):
            return False
    return True


def _valid_last_on(value):
    if not isinstance(value, dict):
        return False
    return all(isinstance(k, str) and _is_number(v) for k, v in value.items())


def _valid_autooff(data):
    if not isinstance(data, dict):
        return False
    for key, entry in data.items():
        if not isinstance(key, str):
            return False
        if key == LAST_ON_KEY:
            if not _valid_last_on(entry):
                return False
        elif not _valid_provider_entry(entry):
            return False
    return True


def _duration(seconds):
    minutes = max(0, int(seconds)) // 60
    if minutes < 60:
        return f'{minutes}m'
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f'{hours}h{minutes:02d}m'
    days, hours = divmod(hours, 24)
    return f'{days}d{hours}h'


def note(now=None):
    """Return one-line QUOTA note naming watch/hard meters and system-off providers, or ''."""
    try:
        now = time.time() if now is None else now
        if not _is_number(now):
            return ''
        forecast, forecast_ok = _read_json_dict('forecast.json')
        if not forecast_ok or forecast is None or not _valid_forecast(forecast):
            return ''
        if now - forecast['as_of'] > MAX_FORECAST_AGE_S:
            return ''
        autooff, autooff_ok = _read_json_dict('autooff.json')
        if not autooff_ok:
            return ''
        if autooff is None:
            autooff = {}
        elif not _valid_autooff(autooff):
            return ''

        parts = []
        for key, entry in forecast['meters'].items():
            state = entry['state']
            if state in WARN_STATES:
                eta_s = entry.get('eta_s')
                if not _is_number(eta_s):
                    return ''
                parts.append(f'{key} {state}, runs out in {_duration(eta_s)}')
        for provider in autooff:
            if provider != LAST_ON_KEY:
                parts.append(f'{provider} switched off by the system')
        if not parts:
            return ''
        return ' '.join(('QUOTA: ' + '; '.join(parts)).splitlines())
    except Exception:
        return ''


def _fmt_when(value):
    if not _is_number(value):
        return '-'
    try:
        return time.strftime('%Y-%m-%d %H:%M', time.localtime(value))
    except (OverflowError, OSError, ValueError):
        return '-'


def _fmt_pct(value):
    return '-' if value is None else f'{round(value, 1):g}%'


def _fmt_rate(value):
    return '-' if value is None else f'{round(value, 2):g}/h'


def _fmt_eta(value):
    return '-' if value is None else _duration(value)


def _forecast_lines(forecast):
    if (not isinstance(forecast, dict) or not _is_number(forecast.get('as_of'))
            or not isinstance(forecast.get('meters'), dict)):
        return ['Quota forecast: none']
    rows = [('meter', 'pct', 'rate/h', 'runs out in', 'state')]
    for key, entry in forecast['meters'].items():
        if not isinstance(key, str) or not _valid_meter(entry):
            continue
        rows.append((
            key,
            _fmt_pct(entry.get('pct')),
            _fmt_rate(entry.get('rate_per_h')),
            _fmt_eta(entry.get('eta_s')),
            entry['state'],
        ))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = [f"Quota forecast as of {_fmt_when(forecast['as_of'])}"]
    for row in rows:
        lines.append('  '.join(cell.ljust(w) for cell, w in zip(row, widths)).rstrip())
    return lines


def _autooff_lines(autooff):
    if not isinstance(autooff, dict):
        return ['Switched off by the system: none']
    if LAST_ON_KEY in autooff and not _valid_last_on(autooff[LAST_ON_KEY]):
        return ['Switched off by the system: none']
    lines = ['Switched off by the system:']
    for provider, entry in autooff.items():
        if not isinstance(provider, str) or provider == LAST_ON_KEY:
            continue
        if not _valid_provider_entry(entry):
            continue
        lines.append(
            f"  {provider}: meter {entry['meter']}, since {_fmt_when(entry['since'])}, "
            f"off at {_fmt_when(entry['off_at'])}, resets {_fmt_when(entry['reset_at'])}"
        )
    return lines if len(lines) > 1 else ['Switched off by the system: none']


def _log_lines(log_entries):
    tail = log_entries[-LOG_TAIL:] if isinstance(log_entries, list) else []
    if not tail:
        return ['Auto-off log: empty']
    return [f'Auto-off log (last {len(tail)}):'] + ['  ' + json.dumps(entry) for entry in tail]


def main(argv=None):
    """Print the `./hx quota` status table, system-off markers, and last 10 log lines."""
    try:
        forecast, autooff, log_entries = load()
        for lines in (_forecast_lines(forecast), _autooff_lines(autooff), _log_lines(log_entries)):
            print('\n'.join(lines))
    except Exception:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
