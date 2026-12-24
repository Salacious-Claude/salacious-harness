#!/usr/bin/env python3
"""Exercise pausable GPU jobs with local processes and injected GPU probes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import scratch_tmp  # noqa: F401

HARNESS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARNESS))
import gpu_lease  # noqa: E402
import queue_eta  # noqa: E402


# Logs its events, keeps the job contract, and ends once its release file exists.
JOB = '''
import json, os, sys, time

name, log, release = sys.argv[1:4]
pause = os.environ.get('HX_PAUSE_FILE')

def note(event):
    with open(log, 'a') as out:
        out.write(json.dumps([name, event, os.environ.get('HX_RESUME')]) + '\\n')

note('start')
deadline = time.monotonic() + 20
while not os.path.exists(release):
    if pause and os.path.exists(pause):
        note('pause')
        sys.exit(75)
    if time.monotonic() > deadline:
        sys.exit(99)
    time.sleep(.01)
note('end')
'''

# A separate wrapper process: gpu_lease.main with the same injected probes as the tests below.
WRAPPER = '''
import sys, time

sys.path.insert(0, sys.argv[1])
import gpu_lease

def watch(_pid, *, stop_event, **_kwargs):
    stop_event.wait(20)
    return ''

def read_smi(fields):
    return '0, 0\\n' if fields == 'memory.used,utilization.gpu' else '16000\\n'

gpu_lease.gpu_watchdog.watch = watch
sys.exit(gpu_lease.main(sys.argv[3:], root=sys.argv[2], read_maps={}.get, read_smi=read_smi,
                        config={'gpu_poll_s': .02, 'gpu_pause_min_run_min': 0},
                        sleep=lambda _seconds: time.sleep(.02)))
'''


def watch_until_exit(_pid, *, stop_event, **_kwargs):
    stop_event.wait(20)
    return ''


class GpuPauseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='hx-test-gpu-pause-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.gpu_dir = self.directory / 'gpu'
        env = mock.patch.dict(os.environ, HARNESS_GPU_DIR=str(self.gpu_dir),
                              HARNESS_CPU_DIR=str(self.directory / 'cpu'),
                              HARNESS_DISK_DIR=str(self.directory / 'disk'))
        env.start()
        self.addCleanup(env.stop)
        for name in ('HX_GPU_QUEUE_FILE', 'HX_CPU_QUEUE_FILE', 'HX_CPU_SLOT', 'HX_PAUSE_FILE', 'HX_RESUME'):
            os.environ.pop(name, None)
        watch = mock.patch.object(gpu_lease.gpu_watchdog, 'watch', watch_until_exit)
        watch.start()
        self.addCleanup(watch.stop)
        self.script = self.directory / 'step_job.py'
        self.script.write_text(JOB, encoding='utf-8')
        self.log = self.directory / 'events.log'
        self.maps = {}
        self.deadline = time.monotonic() + 25
        self.names = []
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.cleanup_jobs)

    def cleanup_jobs(self):
        for name in self.names:
            self.release(name)
        self.pool.shutdown(wait=True)

    def read_smi(self, fields):
        if fields == 'memory.used,utilization.gpu':
            return '0, 0\n'
        self.assertEqual(fields, 'memory.total')
        return '16000\n'

    def sleep(self, _seconds):
        if time.monotonic() > self.deadline:
            raise TimeoutError('job waited too long for its lease')
        time.sleep(.01)

    def cli(self, argv, **options):
        return gpu_lease.main(argv, root=self.directory, read_maps=self.maps.get, read_smi=self.read_smi,
                              **{'sleep': self.sleep, **options})

    def refused(self, *argv):
        """stderr of a call that must exit 2 without queueing."""
        errors = io.StringIO()
        with redirect_stderr(errors):
            try:
                code = self.cli(list(argv))
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 2, argv)
        self.assertFalse((self.gpu_dir / 'state.json').exists(), argv)
        return errors.getvalue()

    def status(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli(['status', '--json']), 0)
        return json.loads(output.getvalue())

    def status_text(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli(['status']), 0)
        return output.getvalue()

    def job(self, name):
        self.names.append(name)
        return [sys.executable, str(self.script), name, str(self.log), str(self.directory / f'{name}.release')]

    def release(self, name):
        (self.directory / f'{name}.release').touch()

    def start(self, name, *flags, min_run=0):
        """Run a job through the CLI in a thread; min_run is what its own pause request demands of the holder."""
        return self.pool.submit(self.cli, ['run', *flags, '--', *self.job(name)],
                                config={'gpu_poll_s': .02, 'gpu_pause_min_run_min': min_run})

    def events(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]

    def until(self, check, what):
        while time.monotonic() < self.deadline:
            value = check()
            if value:
                return value
            time.sleep(.01)
        self.fail(f'timed out: {what}; events {self.events()}')

    def queue_log(self, event):
        path = self.gpu_dir / 'queue.log'
        lines = path.read_text(encoding='utf-8').splitlines() if path.exists() else []
        return [line for line in lines if line.split()[1] == event]

    def spawn(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)

        def stop():
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        self.addCleanup(stop)
        return child

    def pause_long_for_short(self):
        """Start a pausable job, then a short one that asks it to pause; returns (futures, paused status)."""
        long = self.start('long', '--pausable', '--eta', '2h')
        self.until(lambda: ['long', 'start', None] in self.events(), 'long starts')
        self.long_id = self.status()['holders'][0]['id']
        short = self.start('short', '--eta', '1m')
        self.until(lambda: ['short', 'start', None] in self.events(), 'short starts')

        def paused():
            state = self.status()
            return state if state['queue'] else None
        return long, short, self.until(paused, 'long is queued as paused')

    def test_default_eta_job_refused_without_flag(self):
        cmd = self.job('job')
        self.release('job')
        text = self.refused('run', '--', *cmd)
        for part in ('--pausable [--pause-cost T] -- cmd', '--no-pause "WHY" -- cmd', 'HX_PAUSE_FILE',
                     'code 75', 'HX_RESUME=1'):
            self.assertIn(part, text)
        self.refused('run', '--eta', '30m', '--', *cmd)
        self.refused('run', '--pausable', '--no-pause', 'why', '--', *cmd)
        self.refused('run', '--no-pause', ' ', '--', *cmd)
        self.refused('run', '--yield', '--pausable', '--', *cmd)
        self.refused('run', '--yield', '--no-pause', 'why', '--', *cmd)
        self.refused('run', '--pausable', '--pause-cost', 'bogus', '--', *cmd)
        self.assertEqual(self.events(), [])

        tickets = []
        enqueue = gpu_lease.LeaseQueue.enqueue

        def spy(queue, *args, **kwargs):
            tickets.append(kwargs)
            return enqueue(queue, *args, **kwargs)

        def accepted(*argv):
            # A fresh project root has no history, so every call here has the 60m default ETA.
            root = self.directory / f'project{len(tickets)}'
            with mock.patch.object(gpu_lease.LeaseQueue, 'enqueue', spy), redirect_stderr(io.StringIO()):
                code = gpu_lease.main(['run', *argv, '--', *cmd], root=root, read_maps=self.maps.get,
                                      read_smi=self.read_smi, sleep=self.sleep)
            self.assertEqual(code, 0, argv)
            return tickets[-1]

        ticket = accepted('--no-pause', 'cannot checkpoint')
        self.assertEqual((ticket['eta_s'], ticket['eta_source']), (3600, 'default'))
        self.assertEqual(ticket['extra'], {'no_pause': 'cannot checkpoint'})
        ticket = accepted('--pausable')
        self.assertEqual((ticket['eta_s'], ticket['eta_source']), (3600, 'default'))
        self.assertEqual((ticket['extra']['pausable'], ticket['extra']['pause_cost_s']), (True, 120))
        self.assertEqual(accepted('--pausable', '--pause-cost', '90s')['extra']['pause_cost_s'], 90)
        accepted('--eta', '29m')
        accepted('--yield')
        with mock.patch.dict(os.environ, HX_GPU_QUEUE_FILE=str(self.directory / 'marks')):
            accepted()

    def test_pause_request_marks_holder_paused(self):
        long, short, state = self.pause_long_for_short()
        holder, = state['holders']
        ticket, = state['queue']
        self.assertEqual(holder['cmd'][2], 'short')
        self.assertEqual(ticket['id'], self.long_id)
        self.assertEqual(ticket['resume_after'], holder['id'])
        self.assertIs(ticket['paused'], True)
        self.assertEqual(ticket['pauses'], 1)
        self.assertGreater(ticket['ran_s'], 0)
        self.assertAlmostEqual(ticket['eta_s'], 7200 - ticket['ran_s'])
        self.assertFalse(long.done())
        self.assertEqual(self.events(), [['long', 'start', None], ['long', 'pause', None],
                                         ['short', 'start', None]])
        line = next(text for text in self.status_text().splitlines() if text.startswith(f'  {self.long_id} '))
        self.assertIn('[pausable] [paused] pauses=1', line)
        self.assertEqual((len(self.queue_log('pause_request')), len(self.queue_log('pause'))), (1, 1))
        self.release('long')
        self.release('short')
        self.assertEqual((short.result(timeout=15), long.result(timeout=15)), (0, 0))

        # The request rules, on a fixed clock: minimum run, outside GPU use, withdrawal, remaining time.
        clock = [10_000.0]
        queue = gpu_lease.LeaseQueue(self.gpu_dir, dict(gpu_lease.DEFAULTS), self.maps.get, self.read_smi)
        path = queue.pause_path('held')

        def asked(minutes, waiter='next', eta_s=600):
            clock[0] = 10_000.0 + minutes * 60
            queue.enqueue(waiter, self.directory, ['eval'], None, eta_s=eta_s, eta_source='declared')
            self.assertFalse(queue.launch_head(waiter, self.spawn))
            row, = queue.status()['holders']
            self.assertEqual(path.exists(), row['pause_asked'])
            if row['pause_asked']:
                self.assertEqual((row['pause_for'], path.read_text(encoding='utf-8')), (waiter, waiter))
                self.assertIn('[pausable] [pause asked]', self.status_text())
            queue.release(waiter)    # the waiter leaves: the request is withdrawn
            self.assertFalse(path.exists())
            self.assertNotIn('pause_for', queue.status()['holders'][0])
            return row['pause_asked']

        with mock.patch.object(gpu_lease.time, 'time', lambda: clock[0]):
            queue.enqueue('held', self.directory, ['train'], None, eta_s=7200, eta_source='declared',
                          extra=dict(pausable=True, pause_cost_s=120, pauses=0, ran_s=0))
            self.assertTrue(queue.launch_head('held', self.spawn))
            self.assertFalse(asked(9))
            self.maps[os.getpid()] = 'mapped /usr/lib/libcuda.so.1'
            self.assertFalse(asked(10))
            self.maps.clear()
            self.assertTrue(asked(10))
            self.assertTrue(asked(107))     # 13m left > 10m + 2m
            self.assertFalse(asked(108))    # 12m left is not more than 10m + 2m
            self.assertFalse(asked(121, eta_s=1))    # overrun

    def test_resume_restores_paused_holder(self):
        long, short, _ = self.pause_long_for_short()
        third = self.start('third', '--eta', '30s', min_run=10)
        self.until(lambda: len(self.status()['queue']) == 2, 'third is queued')
        self.assertFalse(long.done())
        self.release('short')
        self.assertEqual(short.result(timeout=15), 0)
        self.until(lambda: ['long', 'start', '1'] in self.events(), 'long resumes')
        self.assertNotIn(['third', 'start', None], self.events())
        state = self.until(lambda: next((s for s in [self.status()] if s['holders']), None), 'long holds the lease')
        holder, = state['holders']
        self.assertEqual(holder['id'], self.long_id)
        self.assertEqual((holder['eta_s'], holder['pauses'], holder['paused']), (7200, 1, False))
        self.assertGreater(holder['ran_s'], 0)
        self.assertNotIn('resume_after', holder)
        self.assertEqual([ticket['cmd'][2] for ticket in state['queue']], ['third'])
        self.assertEqual(len(self.queue_log('resume')), 1)
        self.release('long')
        self.assertEqual(long.result(timeout=15), 0)
        self.release('third')
        self.assertEqual(third.result(timeout=15), 0)
        self.assertEqual([event[:2] for event in self.events()],
                         [['long', 'start'], ['long', 'pause'], ['short', 'start'], ['short', 'end'],
                          ['long', 'start'], ['long', 'end'], ['third', 'start'], ['third', 'end']])
        seconds, = queue_eta.history_seconds(self.gpu_dir, self.directory, holder['cmd'])
        self.assertGreater(seconds, holder['ran_s'])    # one record, with the first segment counted
        self.assertEqual(list(self.gpu_dir.glob('pause-*')), [])

    def test_paused_ticket_queue_order(self):
        def ticket(name, eta_s, queued_at, **fields):
            return dict(dict(id=name, eta_s=eta_s, queued_at=queued_at, skipped=0, skipped_at=None), **fields)

        def pick(tickets):
            chosen = queue_eta.pick(tickets, 1000.0, 3600, 3600)
            marked = [row['id'] for row in queue_eta.annotate(tickets, 1000.0, 3600, 3600) if row['next']]
            self.assertEqual(marked, [chosen['id']])
            return chosen['id']

        requester = ticket('requester', 600, 900.0)
        other = ticket('other', 60, 940.0)
        paused = ticket('paused', 5, 0.0, resume_after='requester')
        # The requester still waits: the paused ticket is not eligible, and the others keep their order.
        self.assertEqual(pick([requester, other]), 'other')
        self.assertEqual(pick([paused, requester, other]), 'other')
        self.assertEqual(pick([paused, requester]), 'requester')
        row = queue_eta.annotate([paused, requester], 1000.0, 3600, 3600)[0]
        self.assertEqual((row['score'], row['why']), (None, 'waits (paused)'))
        # The requester was granted or is gone: the paused ticket goes before every other one.
        slow = dict(paused, eta_s=90_000, queued_at=999.0)
        self.assertEqual(pick([other, slow]), 'paused')
        capped = ticket('capped', 60, -9000.0, skipped=1, skipped_at=-9000.0)
        self.assertEqual(pick([capped, slow]), 'paused')
        legacy = dict(id='legacy', queued_at=0.0)
        self.assertEqual(pick([legacy, slow]), 'paused')
        self.assertEqual(pick([slow, legacy, requester]), 'legacy')
        # A requester that is paused itself was granted once: it no longer holds back the first job.
        self.assertEqual(pick([slow, dict(requester, resume_after='other'), other]), 'paused')

    def test_pause_resume_end_to_end_two_real_children(self):
        def wrapper(name, *flags):
            child = subprocess.Popen(
                [sys.executable, '-c', WRAPPER, str(HARNESS), str(self.directory), 'run', *flags, '--',
                 *self.job(name)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

            def stop():
                if child.poll() is None:
                    child.kill()
                child.wait()
                child.stdout.close()
            self.addCleanup(stop)
            return child

        long = wrapper('long', '--pausable', '--eta', '2h')
        self.until(lambda: ['long', 'start', None] in self.events(), 'long starts')
        self.release('short')    # the short job ends by itself as soon as it runs
        short = wrapper('short', '--eta', '1m')
        output = short.communicate(timeout=20)[0]
        self.assertEqual(short.returncode, 0, output)
        self.release('long')
        output = long.communicate(timeout=20)[0]
        self.assertEqual(long.returncode, 0, output)
        self.assertEqual(self.events(), [
            ['long', 'start', None], ['long', 'pause', None],
            ['short', 'start', None], ['short', 'end', None],
            ['long', 'start', '1'], ['long', 'end', '1'],
        ])
        state = self.status()
        self.assertEqual((state['holders'], state['queue']), ([], []))
        self.assertEqual([len(self.queue_log(event)) for event in ('pause_request', 'pause', 'resume')], [1, 1, 1])


if __name__ == '__main__':
    unittest.main()
