#!/usr/bin/env python3
"""Per-run steer queue (F5). Stdlib only.

The queue file is <run_dir>/steer.jsonl, one JSON object per line ({"text": ...}),
separated strictly by LF. At most MAX_PENDING entries may be pending at once; a
further add is refused with steer.jsonl left unchanged. add is also refused when
run_dir does not exist or run_dir/report.json exists without partial: true.
Every write uses a temp file in run_dir followed by os.replace. This module
never touches events.jsonl or route_log.jsonl.
Public: add(run_dir, text), take(run_dir), clear(run_dir), cli(state, argv).
"""
import json
import os
import tempfile

MAX_PENDING = 5
QUEUE_FILE = 'steer.jsonl'
REPORT_FILE = 'report.json'


def _queue_path(run_dir):
    return os.path.join(run_dir, QUEUE_FILE)


def _is_final(run_dir):
    """True when <run_dir>/report.json exists and does not have partial: true."""
    path = os.path.join(run_dir, REPORT_FILE)
    if not os.path.exists(path):
        return False
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            report = json.load(fh)
    except (OSError, ValueError):
        return True
    return not (isinstance(report, dict) and report.get('partial') is True)


def _parse(data):
    """Return pending texts in file order, splitting JSONL records only on LF."""
    texts = []
    for raw in data.split('\n'):
        line = raw.strip(' \t\r')
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get('text'), str):
            texts.append(obj['text'])
    return texts


def _read(run_dir):
    try:
        with open(_queue_path(run_dir), 'r', encoding='utf-8', newline='\n') as fh:
            return fh.read()
    except FileNotFoundError:
        return ''


def _write_atomic(run_dir, data):
    """Write data to <run_dir>/steer.jsonl via a temp file in run_dir, then os.replace."""
    fd, tmp = tempfile.mkstemp(prefix='.steer.', suffix='.tmp', dir=run_dir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, _queue_path(run_dir))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def add(run_dir, text):
    """Append one pending entry to <run_dir>/steer.jsonl. Returns (ok, message)."""
    if not isinstance(text, str) or not text.strip():
        return False, 'steer text is empty'
    if not run_dir or not isinstance(run_dir, (str, os.PathLike)):
        return False, 'run dir does not exist: %r' % (run_dir,)
    run_dir = os.fspath(run_dir)
    if not os.path.isdir(run_dir):
        return False, 'run dir does not exist: %s' % run_dir
    if _is_final(run_dir):
        return False, 'run is final (report.json is not partial): %s' % run_dir
    try:
        data = _read(run_dir)
    except (OSError, UnicodeDecodeError) as err:
        return False, 'cannot read steer queue: %s' % err
    pending = _parse(data)
    if len(pending) >= MAX_PENDING:
        return False, 'steer queue full: %d pending (max %d)' % (len(pending), MAX_PENDING)
    if data and not data.endswith('\n'):
        data += '\n'
    data += json.dumps({'text': text}, ensure_ascii=False) + '\n'
    try:
        _write_atomic(run_dir, data)
    except OSError as err:
        return False, 'cannot write steer queue: %s' % err
    return True, 'queued steer (%d/%d pending)' % (len(pending) + 1, MAX_PENDING)


def take(run_dir):
    """Return pending texts in add order and atomically remove them; [] when no queue."""
    if not run_dir or not isinstance(run_dir, (str, os.PathLike)):
        return []
    run_dir = os.fspath(run_dir)
    if not os.path.isdir(run_dir):
        return []
    path = _queue_path(run_dir)
    if not os.path.exists(path):
        return []
    fd, claimed = tempfile.mkstemp(prefix='.steer.', suffix='.take', dir=run_dir)
    os.close(fd)
    try:
        try:
            os.replace(path, claimed)
        except FileNotFoundError:
            return []
        with open(claimed, 'r', encoding='utf-8', newline='\n') as fh:
            return _parse(fh.read())
    finally:
        try:
            os.unlink(claimed)
        except OSError:
            pass


def clear(run_dir):
    """Remove the steer queue so nothing is pending; no error when steer.jsonl is absent."""
    if not run_dir or not isinstance(run_dir, (str, os.PathLike)):
        return
    try:
        os.unlink(_queue_path(os.fspath(run_dir)))
    except (FileNotFoundError, NotADirectoryError):
        pass


def cli(state, argv):
    """Resolve RUN under state dir and queue text; returns (exit_code, message)."""
    try:
        if not isinstance(argv, (list, tuple)) or len(argv) != 2:
            return 2, 'usage: route steer RUN TEXT'
        run, text = argv
        if (not isinstance(run, str) or not run or run.startswith('-')
                or run in ('.', '..') or os.sep in run or '/' in run
                or (os.altsep and os.altsep in run)):
            return 2, 'usage: route steer RUN TEXT (invalid run: %r)' % (run,)
        if not isinstance(text, str) or not text.strip():
            return 2, 'usage: route steer RUN TEXT (text is empty)'
        if not state or not isinstance(state, (str, os.PathLike)):
            return 2, 'invalid state dir: %r' % (state,)
        run_dir = os.path.join(os.fspath(state), 'runs', run)
        ok, message = add(run_dir, text)
        return (0 if ok else 2), message
    except Exception as err:  # noqa: BLE001
        return 2, 'steer failed: %s' % err
