#!/usr/bin/env python3
"""Machine-wide FIFO admission for local GPU jobs."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import logging
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import NamedTuple

import disk_guard
import gpu_watchdog
import queue_eta


DEFAULTS = {
    'gpu_poll_s': 5,
    'gpu_total_mib': 16384,
    'gpu_busy_mib': 3000,
    'gpu_busy_util': 50,
    'gpu_yield_grace_s': 5,
    'queue_max_skip_min': 60,
    'gpu_default_eta_min': 60,
    'gpu_pause_cost_min': 2,
    'gpu_pause_declare_min': 30,
    'gpu_pause_max': 3,
    'gpu_pause_min_run_min': 10,
}
YIELD = 'yield'
EXIT_PAUSED = 75
_PAUSE_HELP = '''Say whether the job can step aside for a shorter one:
  ./hx gpu run --pausable [--pause-cost T] -- cmd    the job can checkpoint (T = save plus reload time)
  ./hx gpu run --no-pause "WHY" -- cmd               the job cannot checkpoint, and why
Job contract for --pausable:
  - HX_PAUSE_FILE names a path that does not exist at start. Between steps, check whether it exists;
    if it does, save a checkpoint and exit with code 75.
  - On resume the same command runs again with HX_RESUME=1: load the checkpoint. It is unset on the first run.
  - A job that ignores the file keeps running; nothing is killed for it.'''
LOG = logging.getLogger(__name__)
_MAPS_WARNED = []
PROC = Path('/proc')


class Process(NamedTuple):
    start_time: int
    pgid: int
    state: str


def _process(pid):
    try:
        stat = (PROC / str(pid) / 'stat').read_text(encoding='utf-8', errors='replace')
        fields = stat.rsplit(')', 1)[1].split()
        return Process(int(fields[19]), int(fields[2]), fields[0])
    except (OSError, IndexError, ValueError):
        return None


def _boot_id():
    return (PROC / 'sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()


def _read_maps(pid):
    return (PROC / str(pid) / 'maps').read_text(encoding='utf-8', errors='replace')


def _read_smi(fields):
    result = subprocess.run(
        ['nvidia-smi', f'--query-gpu={fields}', '--format=csv,noheader,nounits'],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=8,
    )
    return result.stdout


def _smi_values(read_smi, fields):
    columns = fields.split(',')
    try:
        values = read_smi(fields).splitlines()[0].split(',')
        if len(values) != len(columns):
            raise ValueError('unexpected column count')
    except (OSError, subprocess.SubprocessError, AttributeError, IndexError, ValueError) as exc:
        LOG.warning('GPU probe %s failed: %s', fields, exc)
        return (None,) * len(columns)

    result = []
    for field, value in zip(columns, values):
        try:
            result.append(int(value))
        except ValueError:
            LOG.warning('GPU probe %s failed: %s', field, value.strip())
            result.append(None)
    return result


def _external_pids(holders, read_maps):
    groups = {holder['pgid'] for holder in holders}
    external = []
    failed = denied = 0
    try:
        for entry in PROC.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            process = _process(pid) if groups else None
            if process is not None and process.pgid in groups:
                continue
            try:
                maps = read_maps(pid) or ''
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                # bug 20261210-144440-VoiceCloner: other users' (root) processes are unreadable by design; counting
                # them warned on every watchdog sample into the job's stderr. Expected, so debug only.
                denied += 1
                continue
            except OSError:
                failed += 1
                continue
            if 'libcuda' in maps or 'libnvidia' in maps:
                external.append(pid)
    except OSError as exc:
        LOG.warning('GPU proc maps probe failed: %s', exc)
    if denied:
        LOG.debug('GPU proc maps probe: %d process maps not readable (permission)', denied)
    if failed and not _MAPS_WARNED:
        _MAPS_WARNED.append(failed)    # once per process: the watchdog samples every few seconds
        LOG.warning('GPU proc maps probe could not read %d process maps', failed)
    return sorted(external)


def _atomic_write(path, state):
    fd, name = tempfile.mkstemp(prefix='.state-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(state, out)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _is_yield(entry):
    """Lease class of a ticket or holder; entries without the field (older state files) are normal."""
    return entry.get('lease_class', 'normal') == YIELD


def _ran_s(holder, now):
    """Run time over all segments: ran_s holds the segments before a pause (absent = none)."""
    return holder.get('ran_s', 0) + (now - holder['granted_at'])


def _is_overrun(holder, now):
    eta_s = holder.get('eta_s')
    granted_at = holder.get('granted_at')
    return bool(eta_s is not None and eta_s > 0 and granted_at is not None and _ran_s(holder, now) > 2 * eta_s)


def _pause_row(row):
    """Status flags of a pausable job's row; other rows stay as they are."""
    if row.get('pausable'):
        row['pause_asked'] = row.get('pause_for') is not None
        row['paused'] = queue_eta.is_paused(row)
    return row


def _fmt_eta(seconds):
    s = int(round(seconds))
    if s >= 3600 and s % 3600 == 0:
        return f'{s // 3600}h'
    if s >= 60 and s % 60 == 0:
        return f'{s // 60}m'
    return f'{s}s'


class LeaseQueue:
    def __init__(self, directory, config, read_maps, read_smi):
        self.directory = directory
        self.config = config
        self.read_maps = read_maps
        self.read_smi = read_smi
        self.boot_id = _boot_id()

    def _live(self, entry):
        if entry.get('boot_id') != self.boot_id:
            return False
        process = _process(entry['pid'])
        return (process is not None and process.state not in ('X', 'Z')
                and process.start_time == entry['start_time'])

    @contextmanager
    def _state(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / 'state.json'
        with (self.directory / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                previous = json.loads(path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                previous = {}
            state = {key: [dict(entry) for entry in previous.get(key, []) if self._live(entry)]
                     for key in ('holders', 'queue')}
            try:
                yield state
            finally:
                self._withdraw(state)
                if state != previous:
                    _atomic_write(path, state)

    def pause_path(self, lease_id):
        """The job's HX_PAUSE_FILE. It holds the requester's id while a pause request is pending."""
        return Path(os.path.abspath(self.directory / f'pause-{lease_id}'))

    def clear_pause(self, lease_id):
        try:
            self.pause_path(lease_id).unlink(missing_ok=True)
        except OSError as exc:
            LOG.warning('GPU pause file of %s not removed: %s', lease_id, exc)

    def _withdraw(self, state):
        """Drop every pause request whose requester is no longer in the queue while the job still runs."""
        queued = {entry['id'] for entry in state['queue']}
        for holder in state['holders']:
            if holder.get('pause_for') is not None and holder['pause_for'] not in queued:
                self.clear_pause(holder['id'])
                del holder['pause_for']

    def withdraw_stale(self, lease_id):
        """Run by the job's own wrapper: a requester that was killed cannot withdraw its request itself."""
        try:
            if self.pause_path(lease_id).exists():
                with self._state():
                    pass
        except (OSError, ValueError):
            pass

    def take_pause(self, lease_id):
        """The requester's id when a pause request is pending for the exited job, else None; ends the request.
        Read from the pause file: another queue process may already have reaped the dead job's holder entry."""
        with self._state():
            try:
                requester = self.pause_path(lease_id).read_text(encoding='utf-8').strip()
            except FileNotFoundError:
                return None
            self.clear_pause(lease_id)
            return requester or None

    def started(self, lease_id, now):
        """A pausable job that waited for its CPU slot starts running now: its segment counts from here."""
        with self._state() as state:
            for holder in state['holders']:
                if holder['id'] == lease_id:
                    holder['granted_at'] = now
                    holder.pop('cpu_wait', None)

    def _usage(self, holders):
        pids = _external_pids(holders, self.read_maps)
        used, util = _smi_values(self.read_smi, 'memory.used,utilization.gpu')
        return pids, used, util

    def _fits(self, holders, vram_mib):
        """Exclusivity and declared VRAM allow vram_mib next to these holders."""
        declared = sum(holder['vram_mib'] or 0 for holder in holders)
        if holders and (vram_mib is None or any(h['vram_mib'] is None for h in holders)):
            return False
        if vram_mib is not None:
            total, = _smi_values(self.read_smi, 'memory.total')
            if total is None:
                total = self.config['gpu_total_mib']
            if declared + vram_mib > total:
                return False
        return True

    def _can_grant(self, holders, vram_mib):
        if not self._fits(holders, vram_mib):
            return False
        declared = sum(holder['vram_mib'] or 0 for holder in holders)
        pids, used, util = self._usage(holders)
        return not (pids or (used is not None and used - declared > self.config['gpu_busy_mib'])
                    or (util is not None and util > self.config['gpu_busy_util']))

    def _pause_setting(self, name):
        return self.config.get(name, DEFAULTS[name])

    def _may_pause(self, holder, ticket, now):
        """The holder's own limits, and enough run time left to be worth stepping aside for the ticket."""
        if not holder.get('pausable') or holder.get('cpu_wait') or holder.get('eta_s') is None:
            return False
        remaining = holder['eta_s'] - _ran_s(holder, now)
        return (remaining > 0 and remaining > ticket['eta_s'] + holder['pause_cost_s']
                and holder.get('pauses', 0) < self._pause_setting('gpu_pause_max')
                and now - holder['granted_at'] >= self._pause_setting('gpu_pause_min_run_min') * 60)

    def _ask_pause(self, holders, ticket, now):
        """Ask one pausable holder to step aside for the next ticket, which cannot be granted now."""
        if _is_yield(ticket) or queue_eta.is_paused(ticket) or ticket.get('eta_s') is None:
            return
        if any(holder.get('pause_for') is not None for holder in holders):
            return    # one request at a time
        holder = next((h for h in holders if self._may_pause(h, ticket, now)
                       and self._fits([other for other in holders if other is not h], ticket['vram_mib'])), None)
        if holder is None:
            return
        pids, used, _ = self._usage(holders)
        if pids:
            return
        # Memory beyond the declared sum is outside use; an exclusive holder declares none, so it cannot be told.
        if used is not None and all(h['vram_mib'] is not None for h in holders):
            if used - sum(h['vram_mib'] for h in holders) > self.config['gpu_busy_mib']:
                return
        try:
            self.pause_path(holder['id']).write_text(ticket['id'], encoding='utf-8')
        except OSError as exc:
            LOG.warning('GPU pause request for %s failed: %s', holder['id'], exc)
            self.clear_pause(holder['id'])
            return
        holder['pause_for'] = ticket['id']
        self._log_pause('pause_request', holder, now, f"for={ticket['id']}")

    def _log_pause(self, event, entry, now, detail):
        """One queue.log line per pause request, pause and resume."""
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))
        line = (f"{stamp} {event} id={entry['id']} pid={entry['pid']} {detail} pauses={entry.get('pauses', 0)} "
                f"project={entry['project']} cmd={shlex.join(map(str, entry['cmd']))}\n")
        try:
            with open(self.directory / 'queue.log', 'a', encoding='utf-8') as out:
                out.write(line)
        except OSError as exc:
            LOG.warning('GPU queue.log write failed: %s', exc)

    def _preempt_yield(self, holders):
        """SIGTERM every yield holder's process group, SIGKILL the group if the holder outlives
        gpu_yield_grace_s, then drop it from holders. Normal holders are never signalled."""
        own_group = os.getpgrp()
        yielding = [holder for holder in holders if _is_yield(holder)]
        if not yielding:
            return
        for holder in yielding:
            if holder['pgid'] > 0 and holder['pgid'] != own_group:
                _signal_group(holder['pgid'], signal.SIGTERM)
        grace = self.config.get('gpu_yield_grace_s', DEFAULTS['gpu_yield_grace_s'])
        deadline = time.monotonic() + grace
        while any(self._live(holder) for holder in yielding) and time.monotonic() < deadline:
            time.sleep(.05)
        for holder in yielding:
            if self._live(holder) and holder['pgid'] > 0 and holder['pgid'] != own_group:
                _signal_group(holder['pgid'], signal.SIGKILL)
        deadline = time.monotonic() + 2
        while any(self._live(holder) for holder in yielding) and time.monotonic() < deadline:
            time.sleep(.05)
        holders[:] = [holder for holder in holders if not _is_yield(holder)]

    def _eta_limits(self):
        max_skip_s = self.config.get('queue_max_skip_min', DEFAULTS['queue_max_skip_min']) * 60
        default_eta_s = self.config.get('gpu_default_eta_min', DEFAULTS['gpu_default_eta_min']) * 60
        return max_skip_s, default_eta_s

    def _log_overrun(self, holder, now):
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now))
        elapsed_s = round(_ran_s(holder, now), 1)
        cmd = shlex.join(holder['cmd']) if isinstance(holder.get('cmd'), list) else str(holder.get('cmd', ''))
        line = (f"{stamp} overrun id={holder['id']} pid={holder['pid']} elapsed_s={elapsed_s} "
                f"eta_s={holder['eta_s']} project={holder['project']} cmd={cmd}\n")
        try:
            with open(self.directory / 'queue.log', 'a', encoding='utf-8') as out:
                out.write(line)
            return True
        except OSError:
            return False

    def _check_overruns(self, holders, now):
        for holder in holders:
            if _is_overrun(holder, now) and not holder.get('overrun_logged'):
                if self._log_overrun(holder, now):
                    holder['overrun_logged'] = True

    def check_overrun(self, now=None):
        now = time.time() if now is None else now
        try:
            with self._state() as state:
                self._check_overruns(state['holders'], now)
        except OSError:
            pass

    def check_exit_overrun(self, lease_id, now=None):
        """Log overrun once if the just-exited holder ran past 2x its eta_s and was not logged yet."""
        now = time.time() if now is None else now
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / 'state.json'
            with (self.directory / '.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                except FileNotFoundError:
                    return
                for holder in data.get('holders', []):
                    if holder.get('id') == lease_id:
                        if _is_overrun(holder, now) and not holder.get('overrun_logged'):
                            if self._log_overrun(holder, now):
                                holder['overrun_logged'] = True
                                _atomic_write(path, data)
                        return
        except OSError:
            pass

    def enqueue(self, lease_id, project, cmd, vram_mib, lease_class='normal',
                eta_s=None, eta_source=None, extra=None):
        """`extra`: the pause fields of the ticket (pausable, pause_cost_s, no_pause, resume_after, ...)."""
        pid = os.getpid()
        process = _process(pid)
        if process is None:
            raise RuntimeError(f'cannot read GPU queue owner PID {pid}')
        ticket = dict(id=lease_id, pid=pid, start_time=process.start_time,
                      boot_id=self.boot_id, project=str(project), cmd=cmd,
                      vram_mib=vram_mib, queued_at=time.time())
        if lease_class == YIELD:
            ticket['lease_class'] = YIELD
        if eta_s is not None:
            ticket['eta_s'] = eta_s
            ticket['eta_source'] = eta_source
            ticket['skipped'] = 0
            ticket['skipped_at'] = None
        ticket.update(extra or {})
        with self._state() as state:
            state['queue'].append(ticket)
            if queue_eta.is_paused(ticket):
                self._log_pause('pause', ticket, ticket['queued_at'], f"for={ticket['resume_after']}")
            if lease_class != YIELD:
                self._preempt_yield(state['holders'])

    def off(self):
        """The owner's machine-wide switch (./hx gpu off): no new GPU job is taken and no queued one starts."""
        return (self.directory / 'off').exists()

    def launch_head(self, lease_id, launch):
        with self._state() as state:
            holders, queue = state['holders'], state['queue']
            if self.off():
                return False
            normal = [entry for entry in queue if not _is_yield(entry)]
            if normal:
                self._preempt_yield(holders)
            now = time.time()
            self._check_overruns(holders, now)
            # Normal tickets go first by ETA HRRN (legacy head stays FIFO); yield only when no normal waits.
            if normal:
                max_skip_s, default_eta_s = self._eta_limits()
                head = queue_eta.pick(normal, now, max_skip_s, default_eta_s)
            else:
                head = queue[0] if queue else None
            if head is None or head['id'] != lease_id:
                return False
            if _is_yield(head) and holders:
                return False
            if not self._can_grant(holders, head['vram_mib']):
                self._ask_pause(holders, head, now)
                return False
            job = launch()
            process = _process(job.pid)
            if process is None:
                raise RuntimeError(f'cannot read GPU job PID {job.pid}')
            if not _is_yield(head):
                queue_eta.mark_skipped(normal, head, now)
            holder = dict(head, pid=job.pid, start_time=process.start_time, pgid=job.pid,
                          granted_at=now)
            if queue_eta.is_paused(head):
                # A paused ticket's eta_s is what remained; a holder's is the total, counted against ran_s.
                holder['eta_s'] = holder.pop('eta_total_s', holder['eta_s'])
                self._log_pause('resume', holder, now, f"after={holder.pop('resume_after')}")
            holders.append(holder)
            queue.remove(head)
            return True

    def release(self, lease_id):
        with self._state() as state:
            for key in ('holders', 'queue'):
                state[key] = [entry for entry in state[key] if entry['id'] != lease_id]

    def _wait_reason(self, holders, vram_mib, pids, used, util):
        """Why the queue head is not granted now, in words for `gpu status` (None = it can be granted)."""
        if holders and (vram_mib is None or any(h['vram_mib'] is None for h in holders)):
            return 'an exclusive lease is asked or held: waits for the holders to end'
        if pids:
            return 'GPU used by processes outside the queue: pids ' + ', '.join(map(str, pids))
        declared = sum(holder['vram_mib'] or 0 for holder in holders)
        if used is not None and used - declared > self.config['gpu_busy_mib']:
            return (f'GPU busy: {used - declared} MiB used outside the queue, over gpu_busy_mib '
                    f"{self.config['gpu_busy_mib']} (Windows apps such as games and browsers count)")
        if util is not None and util > self.config['gpu_busy_util']:
            return f"GPU busy: utilization {util}% over gpu_busy_util {self.config['gpu_busy_util']}%"
        if vram_mib is not None:
            return f'declared VRAM {declared} + {vram_mib} MiB may exceed the card'
        return None

    def status(self):
        with self._state() as state:
            now = time.time()
            self._check_overruns(state['holders'], now)
            pids, used, util = self._usage(state['holders'])
            holders = []
            for h in state['holders']:
                row = dict(h)
                row.pop('overrun_logged', None)
                row.setdefault('eta_s', None)
                row['overrun'] = _is_overrun(h, now)
                holders.append(_pause_row(row))
            max_skip_s, default_eta_s = self._eta_limits()
            normal = [entry for entry in state['queue'] if not _is_yield(entry)]
            annotated_normal = iter(queue_eta.annotate(normal, now, max_skip_s, default_eta_s))
            queue = []
            yield_next_set = False
            for entry in state['queue']:
                if not _is_yield(entry):
                    row = next(annotated_normal)
                    row.setdefault('eta_s', None)
                    row.setdefault('eta_source', None)
                    row.setdefault('skipped', 0)
                else:
                    row = dict(entry)
                    row.setdefault('eta_s', None)
                    row.setdefault('eta_source', None)
                    row['wait_s'] = now - entry.get('queued_at', now)
                    row['score'] = None
                    row.setdefault('skipped', 0)
                    is_next = not normal and not yield_next_set
                    if is_next:
                        yield_next_set = True
                    row['next'] = is_next
                    row['why'] = 'yield' if is_next else ('waits (yield)' if normal else 'waits')
                queue.append(_pause_row(row))
            reason = None
            if queue:
                next_ticket = next((q for q in queue if q['next']), queue[0])
                reason = self._wait_reason(state['holders'], next_ticket['vram_mib'], pids, used, util)
            return dict(state, holders=holders, queue=queue, external_pids=pids, memory_used_mib=used,
                        last_watchdog_stop=_last_stop(self.directory),
                        waiting_reason='queue off' if self.off() and queue else reason, queue_off=self.off())


def _signal_group(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


@contextmanager
def _signal_handlers(handler):
    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, handler)
        yield
    finally:
        for sig, original in previous.items():
            signal.signal(sig, original)


def _watch_job(pid, queue, cmd, project):
    stopped = threading.Event()
    lifecycle = threading.Lock()
    hang_stop = False
    reason = ''

    def kill(_pgid, sig):
        nonlocal hang_stop
        with lifecycle:
            if not stopped.is_set():
                hang_stop = True
                _signal_group(pid, sig)

    def watch():
        nonlocal reason
        reason = gpu_watchdog.watch(
            pid, kill=kill, stop_event=stopped, config=queue.config, cmd=cmd,
            project=str(project), log_path=queue.directory / 'watchdog.log',
        )

    watcher = threading.Thread(target=watch, name='gpu-watchdog')
    watcher.start()
    try:
        # Keep the leader's PID reserved until the watchdog can no longer signal its group.
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
    finally:
        with lifecycle:
            if not hang_stop:
                stopped.set()
        watcher.join()
    return reason


def _queue_mark(state):
    """Append '<state> <pid> <time>' to $HX_GPU_QUEUE_FILE when it is set: ./hx route names one for its test
    shell, so a test that waits in this queue is not timed out for the wait (20261206-115504)."""
    path = os.environ.get('HX_GPU_QUEUE_FILE')
    if not path:
        return
    try:
        with open(path, 'a') as f:
            f.write('%s %d %.0f\n' % (state, os.getpid(), time.time()))
    except OSError:
        pass


_DISK_FAULT = {'logged': False}


def _disk_statvfs(path):
    return os.statvfs(path)


def _disk_fault(name, exc):
    """A disk ledger fault never blocks or fails a job: say so on stderr once per process."""
    if not _DISK_FAULT['logged']:
        _DISK_FAULT['logged'] = True
        print(f'{name} run: disk ledger fault, job runs without a disk claim: '
              f'{type(exc).__name__}: {exc}', file=sys.stderr)


def _disk_assess(argv, ledger):
    """(found, refusal text) for the job's argv: disk_preflight.assess, the vhdx host mount as the
    drive of a WSL ext4 destination, and the unknown-size rule (HX_COPY_GIB is read by assess)."""
    import disk_ledger
    import disk_preflight
    config, env = ledger.config, os.environ
    found = disk_preflight.assess(argv, os.getcwd(), env, config, _disk_statvfs, subprocess.run, None)
    if not found:
        return None, None
    if found.get('via') == 'wsl':
        cache = {'host_mount': disk_ledger._read_json(ledger.directory / 'cap.json').get('host_mount')}
        host = disk_guard.resolve_host_mount(config, cache, env, subprocess.run)
        if host:
            found = dict(found, drive=host)
    if found.get('bytes') is None:
        settings = {**disk_preflight.DEFAULTS, **config}
        gib = disk_preflight.GIB
        size = int(float(settings['disk_unknown_claim_gib']) * gib)
        floor = int(float(settings['disk_unknown_dl_gib']) * gib)
        disk = _disk_statvfs(found['drive'])
        free = disk.f_bavail * disk.f_frsize
        claimed = ledger.claimed(found['drive'])
        if free - claimed < floor:
            warn = int(float(settings['disk_warn_gib']) * gib)
            return found, disk_preflight._refusal(
                found, None, free, claimed, warn, free - claimed - size, floor + claimed - free,
                f' An unknown size needs {disk_preflight._g(floor)} GiB free after claims.')
        found = dict(found, size=size, bytes=size)
    return found, None


def _disk_start(cmd, project, config, name):
    """Job start of ./hx cpu run and ./hx gpu run, before queueing: disk_ledger job_start with this
    wrapper's own pid. Returns (claim id or None, refusal text or None). Never raises."""
    try:
        if not isinstance(config, dict) or config.get('disk_guard') is False:
            return None, None
        import disk_ledger
        import disk_preflight
        directory = Path(disk_ledger.disk_dir())
        ledger = disk_ledger.Ledger(directory, config, statvfs=_disk_statvfs)
        seen = {}

        def assess(argv):
            if 'result' not in seen:
                seen['result'] = _disk_assess(argv, ledger)
            found, text = seen['result']
            return None if text else found

        argv = [str(part) for part in cmd]
        # No ledger dir means no pending claim to take over: a non-bulk job never creates it.
        if not directory.exists() and assess(argv) is None and not seen['result'][1]:
            return None, None
        result = ledger.job_start(project, argv, os.getpid(), assess)
        found, text = seen.get('result') or (None, None)
        if text:
            return None, text
        if result and result.get('refused'):
            return None, disk_preflight.refusal_text(found, result)
        return (result or {}).get('id'), None
    except Exception as exc:
        _disk_fault(name, exc)
        return None, None


def _disk_event(kind, project, config, name):
    """Report one job event ('job_start', 'job_exit') to disk_cap.on_event. Never raises."""
    try:
        if not isinstance(config, dict) or config.get('disk_guard') is False:
            return
        import disk_cap
        import disk_ledger
        if not Path(disk_ledger.disk_dir()).exists():
            return  # no ledger dir: no claims to reap and the cap was never enabled
        disk_cap.on_event(kind, config, project)
    except Exception as exc:
        _disk_fault(name, exc)


def _disk_end(claim_id, project, config, name):
    """Job exit: release the wrapper's claim, then the 'job_exit' event. Never raises."""
    try:
        if claim_id is not None:
            import disk_ledger
            disk_ledger.Ledger(disk_ledger.disk_dir(), config, statvfs=_disk_statvfs).release(claim_id)
    except Exception as exc:
        _disk_fault(name, exc)
    _disk_event('job_exit', project, config, name)


# A job that also takes a CPU slot starts behind this gate: the process exists (so the GPU holder is bound to
# its pid) but runs the command only after the wrapper writes one byte, once the CPU slot is granted.
_CPU_GATE = '''import os, sys
fd = int(sys.argv[1])
go = os.read(fd, 1)
os.close(fd)
if not go:
    sys.exit(1)
try:
    os.execvp(sys.argv[2], sys.argv[2:])
except OSError as exc:
    sys.exit('gpu run: %s' % exc)
'''


@contextmanager
def _pause_watch(queue, lease_id, pausable):
    """While a pausable job runs, withdraw a pause request whose requester was killed."""
    if not pausable:
        yield
        return
    stopped = threading.Event()

    def watch():
        while not stopped.wait(max(.01, queue.config.get('gpu_poll_s', DEFAULTS['gpu_poll_s']))):
            queue.withdraw_stale(lease_id)

    watcher = threading.Thread(target=watch, name='gpu-pause-watch', daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stopped.set()
        watcher.join()


def _mark_wants_cpu(extra, wants_cpu):
    """The ticket's extra fields plus wants_cpu when the job also takes a CPU slot; else `extra` as it is."""
    return dict(extra or {}, wants_cpu=True) if wants_cpu else extra


def _run(queue, cmd, project, vram_mib, sleep, lease_class='normal', declared_eta_s=None, cpu=False,
         pausable=False, pause_cost_s=None, no_pause=None):
    eta_s = eta_source = None
    if lease_class != YIELD:
        default_eta_min = queue.config.get('gpu_default_eta_min', DEFAULTS['gpu_default_eta_min'])
        history = queue_eta.history_seconds(queue.directory, project, cmd)
        eta_s, eta_source = queue_eta.effective_eta(declared_eta_s, history, default_eta_min * 60)
        declare_min = queue.config.get('gpu_pause_declare_min', DEFAULTS['gpu_pause_declare_min'])
        if (eta_s >= declare_min * 60 and not pausable and no_pause is None
                and not os.environ.get('HX_GPU_QUEUE_FILE')):
            print(f'gpu run: refused: the ETA is {_fmt_eta(eta_s)} ({eta_source}); a job of {declare_min}m or more '
                  f'needs --pausable or --no-pause.\n{_PAUSE_HELP}', file=sys.stderr)
            return 2
    elif declared_eta_s is not None:
        eta_s, eta_source = declared_eta_s, 'declared'

    disk_config = getattr(queue, 'config', None)
    import cpu_lease  # late: cpu_lease imports this module
    cpu_queue = cpu_lease.gpu_job_queue(disk_config) if cpu_lease.gpu_job_wants_slot(cmd, cpu, disk_config) else None
    disk_claim, refusal = _disk_start(cmd, project, disk_config, 'gpu')
    if refusal:
        print(refusal, file=sys.stderr)
        return disk_guard.EXIT_DISK_TRIPPED
    lease_id = uuid.uuid4().hex
    gate = None
    job = None
    pgid = None
    pending = None
    forwarded = None
    granted_at = None
    pauses = 0
    ran_s = 0    # run time of the segments before the current one

    if eta_source == 'default':
        print(f'gpu run: no --eta given and no history; using {default_eta_min}m default '
              '(pass --eta to set)', file=sys.stderr)

    def pause_fields():
        if no_pause is not None:
            return {'no_pause': no_pause}
        if not pausable:
            return None
        fields = dict(pausable=True, pause_cost_s=pause_cost_s, pauses=pauses, ran_s=ran_s)
        if cpu_queue is not None:
            fields['cpu_wait'] = True    # cleared by queue.started once the job has its CPU slot
        return fields

    def forward(sig, _frame):
        nonlocal pending, forwarded
        if pgid is None:
            pending = sig
        else:
            forwarded = sig
            _signal_group(pgid, sig)

    def launch():
        nonlocal job, pgid, forwarded, granted_at, gate
        _queue_mark('granted')
        granted_at = time.time()
        env = dict(os.environ, HX_GPU_LEASE=lease_id)
        for name in ('HX_PAUSE_FILE', 'HX_RESUME'):    # never those of an outer job
            env.pop(name, None)
        if pausable:
            queue.clear_pause(lease_id)
            env['HX_PAUSE_FILE'] = str(queue.pause_path(lease_id))
            if pauses:
                env['HX_RESUME'] = '1'
        if cpu_queue is None:
            job = subprocess.Popen(cmd, start_new_session=True, env=env)
        else:
            read_end, gate = os.pipe()
            try:
                job = subprocess.Popen(
                    [sys.executable, '-I', '-S', '-c', _CPU_GATE, str(read_end), *map(str, cmd)],
                    start_new_session=True, pass_fds=(read_end,),
                    env=dict(env, HX_CPU_SLOT=lease_id))
            finally:
                os.close(read_end)
        pgid = job.pid
        if pending is not None:
            forwarded = pending
            _signal_group(pgid, pending)
        return job

    with _signal_handlers(forward):
        _queue_mark('queued')
        queue.enqueue(lease_id, project, cmd, vram_mib, lease_class,
                      eta_s=eta_s, eta_source=eta_source,
                      extra=_mark_wants_cpu(pause_fields(), cpu_queue is not None))
        try:
            while pending is None:
                if queue.launch_head(lease_id, launch):
                    _disk_event('job_start', project, disk_config, 'gpu')
                    if cpu_queue is not None:
                        # GPU lease held; now wait in the CPU queue, then open the gate. Both are held to exit.
                        def gone():  # signalled, or the gated process died; WNOWAIT leaves it for _watch_job
                            return forwarded is not None or os.waitid(
                                os.P_PID, job.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None

                        if cpu_lease.gpu_job_wait(cpu_queue, lease_id, project, cmd, sleep, gone,
                                                  eta_s, eta_source):
                            cpu_queue.adopt(lease_id, job.pid)
                            granted_at = time.time()
                            if pausable:
                                queue.started(lease_id, granted_at)
                            try:
                                os.write(gate, b'1')
                            except OSError:
                                pass
                        os.close(gate)
                        gate = None
                    timer = None
                    if eta_s is not None and eta_s > 0:
                        timer = threading.Timer(max(0, 2 * eta_s - ran_s) + 0.05, queue.check_overrun)
                        timer.daemon = True
                        timer.start()
                    try:
                        with _pause_watch(queue, lease_id, pausable):
                            reason = _watch_job(job.pid, queue, cmd, project)
                        pgid = None
                        code = job.wait()
                        exit_time = time.time()
                        queue.check_exit_overrun(lease_id, exit_time)
                    finally:
                        if timer is not None:
                            timer.cancel()
                            timer.join()
                    if reason:
                        _report_hang(reason, queue.directory / 'watchdog.log')
                        return gpu_watchdog.EXIT_GPU_HANG
                    exit_code = 128 - code if code < 0 else code
                    if pausable and exit_code == EXIT_PAUSED and forwarded is None:
                        requester = queue.take_pause(lease_id)
                        if requester is not None:
                            _queue_mark('queued')
                            ran_s += max(0.0, exit_time - granted_at)
                            pauses += 1
                            queue.release(lease_id)
                            if cpu_queue is not None:
                                cpu_queue.release(lease_id)
                            queue.enqueue(lease_id, project, cmd, vram_mib, lease_class,
                                          eta_s=max(1, eta_s - ran_s), eta_source=eta_source,
                                          extra=dict(_mark_wants_cpu(pause_fields(), cpu_queue is not None),
                                                     resume_after=requester, eta_total_s=eta_s))
                            continue
                    if (lease_class != YIELD and forwarded is None
                            and exit_code != gpu_watchdog.EXIT_GPU_HANG):
                        try:
                            queue_eta.append_history(
                                queue.directory, project, cmd,
                                ran_s + max(0.0, exit_time - granted_at), exit_time,
                            )
                        except Exception as exc:
                            print(f'gpu run: could not record ETA history: {exc}', file=sys.stderr)
                    return exit_code
                if pending is None:
                    sleep(queue.config['gpu_poll_s'])
            return 128 + pending
        finally:
            try:
                pgid = None
                if gate is not None:
                    os.close(gate)
                if job is not None and job.returncode is None:
                    _signal_group(job.pid, signal.SIGKILL)
                    job.wait()
            finally:
                try:
                    queue.release(lease_id)
                finally:
                    try:
                        if cpu_queue is not None:
                            cpu_queue.release(lease_id)
                    finally:
                        if pausable:
                            queue.clear_pause(lease_id)
                        _disk_end(disk_claim, project, disk_config, 'gpu')


def _report_hang(reason, log_path):
    """Say on stderr which hang sign stopped the job (exit 86), with its values and the log path."""
    print(f'gpu run: watchdog stopped the job (exit {gpu_watchdog.EXIT_GPU_HANG}): {reason}', file=sys.stderr)
    if 'spill' in reason:
        print('gpu run: the card was full (dedicated VRAM >= 95% of total) and the job spilled into shared '
              'memory: it needs more VRAM than is free (smaller batch or dtype, free VRAM, or Colab); each sample '
              'above shows dedicated used/total and the top Windows GPU processes', file=sys.stderr)
    print(f'gpu run: logged in {log_path} (last stop shown by ./hx gpu status)', file=sys.stderr)


def _last_stop(directory):
    """The last watchdog.log line (the most recent watchdog stop), or None."""
    try:
        with open(Path(directory) / 'watchdog.log', 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            lines = f.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return None
    lines = [line.strip() for line in lines if line.strip()]
    return lines[-1] if lines else None


def _config(project):
    try:
        return json.loads((project / '.claude/harness/config.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def _print_status(status):
    if status.get('queue_off'):
        print('gpu queue OFF (machine-wide): no GPU job is taken; ./hx gpu on')
    for key in ('holders', 'queue'):
        print(f'{key} ({len(status[key])})')
        for entry in status[key]:
            vram = entry['vram_mib']
            mode = 'exclusive' if vram is None else f'{vram} MiB'
            if _is_yield(entry):
                mode += ' [yield]'
            if entry.get('pausable'):
                mode += ' [pausable]'
            if entry.get('pause_asked'):
                mode += ' [pause asked]'
            if entry.get('paused'):
                mode += ' [paused]'
            if entry.get('pauses'):
                mode += f" pauses={entry['pauses']}"
            extras = []
            if entry.get('eta_s') is not None:
                extras.append(f"eta={_fmt_eta(entry['eta_s'])}")
                if key == 'queue':
                    if entry.get('score') is not None:
                        extras.append(f"score={entry['score']:.2f}")
                    if entry.get('next'):
                        extras.append('[next]')
            if key == 'holders' and entry.get('overrun'):
                extras.append('[overrun]')
            detail = f" {' '.join(extras)}" if extras else ''
            print(f"  {entry['id']} pid {entry['pid']} {mode}{detail} {entry['project']} {shlex.join(entry['cmd'])}")
    print('external pids:', ', '.join(map(str, status['external_pids'])) or 'none')
    used = status['memory_used_mib']
    print('memory used:', 'unknown' if used is None else f'{used} MiB')
    if status.get('waiting_reason'):
        print('queue waits:', status['waiting_reason'])
    print('last watchdog stop:', status.get('last_watchdog_stop') or 'none')


def main(argv=None, *, root=None, config=None, read_maps=_read_maps, read_smi=_read_smi,
         sleep=time.sleep):
    parser = argparse.ArgumentParser(prog='gpu')
    actions = parser.add_subparsers(dest='action', required=True)
    run = actions.add_parser('run')
    run.add_argument('--vram', type=int, metavar='N')
    run.add_argument('--yield', dest='yield_lease', action='store_true',
                     help='lease class yield: granted only when idle, preempted by any normal request')
    run.add_argument('--eta', metavar='T',
                     help='expected run time (e.g. 90s, 5m, 2h or bare minutes)')
    run.add_argument('--cpu', dest='cpu_slot', action='store_true',
                     help='also take a CPU slot (automatic for a command cpu_preflight.heavy() calls heavy)')
    run.add_argument('--pausable', action='store_true',
                     help='the job can checkpoint: when $HX_PAUSE_FILE exists it saves and exits 75, and resumes '
                          'with HX_RESUME=1')
    run.add_argument('--pause-cost', metavar='T',
                     help='with --pausable: save plus reload time, parsed like --eta (default gpu_pause_cost_min)')
    run.add_argument('--no-pause', metavar='WHY',
                     help='a long job that cannot checkpoint, and why')
    run.add_argument('cmd', nargs=argparse.REMAINDER)
    actions.add_parser('off', help='owner: no GPU job may run, machine-wide')
    actions.add_parser('on', help='owner: the GPU queue works again')
    status =actions.add_parser('status')
    status.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    cmd = None
    declared_eta_s = None
    pause_cost_s = None
    if args.action == 'run':
        cmd = args.cmd[1:] if args.cmd[:1] == ['--'] else args.cmd
        if not cmd:
            run.error('expected -- cmd')
        if args.vram is not None and args.vram < 0:
            run.error('--vram must be nonnegative')
        if args.pausable and args.no_pause is not None:
            run.error('--pausable and --no-pause exclude each other')
        if args.yield_lease and (args.pausable or args.no_pause is not None):
            run.error('--pausable and --no-pause are not valid with --yield')
        if args.no_pause is not None and not args.no_pause.strip():
            run.error('--no-pause needs a non-empty WHY')
        if args.pause_cost is not None and not args.pausable:
            run.error('--pause-cost needs --pausable')
        try:
            if args.eta is not None:
                declared_eta_s = queue_eta.parse_eta(args.eta)
            if args.pause_cost is not None:
                pause_cost_s = queue_eta.parse_eta(args.pause_cost)
        except ValueError as exc:
            print(f'gpu: {exc}', file=sys.stderr)
            return 2

    project = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[2]
    try:
        settings = {**DEFAULTS, **(_config(project) if config is None else config)}
        directory = Path(gpu_watchdog.gpu_dir())
        queue = LeaseQueue(directory, settings, read_maps, read_smi)
        if args.action == 'run':
            if queue.off():
                print('gpu run: refused: the owner turned the GPU queue off (machine-wide). No local GPU job may '
                      'run, inside or outside the queue. Do other work, or checkpoint and wait for the owner.',
                      file=sys.stderr)
                return 2
            if args.pausable and pause_cost_s is None:
                pause_cost_s = settings['gpu_pause_cost_min'] * 60
            return _run(queue, cmd, project, args.vram, sleep,
                        YIELD if args.yield_lease else 'normal', declared_eta_s, cpu=args.cpu_slot,
                        pausable=args.pausable, pause_cost_s=pause_cost_s, no_pause=args.no_pause)
        if args.action in ('off', 'on'):
            directory.mkdir(parents=True, exist_ok=True)
            if args.action == 'off':
                (directory / 'off').touch()
            else:
                (directory / 'off').unlink(missing_ok=True)
            print(f'gpu queue {args.action} (machine-wide)')
            return 0
        result = queue.status()
        if args.json:
            print(json.dumps(result))
        else:
            _print_status(result)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'gpu: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
