"""Gemini week early notice: a read-only forecast of when the Gemini week allowance reaches the
pause line (spend_guard week_percent) and how much worker work would move off Neon.

Reads week_readings.jsonl (lines {provider, used, asof, ts}, written by spend_guard) and
route_log.jsonl ('attempt' events: writer_model, tokens {fresh, cached, out}, ts). Writes nothing.
"""
import datetime
import json
import math
import os
import time

WEEK_PERCENT = 90          # spend_guard DEFAULTS['week_percent']
NOTICE_PERCENT = 80
NOTICE_WINDOW_H = 24
MAX_LINE = 1 << 20


def _num(value):
    """A finite int/float (not bool) as float, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _ts(value):
    """Epoch seconds from a number or an ISO 8601 string, else None."""
    num = _num(value)
    if num is not None:
        return num
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def _records(path):
    """Yield the dict lines of a jsonl file; skip malformed lines; nothing for a missing file."""
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as stream:
            for line in stream:
                if len(line) > MAX_LINE or not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except (OSError, TypeError, ValueError):
        return


def forecast(readings, now, window_h=24, line=90):
    """Linear forecast of the Gemini week reading. None without at least 2 readings after the last
    reset spanning at least 1 h with a rate above 0; else {rate_per_h, eta_line, eta_100}."""
    points = []
    for rec in readings or []:
        if not isinstance(rec, dict) or rec.get('provider') != 'gemini':
            continue
        used, ts = _num(rec.get('used')), _num(rec.get('ts'))
        if used is None or ts is None or not now - window_h * 3600 <= ts <= now:
            continue
        points.append((ts, used))
    points.sort(key=lambda p: p[0])
    start = 0
    for i in range(1, len(points)):
        if points[i][1] < points[i - 1][1]:      # a drop in used is a week reset
            start = i
    points = points[start:]
    if len(points) < 2 or points[-1][0] - points[0][0] < 3600:
        return None
    n = len(points)
    mean_t = sum(t for t, _ in points) / n
    mean_u = sum(u for _, u in points) / n
    var = sum((t - mean_t) ** 2 for t, _ in points)
    if var <= 0:
        return None
    slope = sum((t - mean_t) * (u - mean_u) for t, u in points) / var
    rate = slope * 3600
    if not rate > 0:
        return None
    last_ts, last_used = points[-1]
    eta_line = None if last_used > line else last_ts + (line - last_used) / rate * 3600
    eta_100 = last_ts + max(0.0, 100 - last_used) / rate * 3600
    return {'rate_per_h': rate, 'eta_line': eta_line, 'eta_100': eta_100}


def neon_share(route_log_path, now, days=7):
    """Token-weighted share (0..1) of worker 'attempt' events in the last `days` days that ran on Neon."""
    total = neon = 0.0
    for rec in _records(route_log_path):
        if rec.get('event') != 'attempt':
            continue
        if 'role' in rec and rec.get('role') != 'worker':
            continue
        ts = _ts(rec.get('ts'))
        if ts is None or not now - days * 86400 <= ts <= now:
            continue
        tokens = rec.get('tokens') if isinstance(rec.get('tokens'), dict) else {}
        weight = sum(max(0.0, _num(tokens.get(k)) or 0.0) * w
                     for k, w in (('fresh', 1.0), ('out', 1.0), ('cached', .1)))
        if weight <= 0:
            continue
        model = rec.get('writer_model') if rec.get('writer_model') is not None else rec.get('model')
        total += weight
        if isinstance(model, str) and model.strip().lower() == 'neon':
            neon += weight
    return neon / total if total > 0 else 0.0


def _gemini_line(default, now):
    """provider_week.gemini_line(default), or default when the module is missing or broken; never raises."""
    try:
        import provider_week
        line = provider_week.gemini_line(default, now=now)
        return default if _num(line) is None else line
    except Exception:
        return default


def notice(guard, now=None, cfg=None):
    """{used, line, forecast, neon_share} while gemini_notice_percent <= used <= the Gemini week line, else None."""
    cfg = cfg if cfg is not None else {}
    notice_percent = cfg.get('gemini_notice_percent', NOTICE_PERCENT)
    window_h = cfg.get('gemini_notice_window_h', NOTICE_WINDOW_H)
    now = time.time() if now is None else now
    try:
        reading = guard.gemini_week()
    except Exception:
        return None
    used = _num(reading.get('used')) if isinstance(reading, dict) else None
    if used is None:
        return None
    config = getattr(guard, 'config', None)
    line = config.get('week_percent', WEEK_PERCENT) if isinstance(config, dict) else WEEK_PERCENT
    line = _gemini_line(line, now)
    if not notice_percent <= used <= line:
        return None
    readings = list(_records(os.path.join(str(guard.directory), 'week_readings.jsonl')))
    route_log = os.path.join(str(guard.root), '.claude', 'harness', 'state', 'route', 'route_log.jsonl')
    return {'used': used, 'line': line,
            'forecast': forecast(readings, now, window_h=window_h, line=line),
            'neon_share': neon_share(route_log, now)}


def _hours(value):
    return '%.1f' % value if value < 9.95 else '%d' % round(value)


def text(n):
    """One line (no newline) for the notice dict n."""
    head = 'GEMINI WEEK %d%%: ' % round(n['used'])
    fc = n.get('forecast')
    line = n['line']
    if fc is None:
        body = 'pause line %d%%, no forecast' % round(line)
    else:
        rate = fc['rate_per_h']
        used = n['used']
        to_100 = '100%% in ~%s h' % _hours(max(0.0, 100 - used) / rate)
        if fc.get('eta_line') is None or used > line:
            body = 'pause line %d%% reached (%s)' % (round(line), to_100)
        else:
            body = 'pause line %d%% in ~%s h (%s)' % (round(line), _hours((line - used) / rate), to_100)
    share = '~%d%% of last-7-day worker tokens ran on Neon and would move to the neon_paused row (Sol/Opus)' % round(
        100 * (n.get('neon_share') or 0.0))
    return (head + body + '; ' + share).replace('\n', ' ')
