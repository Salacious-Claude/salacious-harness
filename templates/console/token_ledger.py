"""SQLite-backed token usage ledger for Claude transcripts and route logs. Stdlib only."""
import datetime
import glob
import json
import math
import os
import sqlite3
import threading
import time

_CLAUDE_MODELS = frozenset(('opus', 'sonnet', 'haiku', 'fable'))
_SCAN_INTERVAL_S = 60.0

_SCAN_LOCK = threading.Lock()
_SCAN_RUNNING = False
_LAST_SCAN_START = None
_SCAN_THREAD = None

_UPSERT_MSG = (
    'INSERT INTO messages (key, cwd, ts, input, output, cache_creation, cache_read) '
    'VALUES (?, ?, ?, ?, ?, ?, ?) '
    'ON CONFLICT(key) DO UPDATE SET '
    "cwd = CASE WHEN messages.cwd != '' THEN messages.cwd ELSE excluded.cwd END, "
    'ts = messages.ts, '
    'input = MAX(messages.input, excluded.input), '
    'output = MAX(messages.output, excluded.output), '
    'cache_creation = MAX(messages.cache_creation, excluded.cache_creation), '
    'cache_read = MAX(messages.cache_read, excluded.cache_read)'
)


def _home_dir():
    return os.environ.get('HOME') or os.path.expanduser('~')


def _ledger_dir():
    override = os.environ.get('HARNESS_TOKENS_DIR')
    if override:
        return os.path.expanduser(override)
    return os.path.join(_home_dir(), '.claude', 'harness-tokens')


def _open_db(ledger_dir):
    os.makedirs(ledger_dir, exist_ok=True)
    path = os.path.join(ledger_dir, 'ledger.db')
    conn = sqlite3.connect(path, timeout=5.0)
    try:
        conn.execute('PRAGMA busy_timeout = 5000')
        try:
            conn.execute('PRAGMA journal_mode = WAL')
        except sqlite3.Error:
            pass
        conn.execute(
            'CREATE TABLE IF NOT EXISTS messages ('
            'key TEXT PRIMARY KEY, '
            'cwd TEXT NOT NULL, '
            'ts REAL NOT NULL, '
            'input INTEGER NOT NULL, '
            'output INTEGER NOT NULL, '
            'cache_creation INTEGER NOT NULL, '
            'cache_read INTEGER NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS files ('
            'path TEXT PRIMARY KEY, '
            'offset INTEGER NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS meta ('
            'key TEXT PRIMARY KEY, '
            'value TEXT NOT NULL)'
        )
        conn.commit()
    except Exception:
        conn.close()
        raise
    return conn


def _int_tok(value):
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            return 0
        return int(value)
    return 0


def _parse_ts(value, fallback):
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else fallback
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                dt = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                return dt.timestamp()
            except ValueError:
                return fallback
    return fallback


def _norm_path(path):
    if not isinstance(path, str) or not path:
        return ''
    return os.path.normpath(path)


def _is_ancestor_or_equal(norm_root, norm_cwd):
    if not norm_root or not norm_cwd:
        return False
    if norm_cwd == norm_root:
        return True
    if norm_root == os.sep:
        return norm_cwd.startswith(os.sep)
    return norm_cwd.startswith(norm_root + os.sep)


def _is_claude_model(model):
    if not isinstance(model, str):
        return False
    m = model.strip().lower()
    return m in _CLAUDE_MODELS or m.startswith('claude-')


def _scan_transcript_file(conn, fpath, scan_time):
    try:
        fh = open(fpath, 'rb')
    except OSError:
        return
    with fh:
        try:
            size = os.fstat(fh.fileno()).st_size
        except OSError:
            return
        row = conn.execute('SELECT offset FROM files WHERE path = ?', (fpath,)).fetchone()
        stored_offset = row[0] if row is not None else None
        if stored_offset is not None and size == stored_offset:
            return
        offset = stored_offset if stored_offset is not None else 0
        if size < offset:
            offset = 0
        try:
            fh.seek(offset)
        except OSError:
            return
        rows_to_upsert = []
        new_offset = offset
        while True:
            try:
                raw = fh.readline()
            except OSError:
                break
            if not raw:
                break
            if not raw.endswith(b'\n'):
                break
            new_offset += len(raw)
            text = raw.decode('utf-8', errors='replace').strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get('type') != 'assistant':
                continue
            msg = obj.get('message')
            if not isinstance(msg, dict):
                continue
            usage = msg.get('usage')
            if not isinstance(usage, dict):
                continue
            msg_id = msg.get('id')
            if isinstance(msg_id, bool) or not isinstance(msg_id, (str, int)):
                continue
            key = str(msg_id)
            if not key:
                continue
            raw_cwd = obj.get('cwd')
            cwd = raw_cwd if isinstance(raw_cwd, str) else ''
            ts = _parse_ts(obj.get('timestamp'), scan_time)
            inp = _int_tok(usage.get('input_tokens'))
            out = _int_tok(usage.get('output_tokens'))
            cc = _int_tok(usage.get('cache_creation_input_tokens'))
            cr = _int_tok(usage.get('cache_read_input_tokens'))
            rows_to_upsert.append((key, cwd, ts, inp, out, cc, cr))
        if rows_to_upsert or stored_offset != new_offset:
            if rows_to_upsert:
                conn.executemany(_UPSERT_MSG, rows_to_upsert)
            conn.execute(
                'INSERT INTO files (path, offset) VALUES (?, ?) '
                'ON CONFLICT(path) DO UPDATE SET offset = excluded.offset',
                (fpath, new_offset),
            )
            conn.commit()


def _scan_transcripts(conn, home, scan_time):
    pattern = os.path.join(home, '.claude*', 'projects')
    for proj_dir in sorted(glob.glob(pattern)):
        if not os.path.isdir(proj_dir):
            continue
        for dirpath, dirnames, filenames in os.walk(proj_dir):
            dirnames.sort()
            for name in sorted(filenames):
                if name.endswith('.jsonl'):
                    _scan_transcript_file(conn, os.path.join(dirpath, name), scan_time)


def _scan_route_log(conn, root, scan_time):
    if not isinstance(root, str) or not root:
        return
    log_path = os.path.join(root, '.claude', 'harness', 'state', 'route', 'route_log.jsonl')
    try:
        fh = open(log_path, 'r', encoding='utf-8', errors='replace')
    except OSError:
        return
    norm_root = _norm_path(root)
    rows_to_upsert = []
    with fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            try:
                rec = json.loads(text)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get('event') != 'attempt':
                continue
            if not _is_claude_model(rec.get('writer_model')):
                continue
            run_id = rec.get('run')
            slice_id = rec.get('slice')
            attempt = rec.get('attempt')
            if attempt is None:
                attempt = rec.get('attempt_number')
            if run_id is None or slice_id is None or attempt is None:
                continue
            tokens = rec.get('tokens')
            if not isinstance(tokens, dict):
                continue
            inp = _int_tok(tokens.get('fresh'))
            cr = _int_tok(tokens.get('cached'))
            out = _int_tok(tokens.get('out'))
            cc = 0
            raw_ts = rec.get('ts')
            if raw_ts is None:
                raw_ts = rec.get('timestamp')
            ts = _parse_ts(raw_ts, scan_time)
            key = 'route:' + json.dumps(
                [norm_root, str(run_id), str(slice_id), str(attempt)],
                separators=(',', ':'),
            )
            rows_to_upsert.append((key, root, ts, inp, out, cc, cr))
    if rows_to_upsert:
        conn.executemany(_UPSERT_MSG, rows_to_upsert)
        conn.commit()


def _scan_once_impl(roots, home, ledger_dir):
    scan_time = time.time()
    conn = _open_db(ledger_dir)
    try:
        _scan_transcripts(conn, home, scan_time)
        for root in roots or ():
            _scan_route_log(conn, root, scan_time)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('first_scan_complete', '1') "
            'ON CONFLICT(key) DO UPDATE SET value = excluded.value'
        )
        conn.commit()
    finally:
        conn.close()


def scan_once(roots=()):
    """Synchronously scan Claude transcripts and project route logs into ledger.db."""
    try:
        _scan_once_impl(list(roots) if roots else [], _home_dir(), _ledger_dir())
    except (OSError, sqlite3.Error):
        return None
    return None


_ORIG_SCAN_ONCE = scan_once


def _run_bg_scan(roots_list, home, ledger_dir):
    global _SCAN_RUNNING
    try:
        if scan_once is _ORIG_SCAN_ONCE:
            _scan_once_impl(roots_list, home, ledger_dir)
        else:
            scan_once(roots_list)
    except (OSError, sqlite3.Error):
        pass
    finally:
        with _SCAN_LOCK:
            _SCAN_RUNNING = False


def start_scan(roots=()):
    """Start scan_once in a daemon thread; at most one running and one start per 60s."""
    global _SCAN_RUNNING, _LAST_SCAN_START, _SCAN_THREAD
    try:
        roots_list = list(roots) if roots else []
        home = _home_dir()
        ledger_dir = _ledger_dir()
        now = time.monotonic()
        with _SCAN_LOCK:
            if _SCAN_RUNNING:
                return None
            if _LAST_SCAN_START is not None and (now - _LAST_SCAN_START) < _SCAN_INTERVAL_S:
                return None
            _SCAN_RUNNING = True
            _LAST_SCAN_START = now
        try:
            t = threading.Thread(
                target=_run_bg_scan,
                args=(roots_list, home, ledger_dir),
                name='token-ledger-scan',
                daemon=True,
            )
            t.start()
            with _SCAN_LOCK:
                _SCAN_THREAD = t
        except Exception:
            with _SCAN_LOCK:
                _SCAN_RUNNING = False
            raise
    except (OSError, sqlite3.Error, RuntimeError):
        return None
    return None


def query(roots, week_start):
    """Return lifetime and weekly token totals per root without blocking on a scan."""
    try:
        roots_list = list(roots) if roots else []
        ws = float(week_start)
        ledger_dir = _ledger_dir()
        conn = _open_db(ledger_dir)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'first_scan_complete'"
            ).fetchone()
            complete = bool(row and row[0] == '1')
            rows = conn.execute(
                'SELECT cwd, ts, input, output, cache_creation, cache_read FROM messages'
            ).fetchall()
        finally:
            conn.close()

        start_scan(roots_list)

        stats = {
            r: {'lifetime': 0, 'week': 0, 'week_new': 0, 'week_cached': 0, 'share_pct': None}
            for r in roots_list
        }
        candidates = []
        seen_norm = set()
        for r in roots_list:
            nr = _norm_path(r)
            if nr and nr not in seen_norm:
                seen_norm.add(nr)
                candidates.append((nr, r))
        candidates.sort(key=lambda item: len(item[0]), reverse=True)

        global_week = 0
        for cwd, ts, inp, out, cc, cr in rows:
            total = inp + out + cc + cr
            in_week = ts >= ws
            if in_week:
                global_week += total
            ncwd = _norm_path(cwd)
            matched = None
            if ncwd:
                for nr, orig_r in candidates:
                    if _is_ancestor_or_equal(nr, ncwd):
                        matched = orig_r
                        break
            if matched is not None:
                acc = stats[matched]
                acc['lifetime'] += total
                if in_week:
                    acc['week'] += total
                    acc['week_new'] += inp + out + cc
                    acc['week_cached'] += cr

        for r in roots_list:
            acc = stats[r]
            if global_week > 0:
                acc['share_pct'] = round(acc['week'] / global_week * 100, 1)
            else:
                acc['share_pct'] = None

        return {'complete': complete, 'projects': stats}
    except (OSError, sqlite3.Error):
        return None
