"""Recover a project's unfinished work after a kernel boot change."""

from collections.abc import Mapping
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time


DEFAULT_RECENT_H = 12
GPU_RELAUNCH_LINE = 'A lost local GPU job is relaunched only with ./hx gpu run -- <cmd>; nothing reruns by itself.'


def boot_id(path='/proc/sys/kernel/random/boot_id'):
    """Return the kernel boot ID, or an empty string if it cannot be read."""
    try:
        return Path(path).read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError):
        return ''


def boot_time(path='/proc/uptime', *, now=None):
    """Return the kernel boot unix timestamp from procfs uptime, or now if unreadable."""
    current = time.time() if now is None else now
    try:
        uptime = float(Path(path).read_text(encoding='utf-8').split()[0])
    except (OSError, UnicodeError, ValueError, IndexError):
        return current
    return current - uptime


def _state_path(state_dir):
    return Path(os.environ.get('HARNESS_STATE_DIR') or state_dir)


def _read_json(path):
    try:
        with path.open(encoding='utf-8') as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path, data):
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, indent=1)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _live_runs(route_runs_dir):
    for path in sorted(Path(route_runs_dir).glob('*/report.json')):
        if path.is_symlink() or path.parent.is_symlink():
            continue
        report = _read_json(path)
        if report.get('partial') is True and report.get('status') in ('running', 'paused'):
            yield path, report


def _run_summary(live_runs):
    return [{'id': path.parent.name, 'request': (report.get('request') or '')[:80]}
            for path, report in live_runs]


def _interrupt(live_runs, now):
    for path, report in live_runs:
        _write_json(path, dict(report, status='interrupted', interrupted_at=now,
                               was_status=report['status']))


def mark_interrupted(route_runs_dir, *, now=None):
    """Mark partial running or paused route reports and return their summaries."""
    live_runs = list(_live_runs(route_runs_dir))
    _interrupt(live_runs, time.time() if now is None else now)
    return _run_summary(live_runs)


def _running_codex_ids(codex_tasks):
    if isinstance(codex_tasks, Mapping):
        tasks = codex_tasks.items()
    else:
        tasks = ((None, task) for task in (codex_tasks or ()))
    ids = []
    for key, task in tasks:
        if isinstance(task, Mapping) and task.get('state') == 'RUNNING':
            task_id = task.get('id', key)
            if task_id is not None:
                ids.append(task_id)
    return sorted(ids)


def _is_recent(path, cutoff):
    try:
        return path.stat().st_mtime >= cutoff
    except OSError:
        return False


def lost_work(report):
    """Return True when a crash report has unfinished work worth resuming."""
    if not isinstance(report, Mapping):
        return False
    return bool(
        report.get('turn_busy')
        or report.get('route_runs')
        or report.get('codex_tasks')
        or report.get('background_tasks')
    )


def detect(state_dir, boot_id, turn_state, codex_tasks, *, now=None, background_tasks=(),
           boot_time=None, recent_h=DEFAULT_RECENT_H):
    """Record a new boot and return its crash report once, if work was live.

    Pass the pre-reset turn state, the unswept Codex tasks, and any background shell IDs.
    """
    if not boot_id:
        return None
    state = _state_path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    lock = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _detect(state, boot_id, turn_state, codex_tasks,
                       time.time() if now is None else now, background_tasks,
                       boot_time, recent_h)
    finally:
        os.close(lock)


def _detect(state, boot_id, turn_state, codex_tasks, now, background_tasks, boot_time, recent_h):
    boot_path = state / 'boot.json'
    previous = _read_json(boot_path).get('boot_id')
    if previous == boot_id:
        return None

    report_path = state / 'crash_report.json'
    report = None
    if previous:
        live_runs = list(_live_runs(state / 'route' / 'runs'))
        saved = _read_json(report_path)
        if saved.get('boot_id') == boot_id:
            # Retry an interrupted recovery without losing the runs already marked.
            report = saved
            ids = ({run['id'] for run in report.get('route_runs') or ()}
                   | set(report.get('stale_runs') or ()))
            live_runs = [(path, data) for path, data in live_runs if path.parent.name in ids]
        else:
            turn_busy = (turn_state or '').split()[:1] == ['busy']
            task_ids = _running_codex_ids(codex_tasks)
            bg_tasks = list(background_tasks or ())
            ref_time = now if boot_time is None else boot_time
            window_h = DEFAULT_RECENT_H if recent_h is None else recent_h
            cutoff = ref_time - float(window_h) * 3600
            recent_runs, stale_ids = [], []
            for path, data in live_runs:
                if _is_recent(path, cutoff):
                    recent_runs.append((path, data))
                else:
                    stale_ids.append(path.parent.name)
            if turn_busy or live_runs or task_ids or bg_tasks:
                report = dict(boot_id=boot_id, interrupted_at=now, turn_busy=turn_busy,
                              route_runs=_run_summary(recent_runs), stale_runs=stale_ids,
                              codex_tasks=task_ids, background_tasks=bg_tasks)
                _write_json(report_path, report)
        if report is not None:
            _interrupt(live_runs, report['interrupted_at'])
    if report is None:
        report_path.unlink(missing_ok=True)
    _write_json(boot_path, dict(boot_id=boot_id, seen_at=now))
    return report


def note(report, checkpoint_heading):
    """Format the recovery report for SessionStart or status."""
    if not report:
        return ''
    lines = ['CRASH RECOVERED', 'Turn was busy: ' + ('yes' if report.get('turn_busy') else 'no')]
    for run in report.get('route_runs') or ():
        lines.append(f"Interrupted route run {run['id']}: {run['request'][:80]}")
    stale = report.get('stale_runs')
    if stale:
        lines.append(f'Stale route runs marked interrupted: {len(stale)}')
    if report.get('codex_tasks'):
        lines.append('Codex tasks: ' + ', '.join(report['codex_tasks']))
    if report.get('background_tasks'):
        lines.append('Background shell tasks killed: ' + ', '.join(report['background_tasks']))
    if checkpoint_heading:
        lines.append('Last checkpoint: ' + checkpoint_heading)
    if lost_work(report):
        lines.append(GPU_RELAUNCH_LINE)
    return '\n'.join(lines)


def stored(state_dir):
    """Return the saved crash report for status, if one exists."""
    return _read_json(_state_path(state_dir) / 'crash_report.json') or None
