#!/usr/bin/env python3
"""Queue ETA: ETA parsing, run-time history and HRRN pick with a skip cap (design:
docs/specs/2026-12-16-queue-eta-design.md). Pure stdlib; the queue directory and clock values come in as
arguments, so the scoring functions never read the clock themselves."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import statistics
import tempfile

HISTORY_FILE = 'history.jsonl'
HISTORY_LOCK = '.history.lock'
_ETA_RE = re.compile(r'^(\d+(?:\.\d+)?|\.\d+)\s*([smh]?)$')
_UNIT = {'s': 1, 'm': 60, 'h': 3600, '': 60}


def parse_eta(text):
    """'90s', '5m', '2h' or a bare number (minutes) -> whole seconds. ValueError on a bad value or <= 0."""
    if text is None or isinstance(text, bool):
        raise ValueError(f'bad ETA: {text!r}')
    match = _ETA_RE.match(str(text).strip().lower())
    if not match:
        raise ValueError(f'bad ETA: {text!r} (use a number with s, m or h; a bare number means minutes)')
    seconds = int(round(float(match.group(1)) * _UNIT[match.group(2)]))
    if seconds <= 0:
        raise ValueError(f'ETA must be > 0: {text!r}')
    return seconds


def _cmdline(cmd):
    if isinstance(cmd, (list, tuple)):
        return shlex.join(str(part) for part in cmd)
    return str(cmd)


def history_key(project, cmd):
    """Stable key for a project path plus a command (argv list or string)."""
    return f'{project}\t{_cmdline(cmd)}'


@contextmanager
def _locked(directory):
    with (Path(directory) / HISTORY_LOCK).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _parse(line):
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) else None


def append_history(directory, project, cmd, seconds, at, keep=20):
    """Append one finished run to <directory>/history.jsonl; keep only the last `keep` entries of its key."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    key = history_key(project, cmd)
    record = {'key': key, 'project': str(project), 'cmd': _cmdline(cmd), 'seconds': seconds, 'at': at}
    path = directory / HISTORY_FILE
    with _locked(directory):
        try:
            lines = path.read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        lines = [line for line in lines if line.strip()]
        lines.append(json.dumps(record, sort_keys=True))
        own = [i for i, line in enumerate(lines) if (_parse(line) or {}).get('key') == key]
        drop = set(own[:-keep]) if keep > 0 else set(own)
        kept = [line for i, line in enumerate(lines) if i not in drop]
        fd, tmp = tempfile.mkstemp(dir=directory, prefix='.history.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(''.join(line + '\n' for line in kept))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def history_seconds(directory, project, cmd):
    """Recorded run times (seconds, oldest first) for this project and command; [] when none or unreadable."""
    key = history_key(project, cmd)
    try:
        lines = (Path(directory) / HISTORY_FILE).read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    out = []
    for line in lines:
        entry = _parse(line)
        if not entry or entry.get('key') != key:
            continue
        seconds = entry.get('seconds')
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
            continue
        out.append(seconds)
    return out


def effective_eta(declared_s, history, default_s):
    """(eta_s, source): max of declared and history median when both exist, either one alone, else default."""
    median = statistics.median(history) if history else None
    if declared_s is not None and median is not None:
        return max(declared_s, median), 'max'
    if declared_s is not None:
        return declared_s, 'declared'
    if median is not None:
        return median, 'history'
    return default_s, 'default'


def score(waited_s, eta_s):
    """Highest response ratio next: (waited + eta) / eta."""
    return (waited_s + eta_s) / eta_s


def _queued(ticket, now):
    """Enqueue epoch: cpu_lease/gpu_lease tickets carry 'queued_at'; 't' is accepted too."""
    value = ticket.get('queued_at', ticket.get('t'))
    return now if value is None else value


def _eta(ticket, default_eta_s):
    eta = ticket.get('eta_s')
    return eta if eta is not None and eta > 0 else default_eta_s


def is_paused(ticket):
    """A paused GPU job waiting to resume: its ticket names the requester it stepped aside for."""
    return ticket.get('resume_after') is not None


def _choose(tickets, now, max_skip_s, default_eta_s):
    """(index, why) of the next candidate, or (None, None) for an empty queue."""
    # A paused ticket waits while its requester still waits, then goes before every other ticket. A requester
    # that is itself paused was granted once, so it no longer holds back the job that stepped aside for it.
    normal = [i for i, ticket in enumerate(tickets) if not is_paused(ticket)]
    waiting = {tickets[i].get('id') for i in normal}
    for i, ticket in enumerate(tickets):
        if is_paused(ticket) and ticket['resume_after'] not in waiting:
            return i, 'resume'
    if not normal:
        return None, None
    if tickets[normal[0]].get('eta_s') is None:
        return normal[0], 'legacy head'
    eligible = [i for i in normal if tickets[i].get('eta_s') is not None]
    for i in eligible:
        skipped_at = tickets[i].get('skipped_at')
        if skipped_at is not None and now - skipped_at > max_skip_s:
            return i, 'skip cap'
    best, best_score = None, None
    for i in eligible:
        value = score(now - _queued(tickets[i], now), _eta(tickets[i], default_eta_s))
        if best_score is None or value > best_score:
            best, best_score = i, value
    return best, 'highest score'


def pick(tickets, now, max_skip_s, default_eta_s):
    """The ticket dict to grant next (see design doc), or None for an empty queue."""
    index, _ = _choose(tickets, now, max_skip_s, default_eta_s)
    return None if index is None else tickets[index]


def mark_skipped(tickets, granted, now):
    """In place: every ticket queued before `granted` gets skipped += 1 and skipped_at = now if unset.
    `granted` is the granted ticket dict (matched by identity, then by id) or its list index."""
    if isinstance(granted, int) and not isinstance(granted, bool):
        index = granted
    else:
        index = next((i for i, ticket in enumerate(tickets) if ticket is granted), None)
        if index is None and isinstance(granted, dict):
            index = next((i for i, ticket in enumerate(tickets) if ticket.get('id') == granted.get('id')), None)
    if index is None:
        return
    for ticket in tickets[:index]:
        ticket['skipped'] = (ticket.get('skipped') or 0) + 1
        if ticket.get('skipped_at') is None:
            ticket['skipped_at'] = now


def annotate(tickets, now, max_skip_s, default_eta_s):
    """Copies of the tickets with wait_s, score, next and why, for status output. Inputs are not mutated."""
    index, reason = _choose(tickets, now, max_skip_s, default_eta_s)
    out = []
    head = next((i for i, ticket in enumerate(tickets) if not is_paused(ticket)), None)
    for i, ticket in enumerate(tickets):
        row = dict(ticket)
        row['wait_s'] = now - _queued(ticket, now)
        paused = is_paused(ticket)
        eligible = not paused and (ticket.get('eta_s') is not None or i == head)
        row['score'] = score(row['wait_s'], _eta(ticket, default_eta_s)) if eligible else None
        row['next'] = i == index
        row['why'] = reason if i == index else (
            'waits (paused)' if paused else 'waits' if eligible else 'waits (no eta)')
        out.append(row)
    return out
