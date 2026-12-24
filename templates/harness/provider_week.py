#!/usr/bin/env python3
"""Read-only Gemini and Codex weekly quota readers, the Gemini week line override and writer-order balancing.

Stdlib only; never invokes external CLIs and never reads login or token files.
"""
import datetime
import glob
import json
import math
import os
import re
import tempfile
import time

CAP_FILE = 'gemini_cap.json'
DEFAULT_MAX_AGE = 21600
CODEX_SCAN_FILES = 5
CODEX_TAIL_BYTES = 256 * 1024
_WEEK_RE = re.compile(r'week', re.I)


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _parse_ts(value):
    ts = _finite(value)
    if ts is not None:
        return ts
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith(('Z', 'z')):
        raw = raw[:-1] + '+00:00'
    try:
        dt = datetime.datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return _finite(dt.timestamp())
    except (ValueError, OSError, OverflowError):
        return None


def _read_tail_bounded(path, max_bytes):
    try:
        with open(path, 'rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            start = max(0, size - max_bytes)
            boundary = True
            if start:
                stream.seek(start - 1)
                boundary = stream.read(1) == b'\n'
            stream.seek(start)
            data = stream.read(max_bytes)
        if start and not boundary:
            data = data.partition(b'\n')[2]
        return data
    except (OSError, TypeError, ValueError):
        return None


def gemini_plan_paths(harness_dir=None):
    """HARNESS_GEMINI_PLAN_CACHE if set, else this harness's state/gemini/plan.tsv plus
    ~/*/.claude/harness/state/gemini/plan.tsv (deduplicated by realpath)."""
    env = os.environ.get('HARNESS_GEMINI_PLAN_CACHE')
    if env:
        return [env]
    base = os.fspath(harness_dir) if harness_dir is not None else os.path.dirname(os.path.abspath(__file__))
    own = os.path.join(base, 'state', 'gemini', 'plan.tsv')
    pattern = os.path.join(os.path.expanduser('~'), '*', '.claude', 'harness', 'state', 'gemini', 'plan.tsv')
    seen = set()
    out = []
    for path in [own] + sorted(glob.glob(pattern)):
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            out.append(path)
    return out


def gemini_week(paths=None, now=None, max_age=DEFAULT_MAX_AGE):
    """Return {'used': float, 'asof': mtime, 'resets': str} from the newest plan.tsv cache,
    or None when missing, unparsable or stale."""
    if paths is None:
        candidates = gemini_plan_paths()
    elif isinstance(paths, (str, os.PathLike)):
        candidates = [os.fspath(paths)]
    else:
        candidates = list(paths)
    newest_path = None
    newest_mtime = None
    for path in candidates:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if newest_mtime is None or mtime > newest_mtime:
            newest_mtime = mtime
            newest_path = path
    if newest_path is None:
        return None
    current = time.time() if now is None else now
    if max_age is not None and current - newest_mtime > max_age:
        return None
    try:
        with open(newest_path, 'r', encoding='utf-8', errors='replace') as stream:
            text = stream.read()
    except OSError:
        return None
    best = None
    for line in text.splitlines():
        parts = line.split('\t')
        if len(parts) != 4:
            continue
        pct = parts[2].strip()
        if not pct.endswith('%'):
            continue
        try:
            remaining = _finite(float(pct[:-1]))
        except ValueError:
            continue
        if remaining is None:
            continue
        label = parts[1].strip()
        if not _WEEK_RE.search(label):
            continue
        used = max(0.0, min(100.0, 100.0 - remaining))
        resets = parts[3].strip()
        if best is None or used > best['used']:
            best = {'used': float(used), 'asof': float(newest_mtime), 'resets': resets}
    return best


def _cap_path():
    """gemini_cap.json in HARNESS_QUOTA_DIR if set, else in ~/.claude/harness-quota (the rule of the console's
    state_dir, copied: harness code does not import console modules)."""
    folder = os.environ.get('HARNESS_QUOTA_DIR') or os.path.join(os.path.expanduser('~'), '.claude', 'harness-quota')
    return os.path.join(folder, CAP_FILE)


def read_cap(now=None):
    """Return the active Gemini week override {'percent': number, 'until': epoch}, or None when the file is
    missing, unreadable, malformed, out of range or expired. templates/console/quota_autooff.py has the same check."""
    try:
        with open(_cap_path(), 'r', encoding='utf-8') as stream:
            raw = json.load(stream)
        if not isinstance(raw, dict):
            return None
        percent, until = raw.get('percent'), raw.get('until')
        if _finite(percent) is None or _finite(until) is None:
            return None
    except (OSError, ValueError, OverflowError, RecursionError):
        return None
    current = time.time() if now is None else now
    if not 1 <= percent <= 100 or until <= current:
        return None
    return {'percent': percent, 'until': until}


def gemini_line(default, now=None):
    """The Gemini week line: the override percent while one is active, else default."""
    cap = read_cap(now)
    return default if cap is None else cap['percent']


def write_cap(percent, until):
    """Write the override file atomically."""
    path = _cap_path()
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=CAP_FILE + '.', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'percent': percent, 'until': until}, stream)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def clear_cap():
    """Remove the override file; an absent file is fine."""
    try:
        os.unlink(_cap_path())
    except FileNotFoundError:
        pass


def _pick_codex_used(limits):
    primary = limits.get('primary') if isinstance(limits.get('primary'), dict) else None
    secondary = limits.get('secondary') if isinstance(limits.get('secondary'), dict) else None
    p_used = _finite(primary.get('used_percent')) if primary else None
    s_used = _finite(secondary.get('used_percent')) if secondary else None
    if p_used is not None and s_used is not None:
        pw = _finite(primary.get('window_minutes'))
        sw = _finite(secondary.get('window_minutes'))
        if pw is not None and sw is not None:
            return p_used if pw > sw else s_used
        return s_used
    if s_used is not None:
        return s_used
    if p_used is not None:
        return p_used
    return None


def codex_week(home=None, now=None, max_age=DEFAULT_MAX_AGE):
    """Return {'used': float, 'asof': ts} from the newest payload.rate_limits record across
    the 5 newest $CODEX_HOME/sessions/*/*/*/*.jsonl (tail 256 KB each), or None."""
    base = os.fspath(home) if home is not None else (
        os.environ.get('CODEX_HOME') or os.path.expanduser('~/.codex')
    )
    bases = [base]
    if home is None and not os.environ.get('CODEX_HOME'):
        # Owner bug 2026-12-18: the Windows Codex (desktop app, editor extension) logs to C:\\Users\\<u>\\.codex;
        # reading only WSL's ~/.codex showed its older 41% while the account was at 100% week.
        bases += sorted(glob.glob(os.environ.get('HX_CODEX_WIN_GLOB', '/mnt/c/Users/*/.codex')))
    stamps = []
    for b in bases:
        for path in glob.glob(os.path.join(b, 'sessions', '*', '*', '*', '*.jsonl')):
            try:
                stamps.append((os.path.getmtime(path), path))
            except OSError:
                continue
    stamps.sort(reverse=True)
    best = None
    for mtime, path in stamps[:CODEX_SCAN_FILES]:
        data = _read_tail_bounded(path, CODEX_TAIL_BYTES)
        if not data:
            continue
        for line in reversed(data.splitlines()):
            if b'"rate_limits"' not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict):
                continue
            payload = record.get('payload')
            if not isinstance(payload, dict):
                continue
            limits = payload.get('rate_limits')
            if not isinstance(limits, dict):
                continue
            used = _pick_codex_used(limits)
            if used is None:
                continue
            ts = _parse_ts(record.get('timestamp'))
            if ts is None:
                ts = float(mtime)
            if best is None or ts > best['asof']:
                best = {'used': used, 'asof': ts}
    if best is None:
        return None
    current = time.time() if now is None else now
    if max_age is not None and current - best['asof'] > max_age:
        return None
    return best


def first_writer(neon, sol):
    """Return 'sol' only when both readings are numbers and sol < neon, else 'neon'."""
    n = _finite(neon)
    s = _finite(sol)
    if n is not None and s is not None and s < n:
        return 'sol'
    return 'neon'


def balanced_cells(cells, first='neon', neon_paused=False):
    """Return a new list of (model, effort) cells adjusted for neon_paused or first='sol'."""
    items = [tuple(c) for c in cells]
    if not items:
        return []
    if neon_paused:
        pad = ('sol', items[0][1])
        out = [c for c in items if c[0] != 'neon']
        while len(out) < 3:
            out.append(pad)
        return out
    models = {c[0] for c in items}
    if first == 'sol' and 'neon' in models and 'sol' in models:
        swap = {'neon': 'sol', 'sol': 'neon'}
        return [(swap[c[0]], c[1]) if c[0] in swap else c for c in items]
    return items
