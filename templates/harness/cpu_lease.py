#!/usr/bin/env python3
"""Machine-wide FIFO admission for heavy CPU/RAM jobs (design: docs/specs/2026-12-16-cpu-queue-design.md)."""

from contextlib import contextmanager
import fcntl
import json
import os
import re
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import time
import uuid

import cpu_preflight
import disk_guard
from gpu_lease import _atomic_write, _boot_id, _process, _signal_group, _signal_handlers
from gpu_lease import _disk_end, _disk_event, _disk_start
from gpu_watchdog import default_alert
import queue_eta


DEFAULTS = {
    'cpu_slots': 2,
    'cpu_min_free_gib': 8,
    'cpu_busy_pct': 80,
    'cpu_warn_ram_pct': 50,
    'cpu_force_after_min': 10,
    'cpu_poll_s': 2,
    'queue_max_skip_min': 60,
    'cpu_default_eta_min': 15,
}
RSS_SAMPLE_S = 10
PROC = Path('/proc')
USAGE = 'usage: cpu_lease.py run [--eta T] [--] cmd... | status [--json]'


def cpu_dir():
    """Machine-wide CPU queue state dir (state.json, cpu.log, optional config.json)."""
    return os.path.expanduser(os.environ.get('HARNESS_CPU_DIR') or '~/.claude/harness-cpu')


def _read_mem():
    """(MemAvailable, MemTotal) in GiB from /proc/meminfo; None for a value that cannot be read."""
    values = {}
    try:
        for line in (PROC / 'meminfo').read_text(encoding='utf-8').splitlines():
            key, _, rest = line.partition(':')
            if key in ('MemAvailable', 'MemTotal'):
                values[key] = int(rest.split()[0]) / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        pass
    return values.get('MemAvailable'), values.get('MemTotal')


def _cpu_times():
    fields = [int(x) for x in (PROC / 'stat').read_text(encoding='utf-8').splitlines()[0].split()[1:]]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    return idle, sum(fields)


def _read_cpu():
    """Machine CPU busy percent from a /proc/stat delta over about 1 s (None when unreadable)."""
    try:
        idle1, total1 = _cpu_times()
        time.sleep(1)
        idle2, total2 = _cpu_times()
    except (OSError, ValueError, IndexError):
        return None
    total = total2 - total1
    if total <= 0:
        return 0.0
    return round(100.0 * (total - (idle2 - idle1)) / total, 1)


def _read_rss(pgid):
    """Total RSS in MiB of every process in group pgid (scan of /proc/*/stat)."""
    page = os.sysconf('SC_PAGE_SIZE')
    total = 0
    for stat in PROC.glob('[0-9]*/stat'):
        try:
            fields = stat.read_text(encoding='utf-8', errors='replace').rsplit(')', 1)[1].split()
            if int(fields[2]) == pgid:
                total += int(fields[21]) * page
        except (OSError, IndexError, ValueError):
            continue
    return round(total / (1024 * 1024), 1)


def _suspended(pgid):
    """True when the job leader and every live member of its group are stopped (SIGSTOP or a tracer)."""
    leader = _process(pgid)
    if leader is None or leader.state not in ('T', 't'):
        return False
    for stat in PROC.glob('[0-9]*/stat'):
        try:
            fields = stat.read_text(encoding='utf-8', errors='replace').rsplit(')', 1)[1].split()
            if int(fields[2]) == pgid and fields[0] not in ('T', 't', 'Z', 'X'):
                return False
        except (OSError, IndexError, ValueError):
            continue
    return True


def _num(value):
    return 'unknown' if value is None else f'{value:.1f}'


class CpuQueue:
    def __init__(self, directory, config, read_mem=_read_mem, read_cpu=_read_cpu, read_rss=_read_rss,
                 clock=time.time):
        self.directory = Path(directory)
        self.config = config
        self.read_mem = read_mem
        self.read_cpu = read_cpu
        self.read_rss = read_rss
        self.clock = clock
        self.boot_id = _boot_id()
        self._free_since = {}
        self._granted_at = {}

    def _eta_limits(self):
        return (self.config.get('queue_max_skip_min', DEFAULTS['queue_max_skip_min']) * 60,
                self.config.get('cpu_default_eta_min', DEFAULTS['cpu_default_eta_min']) * 60)

    def _live(self, entry):
        if entry.get('boot_id') != self.boot_id:
            return False
        process = _process(entry['pid'])
        return (process is not None and process.state not in ('X', 'Z')
                and process.start_time == entry['start_time'])

    def _full(self, holders):
        """Suspended jobs are not in holders: _state keeps them in parked.json."""
        return len(holders) >= self.config['cpu_slots']

    @contextmanager
    def _state(self):
        """Lock state.json, reap dead holders and waiters, write back on change. Entries are copies, so an
        in-place update (adopt) differs from previous and is written.

        A suspended job uses no CPU, so it holds no slot: it moves from state.json's holders to parked.json
        (state['parked'] here) and back on resume. Waiters on older cpu_lease.py count len(holders) and rewrite
        state.json with only the keys they know, so the parked list has its own file."""
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / 'state.json'
        with (self.directory / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                previous = json.loads(path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                previous = {}
            parked_path = self.directory / 'parked.json'
            try:
                parked_previous = json.loads(parked_path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                parked_previous = []
            state = {key: [dict(entry) for entry in previous.get(key, []) if self._live(entry)]
                     for key in ('holders', 'queue')}
            granted = {entry['id']: entry for entry in state['holders']}
            for entry in parked_previous:
                if entry['id'] not in granted and self._live(entry):
                    granted[entry['id']] = dict(entry)
            state['holders'], state['parked'] = [], []
            for entry in sorted(granted.values(), key=lambda e: e.get('granted_at') or 0):
                state['parked' if _suspended(entry['pid']) else 'holders'].append(entry)
            state['last_forced_grant'] = previous.get('last_forced_grant')
            state['last_warning'] = previous.get('last_warning')
            try:
                yield state
            finally:
                parked = state.pop('parked')
                # The list that gains an entry is written first, so a crash between the writes loses no job.
                writes = []
                if parked != parked_previous:
                    writes.append((parked_path, parked))
                if state != previous:
                    writes.append((path, state))
                if not {e['id'] for e in parked} - {e['id'] for e in parked_previous}:
                    writes.reverse()
                for target, value in writes:
                    _atomic_write(target, value)

    def enqueue(self, lease_id, project, cmd, pid=None, eta_s=None, eta_source=None):
        pid = os.getpid() if pid is None else pid
        process = _process(pid)
        if process is None:
            raise RuntimeError(f'cannot read CPU queue owner PID {pid}')
        ticket = dict(id=lease_id, pid=pid, start_time=process.start_time, boot_id=self.boot_id,
                      project=str(project), cmd=list(cmd), queued_at=self.clock(), granted_at=None,
                      eta_s=eta_s, eta_source=eta_source, skipped=0, skipped_at=None)
        with self._state() as state:
            state['queue'].append(ticket)

    def poll(self, lease_id):
        """Take readings (outside the lock), then grant lease_id if the grant rule allows it."""
        mem = self.read_mem()
        cpu = self.read_cpu()
        return self.try_grant(lease_id, mem, cpu)

    def _blocked(self, mem, cpu):
        """Why RAM or CPU blocks a grant now (None = neither does)."""
        available, total = mem
        if available is not None and available < self.config['cpu_min_free_gib']:
            return (f"RAM low: {available:.1f} GiB available of {_num(total)} GiB, "
                    f"under cpu_min_free_gib {self.config['cpu_min_free_gib']}")
        if cpu is not None and cpu >= self.config['cpu_busy_pct']:
            return f"CPU busy: {cpu}% not under cpu_busy_pct {self.config['cpu_busy_pct']}%"
        return None

    def try_grant(self, lease_id, mem, cpu):
        with self._state() as state:
            holders, queue = state['holders'], state['queue']
            if not queue or self._full(holders):
                self._free_since.pop(lease_id, None)
                return False
            now = self.clock()
            self._check_overruns(state, now)
            max_skip_s, default_eta_s = self._eta_limits()
            candidate = queue_eta.pick(queue, now, max_skip_s, default_eta_s)
            if candidate is None or candidate['id'] != lease_id:
                self._free_since.pop(lease_id, None)
                return False
            blocked = self._blocked(mem, cpu)
            if blocked:
                since = self._free_since.setdefault(lease_id, now)
                if now - since < self.config['cpu_force_after_min'] * 60:
                    return False
            self._free_since.pop(lease_id, None)
            queue_eta.mark_skipped(queue, candidate, now)
            queue.remove(candidate)
            candidate['granted_at'] = now
            self._granted_at[lease_id] = now
            holders.append(candidate)
            if blocked:
                record = dict(id=lease_id, project=candidate['project'], cmd=candidate['cmd'], at=now,
                              waited_s=round(now - candidate['queued_at'], 1), free_slot_s=round(now - since, 1),
                              mem_available_gib=mem[0], mem_total_gib=mem[1], cpu_pct=cpu, reason=blocked)
                state['last_forced_grant'] = record
                self._log(record)
            return True

    def _check_overruns(self, state, now):
        for h in state['holders'] + state['parked']:
            eta_s = h.get('eta_s')
            granted_at = h.get('granted_at')
            if eta_s is None or eta_s <= 0 or granted_at is None or h.get('overrun_logged'):
                continue
            age = now - granted_at
            if age > 2 * eta_s:
                h['overrun_logged'] = True
                self._log(dict(event='overrun', id=h['id'], project=h['project'], cmd=h['cmd'],
                               at=now, age_s=round(age, 1), eta_s=eta_s))

    def check_overruns(self):
        with self._state() as state:
            self._check_overruns(state, self.clock())

    def _log(self, record):
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(record['at']))
        if record.get('event') == 'overrun':
            line = (f"{stamp} overrun id={record['id']} project={record['project']} "
                    f"cmd={shlex.join(record['cmd'])} age_s={record['age_s']} eta_s={record['eta_s']}\n")
        else:
            line = (f"{stamp} forced grant id={record['id']} project={record['project']} "
                    f"cmd={shlex.join(record['cmd'])} waited_s={record['waited_s']} "
                    f"free_slot_s={record['free_slot_s']} mem_available_gib={record['mem_available_gib']} "
                    f"mem_total_gib={record['mem_total_gib']} cpu_pct={record['cpu_pct']} "
                    f"cpu_min_free_gib={self.config['cpu_min_free_gib']} cpu_busy_pct={self.config['cpu_busy_pct']}\n")
        with open(self.directory / 'cpu.log', 'a', encoding='utf-8') as out:
            out.write(line)

    def adopt(self, lease_id, pid):
        """Bind the holder to the job leader so its liveness follows the job."""
        process = _process(pid)
        if process is None:
            return
        with self._state() as state:
            for holder in state['holders'] + state['parked']:
                if holder['id'] == lease_id:
                    holder.update(pid=pid, start_time=process.start_time)

    def record_warning(self, warning):
        with self._state() as state:
            state['last_warning'] = warning

    def release(self, lease_id):
        self._free_since.pop(lease_id, None)
        self._granted_at.pop(lease_id, None)
        with self._state() as state:
            for key in ('holders', 'parked', 'queue'):
                state[key] = [entry for entry in state[key] if entry['id'] != lease_id]

    def status(self):
        available, total = self.read_mem()
        cpu = self.read_cpu()
        with self._state() as state:
            now = self.clock()
            self._check_overruns(state, now)
            snapshot = json.loads(json.dumps(state))
        holders = []
        for h in sorted(snapshot['holders'] + snapshot['parked'], key=lambda e: e.get('granted_at') or 0):
            h.pop('overrun_logged', None)
            eta_s = h.get('eta_s')
            granted_at = h.get('granted_at')
            age = (now - granted_at) if granted_at is not None else 0.0
            overrun = bool(eta_s is not None and eta_s > 0 and granted_at is not None and age > 2 * eta_s)
            holders.append(dict(h, eta_s=eta_s, age_s=round(age, 1), rss_mib=self.read_rss(h['pid']),
                                overrun=overrun, suspended=_suspended(h['pid'])))
        max_skip_s, default_eta_s = self._eta_limits()
        queue = queue_eta.annotate(snapshot['queue'], now, max_skip_s, default_eta_s)
        for q in queue:
            q.setdefault('eta_s', None)
            q.setdefault('eta_source', None)
            q.setdefault('skipped', 0)
        reason = None
        if queue:
            if self._full(snapshot['holders']):
                reason = f"all {self.config['cpu_slots']} cpu_slots held"
            else:
                reason = self._blocked((available, total), cpu)
        return dict(holders=holders, queue=queue, mem_available_gib=available, mem_total_gib=total,
                    cpu_pct=cpu, waiting_reason=reason, last_forced_grant=snapshot['last_forced_grant'],
                    last_warning=snapshot['last_warning'])


def _queue_mark(state):
    """Append '<state> <pid> <time>' to $HX_CPU_QUEUE_FILE when it is set (same format as gpu_lease._queue_mark)."""
    path = os.environ.get('HX_CPU_QUEUE_FILE')
    if not path:
        return
    try:
        with open(path, 'a') as f:
            f.write('%s %d %.0f\n' % (state, os.getpid(), time.time()))
    except OSError:
        pass


def _code(code):
    return 128 - code if code < 0 else code


def _watch_ram(queue, pgid, cmd, project, alert, stop):
    """Sample the job group's RSS every 10 s; warn once past cpu_warn_ram_pct of MemTotal. Never signals the job."""
    pct = queue.config['cpu_warn_ram_pct']
    warned = False
    while not stop.is_set():
        try:
            queue.check_overruns()
        except (OSError, ValueError):
            pass
        if not warned:
            try:
                rss = queue.read_rss(pgid)
                total = queue.read_mem()[1]
            except Exception:
                rss = total = None
            if rss is not None and total and rss > pct / 100 * total * 1024:
                message = (f'CPU QUEUE WARN: job {shlex.join(cmd)} ({project}) uses {rss:.0f} MiB RSS, over '
                           f'cpu_warn_ram_pct {pct}% of {total:.1f} GiB RAM; it is not stopped')
                print(message, file=sys.stderr, flush=True)
                try:
                    alert(message)
                except Exception:
                    pass
                try:
                    queue.record_warning(dict(at=queue.clock(), pgid=pgid, project=str(project), cmd=list(cmd),
                                              rss_mib=rss, mem_total_gib=total, cpu_warn_ram_pct=pct))
                except (OSError, ValueError):
                    pass
                warned = True
        stop.wait(RSS_SAMPLE_S)


def _run(queue, cmd, project, sleep, alert, eta_s=None, eta_source=None):
    disk_config = getattr(queue, 'config', None)
    disk_claim, refusal = _disk_start(cmd, project, disk_config, 'cpu')
    if refusal:
        print(refusal, file=sys.stderr)
        return disk_guard.EXIT_DISK_TRIPPED
    lease_id = uuid.uuid4().hex
    job = None
    pgid = None
    pending = None
    forwarded = set()

    def forward(sig, _frame):
        nonlocal pending
        if pgid is None:
            pending = sig
        else:
            forwarded.add(sig)
            _signal_group(pgid, sig)

    with _signal_handlers(forward):
        _queue_mark('queued')
        queue.enqueue(lease_id, project, cmd, eta_s=eta_s, eta_source=eta_source)
        try:
            while pending is None:
                if queue.poll(lease_id):
                    break
                if pending is None:
                    sleep(queue.config['cpu_poll_s'])
            if pending is not None:
                return 128 + pending
            _queue_mark('granted')
            _disk_event('job_start', project, disk_config, 'cpu')
            job = subprocess.Popen(cmd, start_new_session=True, env=dict(os.environ, HX_CPU_SLOT=lease_id))
            pgid = job.pid
            if pending is not None:
                forwarded.add(pending)
                _signal_group(pgid, pending)
            queue.adopt(lease_id, job.pid)
            stop = threading.Event()
            watcher = threading.Thread(target=_watch_ram, args=(queue, job.pid, cmd, project, alert, stop),
                                       name='cpu-ram-watch', daemon=True)
            watcher.start()
            try:
                code = job.wait()
            finally:
                stop.set()
                watcher.join()
            pgid = None
            try:
                queue.check_overruns()
            except (OSError, ValueError):
                pass
            killed_by_forward = (code < 0 and -code in forwarded) or (code > 128 and (code - 128) in forwarded)
            granted_at = queue._granted_at.get(lease_id)
            if granted_at is not None and not killed_by_forward:
                at = queue.clock()
                seconds = max(0.0, at - granted_at)
                try:
                    queue_eta.append_history(queue.directory, project, cmd, seconds, at)
                except Exception as exc:
                    print(f'cpu: failed to record history: {exc}', file=sys.stderr)
            return _code(code)
        finally:
            try:
                if job is not None and job.returncode is None:
                    job.wait()
            finally:
                try:
                    queue.release(lease_id)
                finally:
                    _disk_end(disk_claim, project, disk_config, 'cpu')


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def _eta_text(eta_s):
    if eta_s is None:
        return 'none'
    return f'{int(eta_s)}s' if float(eta_s).is_integer() else f'{eta_s:.1f}s'


def _print_status(status):
    print(f"holders ({len(status['holders'])})")
    for h in status['holders']:
        rss = 'unknown' if h['rss_mib'] is None else f"{h['rss_mib']} MiB"
        overrun = ' OVERRUN' if h.get('overrun') else ''
        overrun += ' [suspended: slot free]' if h.get('suspended') else ''
        print(f"  {h['id']} pid {h['pid']} age {h['age_s']} s eta {_eta_text(h.get('eta_s'))}{overrun} "
              f"rss {rss} {h['project']} {shlex.join(h['cmd'])}")
    print(f"queue ({len(status['queue'])})")
    for q in status['queue']:
        score = 'none' if q.get('score') is None else f"{q['score']:.2f}"
        mark = ' [next]' if q.get('next') else ''
        why = f" ({q['why']})" if q.get('why') else ''
        print(f"  {q['id']} pid {q['pid']} waiting {round(q['wait_s'], 1)} s eta {_eta_text(q.get('eta_s'))} "
              f"score {score}{mark}{why} {q['project']} {shlex.join(q['cmd'])}")
    print(f"memory available: {_num(status['mem_available_gib'])} GiB of {_num(status['mem_total_gib'])} GiB")
    print('cpu:', 'unknown' if status['cpu_pct'] is None else f"{status['cpu_pct']}%")
    print('queue waits:', status['waiting_reason'] or 'none')
    print('last forced grant:', json.dumps(status['last_forced_grant']) if status['last_forced_grant'] else 'none')
    print('last warning:', json.dumps(status['last_warning']) if status['last_warning'] else 'none')


_GPU_JOB = re.compile(r'^\s*(?:cd\s+\S+\s*&&\s*)?(?:\S*python3?\s+)?(?:\S*/)?(?:hx\s+gpu|gpu_lease\.py)\s+run\b')


def is_gpu_job(cmd):
    """True when cmd is itself a ./hx gpu run job (argv, or a `bash -c` script that starts with one)."""
    if len(cmd) >= 3 and os.path.basename(cmd[0]) in ('bash', 'sh') and '-c' in cmd[1:-1]:
        text = cmd[cmd.index('-c', 1) + 1]
    else:
        text = shlex.join(cmd)
    return bool(_GPU_JOB.match(text))


def gpu_job_wants_slot(cmd, flag=False, config=None, env=None):
    """True when a ./hx gpu run job also takes a CPU slot: cpu_preflight.heavy() calls its command heavy, or it
    was given --cpu. Never for ./hx verify, and never for a job that already holds a slot (HX_CPU_SLOT set)."""
    env = os.environ if env is None else env
    cmd = [str(part) for part in cmd]
    if env.get('HX_CPU_SLOT'):
        return False
    if cmd and os.path.basename(cmd[0]) == 'hx' and cmd[1:2] == ['verify']:
        return False
    return bool(flag) or bool(cpu_preflight.heavy(shlex.join(cmd), config, env={}))


def gpu_job_queue(config=None):
    """The machine-wide CPU queue for a ./hx gpu run job (machine-wide config wins, as in main)."""
    directory = Path(cpu_dir())
    return CpuQueue(directory, {**DEFAULTS, **(config or {}), **_read_json(directory / 'config.json')})


def gpu_job_wait(queue, lease_id, project, cmd, sleep, stopped, eta_s=None, eta_source=None):
    """Queue lease_id and wait for its CPU slot. True when granted, False when stopped() came first."""
    queue.enqueue(lease_id, project, cmd, eta_s=eta_s, eta_source=eta_source)
    while not stopped():
        if queue.poll(lease_id):
            return True
        sleep(queue.config['cpu_poll_s'])
    return False


def main(argv=None, *, root=None, config=None, read_mem=_read_mem, read_cpu=_read_cpu, read_rss=_read_rss,
         sleep=time.sleep, clock=time.time, alert=default_alert):
    args = list(sys.argv[1:] if argv is None else argv)
    action = args[0] if args else None
    declared_s = None
    if action == 'run':
        cmd = args[1:]
        eta_text = None
        if cmd[:1] == ['--eta']:
            if len(cmd) < 2:
                print(USAGE, file=sys.stderr)
                return 2
            eta_text, cmd = cmd[1], cmd[2:]
        elif cmd[:1] and cmd[0].startswith('--eta='):
            eta_text, cmd = cmd[0].split('=', 1)[1], cmd[1:]
        if cmd[:1] == ['--']:
            cmd = cmd[1:]
        if not cmd:
            print(USAGE, file=sys.stderr)
            return 2
        if eta_text is not None:
            try:
                declared_s = queue_eta.parse_eta(eta_text)
            except ValueError as exc:
                print(f'cpu: {exc}', file=sys.stderr)
                return 2
        if os.environ.get('HX_CPU_SLOT') or is_gpu_job(cmd):
            # Nested run: this job already holds a slot; run straight through. A ./hx gpu run job waits in the GPU
            # queue instead (owner 2026-12-16: one held a CPU slot while the CPU queue stalled); when it is heavy
            # or has --cpu, gpu_lease takes its CPU slot itself, after the GPU lease is granted.
            try:
                return _code(subprocess.call(cmd))
            except OSError as exc:
                print(f'cpu: {exc}', file=sys.stderr)
                return 1
    elif action != 'status' or args[1:] not in ([], ['--json']):
        print(USAGE, file=sys.stderr)
        return 2

    project = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[2]
    try:
        directory = Path(cpu_dir())
        project_config = _read_json(project / '.claude/harness/config.json') if config is None else config
        settings = {**DEFAULTS, **project_config, **_read_json(directory / 'config.json')}
        queue = CpuQueue(directory, settings, read_mem, read_cpu, read_rss, clock)
        if action == 'run':
            history = queue_eta.history_seconds(directory, project, cmd)
            default_min = settings.get('cpu_default_eta_min', DEFAULTS['cpu_default_eta_min'])
            eta_s, eta_source = queue_eta.effective_eta(declared_s, history, default_min * 60)
            if eta_source == 'default':
                print(f'cpu: no --eta given and no history; using default {default_min}m (pass --eta <time>)',
                      file=sys.stderr)
            return _run(queue, cmd, project, sleep, alert, eta_s=eta_s, eta_source=eta_source)
        result = queue.status()
        if args[1:] == ['--json']:
            print(json.dumps(result))
        else:
            _print_status(result)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'cpu: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
