#!/usr/bin/env python3
"""Per-run event stream (F3). Stdlib only.

<run dir>/events.jsonl holds one JSON object per line:
{v:1, seq, ts, run, type, slice?, attempt?, ...}. type is one of TYPES.
Metadata only; every string value is cut to MAX_STR chars. emit never raises:
an unknown type or a write error returns False and writes nothing.
read(run_dir, after_seq=0, limit=200) returns records with seq > after_seq.
"""
import json
import os
import time

TYPES = ('start', 'attempt', 'steer', 'diag', 'test', 'judge', 'retry', 'error', 'done')
MAX_STR = 500
FILE = 'events.jsonl'


def _cut(value):
    if isinstance(value, str):
        return value[:MAX_STR]
    if isinstance(value, dict):
        return {k: _cut(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_cut(v) for v in value]
    return value


def _last_seq(path):
    last = 0
    for rec in _records(path):
        last = max(last, rec['seq'])
    return last


def _records(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            lines = fh.readlines()
    except (OSError, ValueError):
        return
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        seq = rec.get('seq')
        if isinstance(seq, bool) or not isinstance(seq, int):
            continue
        yield rec


class EventStream:
    """Appends typed records to <run_dir>/events.jsonl; seq continues from the file."""

    def __init__(self, run_dir, run_id):
        self.run_dir = run_dir
        self.run_id = run_id
        self.path = os.path.join(str(run_dir), FILE)
        self.seq = None

    def emit(self, type, **fields):
        try:
            if type not in TYPES:
                return False
            if self.seq is None:
                self.seq = _last_seq(self.path)
            rec = {'v': 1, 'seq': self.seq + 1, 'ts': round(time.time(), 3),
                   'run': _cut(self.run_id), 'type': type}
            for key, value in fields.items():
                if key not in rec:
                    rec[key] = _cut(value)
            line = json.dumps(rec, ensure_ascii=False, default=str) + '\n'
            with open(self.path, 'a', encoding='utf-8') as fh:
                fh.write(line)
            self.seq += 1
            return True
        except Exception:  # noqa: BLE001  F3: emit never raises
            return False


def read(run_dir, after_seq=0, limit=200):
    """Records from <run_dir>/events.jsonl with seq > after_seq, in file order, at most limit."""
    try:
        out = []
        if limit <= 0:
            return out
        for rec in _records(os.path.join(str(run_dir), FILE)):
            if rec['seq'] > after_seq:
                out.append(rec)
                if len(out) >= limit:
                    break
        return out
    except Exception:  # noqa: BLE001  consumers never see an error
        return []
