#!/usr/bin/env python3
"""Start and supervise one approved Colab job per project."""

import argparse
import os
import re
from pathlib import Path
import subprocess
import sys
import time

import colab


def start(job_id, *, root=None, run=None):
    root = colab.project_root(root)
    with colab.edit_jobs(root) as ledger:
        if colab.tripped(root):
            raise colab.ColabError('Colab is tripped', 4)
        job = colab._job(ledger, job_id)
        if any(row['status'] == 'running' for row in ledger.values()):
            raise colab.ColabError('Another Colab job is running in this project')
        if job['status'] == 'approved' and job.get('approval'):
            sample = colab.usage(root, run=run, force=True)
            if not sample['signed_in']:
                raise colab.ColabError(colab.NOT_SET_UP, 2)
            balance = sample['balance']
            floor = colab.config(root)['colab_cu_floor']
            if balance is None or balance < floor:
                raise colab.ColabError('Colab balance is unknown or below the floor')
            now = time.time()
            if colab.consume_approval(job, now=now):
                Path(job['out']).mkdir(parents=True, exist_ok=True)
                supervisor = _launch_supervisor(job_id, root)
                job.update(status='running', supervisor_pid=supervisor.pid, started_at=now)
                return 0
    raise colab.ColabError(f'Colab job {job_id} needs a live approval for the current script')


def _launch_supervisor(job_id, root, *extra):
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), 'supervise', job_id, *extra],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )


def _argv(command, job_id, *args):
    executable = colab.binary()
    if executable is None:
        raise colab.ColabError(colab.NOT_SET_UP, 2)
    return [executable, command, '-s', f'hx-{job_id}', *args]


def _stop_vm(job_id, root, run):
    runner = subprocess.run if run is None else run
    try:
        runner(_argv('stop', job_id), cwd=root, stdin=subprocess.DEVNULL,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (colab.ColabError, OSError, subprocess.SubprocessError):
        pass


def _terminate(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def _stop_reason(job_id, root, deadline, now):
    row = colab.jobs(root, now=now).get(job_id)
    if row is None or row['status'] != 'running' or colab.tripped(root):
        return 'stopped'
    if now >= deadline:
        return 'cap_stopped'
    return None


# DEMO 2026-12-03 (owner chose "Smarter alert + docs"): the Drive grant is per Colab VM and cannot be cached, so a
# new runtime or a resume may ask again. Alert the owner only when the mount prints a sign-in prompt; a mount that
# succeeds by itself needs no drive-ok and sends no alert.
_SIGNIN = re.compile(r'accounts\.google\.com|authorize-for-drive|Go to this URL|Enter (your )?authorization|'
                     r'[Pp]ress Enter|[Ss]ign in', re.I)


def _signin_watch(log, start, job_id, root):
    sent = []

    def check():
        if sent:
            return
        try:
            with open(log.name, encoding='utf-8', errors='replace') as f:
                f.seek(start)
                text = f.read()
        except (OSError, TypeError, AttributeError):
            return
        if _SIGNIN.search(text):
            sent.append(1)
            print(f'Colab job {job_id}: Drive asks for sign-in. Open the Google page (or the URL above), sign in, '
                  f'then run ./hx colab drive-ok {job_id}', file=log, flush=True)
            _alert(root, f'Colab job {job_id} waits for your Drive sign-in: sign in on the Google page, '
                         f'then run ./hx colab drive-ok {job_id}')
    return check


def _watch(child, command, job_id, root, log, deadline, settings, run, clock, wait, signin=None):
    interval = settings['colab_check_s']
    next_check = clock() + interval
    while True:
        now = clock()
        reason = _stop_reason(job_id, root, deadline, now)
        if reason:
            return reason
        if signin:
            signin()
        return_code = child.poll()
        if return_code is not None:
            if signin:
                signin()
            if return_code != 0:
                print(f'colab {command} exited {return_code}', file=log, flush=True)
                return 'failed'
            return None
        delay = min(1, deadline - now)
        if command == 'exec':
            if now >= next_check:
                sample = colab.usage(root, run=run, now=now, force=True)
                balance, rate = sample['balance'], sample['rate']
                if balance is not None and rate is not None:
                    projected = balance - rate * (2 * interval / 3600)
                    if projected < settings['colab_cu_floor']:
                        return 'floor_stopped'
                next_check = now + interval
                continue
            delay = min(delay, next_check - now)
        if wait is None:
            try:
                child.wait(timeout=delay)
            except subprocess.TimeoutExpired:
                pass
        else:
            wait(delay)


# DEMO 2026-12-03 (cj-4dba06c3): the local colab CLI raised 'RuntimeError: Connection was lost.' after 4h40 and the
# supervisor stopped the VM, killing a healthy job. The kernel keeps running a cell when the exec client drops, so the
# job runs through a wrapper that records its result in the kernel (_hx_rc), and a lost connection reattaches with a
# small exec that queues behind the running cell and prints that result. The VM stops only when the job ended, the cap
# or the floor is reached, or the job is stopped.
# DEMO 2026-12-11 (cj-d26fbbac): a reattach ended in 'ReadTimeout: ... Read timed out' from the VM's proxy and the
# supervisor marked a live job failed. A network timeout or dropped HTTP link is a lost link too.
_LOST = re.compile(r'Connection was lost|ConnectionClosed|[Ww]eb[Ss]ocket\w* (?:closed|error)|Connection reset by peer'
                   r'|ReadTimeout|ConnectTimeout|Read timed out|TimeoutError|ConnectionError|RemoteDisconnected'
                   r'|Max retries exceeded|Connection aborted')
_RC = re.compile(r'^HX-RC: (\S+)$', re.M)
WRAPPER = 'hx_job.py'
REATTACH = 'hx_reattach.py'
REATTACH_MAX = 10
REATTACH_PAUSE_S = 30
# DEMO 2026-12-07 (cj-b3b9dfe4): the link dropped every 3-4 min while the job kept writing checkpoints, and the 10
# tries were counted over the whole job, so the supervisor marked it failed and stopped the VM with 4.5 h of cap left.
# A reattach that held the link REATTACH_HELD_S resets the count; after REATTACH_MAX quick drops in a row the owner
# is alerted once and reattaches go on every REATTACH_SLOW_PAUSE_S until the job ends, the cap, the floor or a stop.
REATTACH_HELD_S = 120
REATTACH_SLOW_PAUSE_S = 300


def _wrapper(job, directory):
    """Write the kernel wrapper for the job script; None when the script no longer matches the approval."""
    import hashlib
    try:
        source = Path(job['script']).read_bytes()
    except OSError:
        return None
    if hashlib.sha256(source).hexdigest() != job['script_sha256']:
        return None
    text = source.decode('utf-8')
    (directory / REATTACH).write_text("print('HX-RC: %s' % globals().get('_hx_rc'), flush=True)\n", encoding='utf-8')
    wrapper = directory / WRAPPER
    wrapper.write_text(
        '_hx_rc = None\n'
        'try:\n'
        f'    exec(compile({text!r}, {job["script"]!r}, "exec"), globals())\n'
        '    _hx_rc = 0\n'
        'except SystemExit as _hx_exit:\n'
        '    _hx_rc = 0 if _hx_exit.code in (None, 0) else 1\n'
        '    raise\n'
        'except BaseException:\n'
        '    _hx_rc = 1\n'
        '    raise\n', encoding='utf-8')
    return wrapper


def _log_since(log, start):
    try:
        log.flush()
        with open(log.name, encoding='utf-8', errors='replace') as text:
            text.seek(start)
            return text.read()
    except (OSError, AttributeError, TypeError):
        return ''


def _reattach(job, root, log, deadline, settings, run, clock, wait):
    """The exec client dropped while the job may still run in the kernel: wait for it and read its result."""
    job_id = job['id']
    launch = subprocess.Popen if run is None else run
    script = str(colab.state_dir(root) / job_id / REATTACH)
    attempt, total, alerted, unknown = 0, 0, False, 0
    while True:
        attempt += 1
        total += 1
        slow = attempt > REATTACH_MAX
        print(f'Colab job {job_id}: exec connection lost; the job keeps running on the VM. Reattach {total} '
              f'({attempt} in a row' + (', slow retry' if slow else f' of {REATTACH_MAX}') + ')',
              file=log, flush=True)
        reason = _stop_reason(job_id, root, deadline, clock())
        if reason:
            return reason
        if slow and not alerted:
            alerted = True
            _alert(root, f'Colab job {job_id}: the log link dropped {REATTACH_MAX} times in a row. The job keeps '
                         f'running on the VM until it ends or reaches its cap; the supervisor retries every '
                         f'{REATTACH_SLOW_PAUSE_S // 60} min. ./hx colab stop {job_id} ends it.')
        start, began = log.tell(), clock()
        child = launch(_argv('exec', job_id, '-f', script, '--timeout', '0'), cwd=root,
                       stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        if isinstance(child, subprocess.CompletedProcess):
            result = None if child.returncode == 0 else 'failed'
        else:
            try:
                result = _watch(child, 'exec', job_id, root, log, deadline, settings, run, clock, wait)
            finally:
                _terminate(child)
        text = _log_since(log, start)
        if result not in (None, 'failed'):
            return result
        found = _RC.findall(text)
        if result is None and found:
            if found[-1] == '0':
                return None
            print(f'Colab job {job_id} ended with result {found[-1]}', file=log, flush=True)
            return 'failed'
        if not _LOST.search(text):
            # An exec that failed for a reason not known as a dropped link still may not mean the job ended: retry it
            # like a drop, up to REATTACH_MAX in a row. A clean exit with no job result means the kernel lost it.
            unknown += 1
            if result is None or unknown >= REATTACH_MAX:
                print(f'Colab job {job_id}: reattach gave no job result', file=log, flush=True)
                return 'failed'
        else:
            unknown = 0
        if clock() - began >= REATTACH_HELD_S:
            attempt = 0
        pause = REATTACH_SLOW_PAUSE_S if attempt >= REATTACH_MAX else REATTACH_PAUSE_S
        pause = min(pause, max(0, deadline - clock()))
        if wait is None:
            time.sleep(pause)
        else:
            wait(pause)


def _phase(command, args, job, root, log, deadline, settings, run, clock, wait):
    job_id = job['id']
    launch = subprocess.Popen if run is None else run
    with colab._lock(root):
        reason = _stop_reason(job_id, root, deadline, clock())
        if reason:
            return reason
        if command == 'exec':
            wrapper = _wrapper(job, colab.state_dir(root) / job_id)
            if wrapper is None:
                print(f'Colab script changed for {job_id}', file=log, flush=True)
                return 'failed'
            args = [str(wrapper) if a == job['script'] else a for a in args]
        stdin, fifo = subprocess.DEVNULL, None
        if command == 'drivemount':
            # DEMO 2026-12-03: the mount asks for Enter after the Google sign-in page. With /dev/null it read EOF at
            # once and failed; a FIFO holds it until the owner runs ./hx colab drive-ok JOB_ID.
            fifo = colab.state_dir(root) / job_id / colab.DRIVE_FIFO
            try:
                fifo.unlink()
            except FileNotFoundError:
                pass
            os.mkfifo(fifo, 0o600)
            stdin = os.open(fifo, os.O_RDWR)
            print(f'Colab job {job_id}: Drive mount. If it asks for sign-in (each new runtime or resume can), sign in '
                  f'on the Google page, then run ./hx colab drive-ok {job_id}', file=log, flush=True)
        start = log.tell()
        try:
            child = launch(_argv(command, job_id, *args), cwd=root, stdin=stdin,
                           stdout=log, stderr=subprocess.STDOUT)
        except BaseException:
            _close_fifo(stdin, fifo)
            raise
    try:
        if isinstance(child, subprocess.CompletedProcess):
            result = None if child.returncode == 0 else 'failed'
        else:
            try:
                signin = _signin_watch(log, start, job_id, root) if command == 'drivemount' else None
                result = _watch(child, command, job_id, root, log, deadline, settings, run, clock, wait, signin)
            finally:
                _terminate(child)
    finally:
        _close_fifo(stdin, fifo)
    if result == 'failed' and command == 'exec' and _LOST.search(_log_since(log, start)):
        return _reattach(job, root, log, deadline, settings, run, clock, wait)
    if result is None and command == 'drivemount' and _mount_failed(log, start):
        # DEMO 2026-12-03: `colab drivemount` exits 0 after "ValueError: mount failed"; the job then ran without Drive.
        print(f'Drive mount failed for {job_id}; the job stops before exec', file=log, flush=True)
        return 'failed'
    return result


# DEMO 2026-12-07 (cj-fccc5550): after drive-ok the CLI printed 'Credentials propagated. Resuming mount...' and then
# 'TimeoutError: Timeout waiting for reply'; one failed mount failed the job and released the runtime. The grant stays
# valid on that VM, so a mount that timed out or lost its link is retried there (a new sign-in prompt alerts again).
_MOUNT_TRANSIENT = re.compile(r'TimeoutError|Timeout waiting|timed out|' + _LOST.pattern, re.I)
MOUNT_TRIES = 3
MOUNT_RETRY_PAUSE_S = 20


_MOUNT_FAILED = re.compile(r'mount failed|Traceback \(most recent call last\)|\w+Error:')


def _mount_failed(log, start):
    try:
        log.flush()
        with open(log.name, encoding='utf-8', errors='replace') as text:
            text.seek(start)
            return bool(_MOUNT_FAILED.search(text.read()))
    except (OSError, AttributeError, TypeError):
        return False


def _close_fifo(stdin, fifo):
    if fifo is None:
        return
    try:
        os.close(stdin)
    except OSError:
        pass
    try:
        fifo.unlink()
    except OSError:
        pass


def _alert(root, message):
    try:
        import spend_guard
        spend_guard.send_alert(spend_guard.Guard(root), message)
    except Exception:
        pass


def _cap_message(job_id):
    return f'Colab job {job_id} reached its time cap'


def supervise(job_id, *, root=None, run=None, clock=time.time, wait=None, reattach=False):
    """Run the claimed job. An injected runner can return a child for a watched phase. reattach: the VM and the
    job were started by an earlier supervisor that is gone (sweep restarted this one): only wait for the result."""
    root = colab.project_root(root)
    with colab._lock(root):
        job = colab._job(colab.jobs(root, now=clock()), job_id)
        if job['status'] != 'running' or job.get('supervisor_pid') != os.getpid():
            raise colab.ColabError(f'Colab job {job_id} is not claimed by this supervisor')

    status, message, exit_code = 'failed', None, 1
    try:
        cap = job['cap_min'] * 60
        deadline = job['started_at'] + cap
        new = ['--gpu', job['gpu']]
        if job['high_mem']:
            new.append('--high-mem')
        phases = [('new', new)]
        if not job['no_drive']:
            phases.append(('drivemount', []))
        execute = ['-f', job['script'], '--timeout', str(cap)]
        for value in job['env']:
            execute.extend(['--env', value])
        phases.append(('exec', execute))
        if reattach:
            phases = [('reattach', [])]

        settings = colab.config(root)
        directory = colab.state_dir(root) / job_id
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / 'log.txt').open('a', encoding='utf-8') as log:
            try:
                for command, args in phases:
                    tries = 0
                    while True:
                        tries += 1
                        mark = log.tell()
                        if command == 'reattach':
                            result = _reattach(job, root, log, deadline, settings, run, clock, wait)
                            break
                        result = _phase(command, args, job, root, log, deadline, settings, run, clock, wait)
                        if not (command == 'drivemount' and result == 'failed' and tries < MOUNT_TRIES
                                and _MOUNT_TRANSIENT.search(_log_since(log, mark))):
                            break
                        print(f'Colab job {job_id}: Drive mount timed out or lost its link; the grant stays on this '
                              f'VM, so the mount is retried ({tries + 1}/{MOUNT_TRIES})', file=log, flush=True)
                        pause = min(MOUNT_RETRY_PAUSE_S, max(0, deadline - clock()))
                        if wait is None:
                            time.sleep(pause)
                        else:
                            wait(pause)
                    if result:
                        status = result
                        break
                else:
                    status, exit_code = 'done', 0
            except (colab.ColabError, OSError, subprocess.SubprocessError) as exc:
                print(str(exc), file=log, flush=True)
                if isinstance(exc, colab.ColabError):
                    exit_code = exc.code

        if status == 'cap_stopped':
            message = _cap_message(job_id)
        elif status == 'floor_stopped':
            message = f'Colab job {job_id} would fall below the compute unit floor'
        if message:
            colab.trip(message, root=root, now=clock())
    finally:
        try:
            _stop_vm(job_id, root, run)
        finally:
            now = clock()
            with colab.edit_jobs(root, now=now) as ledger:
                row = ledger.get(job_id)
                if row and row['status'] == 'running' and row.get('supervisor_pid') == os.getpid():
                    row.update(status=status, finished_at=now)
    if message:
        _alert(root, message)
    return exit_code


def _job_log(root, job_id, line):
    """Append one line to the job log: every stop and supervisor restart says why."""
    try:
        directory = colab.state_dir(root) / job_id
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / 'log.txt').open('a', encoding='utf-8') as log:
            print(time.strftime('%Y-%m-%d %H:%M:%S ') + line, file=log, flush=True)
    except OSError:
        pass


def _stop_job(job_id, root, run, status, now, reason='stopped'):
    with colab.edit_jobs(root, now=now) as ledger:
        job = colab._job(ledger, job_id)
        if job['status'] == 'running':
            _job_log(root, job_id, f'Colab job {job_id} {status}: {reason}; its runtime is released')
            _stop_vm(job_id, root, run)
            job.update(status=status, finished_at=now, stop_reason=reason)


def stop(job_id, *, root=None, run=None):
    _stop_job(job_id, colab.project_root(root), run, 'stopped', time.time(), 'stopped by ./hx colab stop')
    return 0


def _alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def sweep(*, root=None, run=None, clock=time.time, launch=None):
    launch = launch or _launch_supervisor
    root = colab.project_root(root)
    now = clock()
    for job_id, job in colab.jobs(root, now=now).items():
        if job['status'] != 'running':
            continue
        started = job.get('started_at')
        if started is not None and now >= started + job['cap_min'] * 60:
            message = _cap_message(job_id)
            colab.trip(message, root=root, now=now)
            _stop_job(job_id, root, run, 'cap_stopped', now, 'reached its time cap')
            _alert(root, message)
        elif colab.tripped(root):
            _stop_job(job_id, root, run, 'stopped', now, 'the Colab guard is tripped')
        elif not _alive(job.get('supervisor_pid')):
            _restart_supervisor(job_id, root, run, now, launch)


# DEMO 20261207-112905 (cj-40a1f81d): the machine restarted at 11:26 and took the supervisor with it; 23 s later the
# SessionStart sweep saw a dead supervisor pid, stopped the healthy job and released its runtime with no log line.
# The job runs on the Colab VM, not here: a gone supervisor is restarted in reattach mode. After SUPERVISOR_RESTARTS
# restarts (one that dies at once would come back at every hook) the job is stopped, logged and the owner alerted.
SUPERVISOR_RESTARTS = 5


def _restart_supervisor(job_id, root, run, now, launch):
    message = None
    with colab.edit_jobs(root, now=now) as ledger:
        job = colab._job(ledger, job_id)
        old = job.get('supervisor_pid')
        if job['status'] != 'running' or _alive(old):
            return
        restarts = job.get('supervisor_restarts', 0) + 1
        if restarts > SUPERVISOR_RESTARTS:
            reason = (f'its supervisor died {restarts} times (last pid {old}); '
                      f'the limit is {SUPERVISOR_RESTARTS} restarts')
            _job_log(root, job_id, f'Colab job {job_id} stopped: {reason}; its runtime is released')
            _stop_vm(job_id, root, run)
            job.update(status='stopped', finished_at=now, stop_reason=reason)
            message = f'Colab job {job_id} stopped: {reason}. See its log.txt.'
        else:
            try:
                child = launch(job_id, root, '--reattach')
            except OSError as exc:
                _job_log(root, job_id, f'Colab job {job_id}: supervisor pid {old} is gone and the restart '
                                       f'failed: {exc}; the next sweep tries again')
                return
            job.update(supervisor_pid=child.pid, supervisor_restarts=restarts)
            _job_log(root, job_id, f'Colab job {job_id}: supervisor pid {old} is gone (machine restart or kill); '
                                   f'the job keeps running on the VM, so supervisor pid {child.pid} reattaches '
                                   f'(restart {restarts} of {SUPERVISOR_RESTARTS})')
            message = (f'Colab job {job_id}: its supervisor was gone (machine restart?); restarted, it reattaches '
                       f'to the running job. ./hx colab stop {job_id} ends it.')
    if message:
        _alert(root, message)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('supervise',))
    parser.add_argument('job_id')
    parser.add_argument('--reattach', action='store_true')
    args = parser.parse_args(argv)
    try:
        return supervise(args.job_id, root=Path.cwd(), reattach=args.reattach)
    except (colab.ColabError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return exc.code if isinstance(exc, colab.ColabError) else 1


if __name__ == '__main__':
    sys.exit(main())
