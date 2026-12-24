#!/usr/bin/env python3
"""Exercise the GPU lease CLI with local processes and injected GPU probes."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import scratch_tmp  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gpu_lease  # noqa: E402


CHILD = '''
import json, os, sys, time
from pathlib import Path

marker, release = map(Path, sys.argv[1:3])
info = dict(pid=os.getpid(), pgid=os.getpgrp(), lease=os.environ['HX_GPU_LEASE'])
tmp = marker.with_suffix('.tmp')
tmp.write_text(json.dumps(info))
tmp.replace(marker)
deadline = time.monotonic() + 20
while not release.exists():
    if time.monotonic() > deadline:
        sys.exit(99)
    time.sleep(.01)
sys.exit(int(sys.argv[3]))
'''


def watch_until_exit(_pid, *, stop_event, **_kwargs):
    stop_event.wait(20)
    return ''


@dataclass
class Job:
    cmd: list
    marker: Path
    release: Path
    waiting: threading.Event
    result: Future


class LeaseTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(tempfile.TemporaryDirectory())
        self.directory = Path(directory)
        contexts.enter_context(mock.patch.dict(os.environ, HARNESS_GPU_DIR=directory))
        contexts.enter_context(mock.patch.object(gpu_lease.gpu_watchdog, 'watch', watch_until_exit))
        self.maps = {}
        self.memory_used = 0
        self.utilization = 0
        self.total = 16000
        self.jobs = []
        self.poll = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.cleanup_jobs)

    def cleanup_jobs(self):
        self.maps.clear()
        self.memory_used = self.utilization = 0
        for job in self.jobs:
            job.release.touch()
        self.pool.shutdown(wait=True)

    def read_smi(self, fields):
        if fields == 'memory.used,utilization.gpu':
            return f'{self.memory_used}, {self.utilization}\n'
        self.assertEqual(fields, 'memory.total')
        return f'{self.total}\n'

    def cli(self, argv, **options):
        return gpu_lease.main(argv, root=self.directory, read_maps=self.maps.get,
                              read_smi=self.read_smi, **options)

    def status(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli(['status', '--json']), 0)
        return json.loads(output.getvalue())

    def start(self, name, *, vram=None, code=0):
        marker = self.directory / name
        release = marker.with_suffix('.release')
        cmd = [sys.executable, '-c', CHILD, str(marker), str(release), str(code)]
        waiting = threading.Event()
        deadline = time.monotonic() + 12

        def sleep(seconds):
            self.assertEqual(seconds, 5)
            if time.monotonic() > deadline:
                raise TimeoutError(f'{name} waited too long for its lease')
            waiting.set()
            self.poll.wait(.025)

        args = ['run'] if vram is None else ['run', '--vram', str(vram)]
        job = Job(cmd, marker, release, waiting,
                  self.pool.submit(self.cli, args + ['--no-pause', 'test job', '--', *cmd], sleep=sleep))
        self.jobs.append(job)
        return job

    def started(self, job):
        deadline = time.monotonic() + 8
        while not job.marker.exists() and not job.result.done() and time.monotonic() < deadline:
            self.poll.wait(.01)
        self.assertTrue(job.marker.exists(), f'{job.marker.name} did not start')
        return json.loads(job.marker.read_text())

    def waiting(self, job):
        self.assertTrue(job.waiting.wait(8), f'{job.marker.name} did not wait')
        self.assertFalse(job.marker.exists())
        self.assertFalse(job.result.done())

    def finish(self, job, code=0):
        job.release.touch()
        self.assertEqual(job.result.result(timeout=8), code)

    def test_second_exclusive_run_waits_until_first_exits(self):
        first = self.start('first', code=7)
        first_info = self.started(first)
        second = self.start('second')
        self.waiting(second)
        state = self.status()
        self.assertEqual([entry['id'] for entry in state['holders']], [first_info['lease']])
        self.assertEqual([entry['cmd'] for entry in state['queue']], [second.cmd])
        self.finish(first, code=7)
        second_info = self.started(second)
        self.assertEqual(second_info['pid'], second_info['pgid'])
        self.assertNotEqual(second_info['lease'], first_info['lease'])
        self.finish(second)

    def test_dead_pid_lease_and_ticket_are_reaped(self):
        pid = os.getpid()
        start = gpu_lease._process(pid).start_time
        record = dict(id='dead', pid=2**30, start_time=1, pgid=2**30,
                      boot_id=gpu_lease._boot_id(), project=str(self.directory),
                      cmd=['true'], vram_mib=None, queued_at=1)
        reused = dict(record, id='reused', pid=pid, start_time=start + 1)
        old_boot = dict(record, id='old-boot', pid=pid, start_time=start, boot_id='old')
        path = self.directory / 'state.json'
        path.write_text(json.dumps({'holders': [record, reused], 'queue': [record, old_boot]}))
        state = self.status()
        self.assertEqual(state['holders'], [])
        self.assertEqual(state['queue'], [])
        self.assertEqual(json.loads(path.read_text()), {'holders': [], 'queue': []})

    def test_vram_jobs_share_up_to_total_and_fifo_holds_behind_exclusive(self):
        first = self.start('first', vram=7000)
        self.started(first)
        self.memory_used = 7500
        second = self.start('second', vram=9000)
        self.started(second)
        self.assertEqual([entry['vram_mib'] for entry in self.status()['holders']], [7000, 9000])
        overflow = self.start('overflow', vram=1)
        self.waiting(overflow)
        self.finish(second)
        self.started(overflow)

        exclusive = self.start('exclusive')
        self.waiting(exclusive)
        later = self.start('later', vram=6000)
        self.waiting(later)
        self.finish(overflow)
        later.waiting.clear()
        self.waiting(later)
        self.assertEqual([entry['cmd'] for entry in self.status()['queue']],
                         [exclusive.cmd, later.cmd])
        self.memory_used = 0
        self.finish(first)
        self.started(exclusive)
        self.waiting(later)
        self.finish(exclusive)
        self.started(later)
        self.finish(later)

    def test_external_gpu_use_blocks_grant_and_is_never_signalled(self):
        external = os.getpid()
        self.maps[external] = 'mapped /usr/lib/libcuda.so.1'
        self.memory_used = 3001
        self.utilization = 51
        with mock.patch.object(os, 'kill') as kill, mock.patch.object(os, 'killpg') as killpg:
            job = self.start('external')
            self.waiting(job)
            self.assertEqual(self.status()['external_pids'], [external])
            self.memory_used = self.utilization = 0
            job.waiting.clear()
            self.waiting(job)

            self.memory_used = 3001
            del self.maps[external]
            job.waiting.clear()
            self.waiting(job)
            self.assertEqual(self.status()['external_pids'], [])
            self.utilization = 51
            self.memory_used = 3000
            job.waiting.clear()
            self.waiting(job)
            self.utilization = 50
            self.started(job)
            self.finish(job)
            kill.assert_not_called()
            killpg.assert_not_called()

    def test_a_watchdog_stop_prints_its_reason_and_status_shows_it(self):
        reason = 'shared GPU memory spill +797 MiB over baseline (61 -> 858 MiB) on 2 samples'

        def hang(pid, *, log_path, cmd, project, **_kwargs):
            gpu_lease.gpu_watchdog.append_log(reason, pgid=pid, cmd=cmd, project=project, log_path=log_path)
            return reason

        self.assertIsNone(self.status()['last_watchdog_stop'])
        errors = io.StringIO()
        with mock.patch.object(gpu_lease.gpu_watchdog, 'watch', hang), redirect_stderr(errors):
            code = self.cli(['run', '--no-pause', 'test job', '--', sys.executable, '-c', 'pass'])
        self.assertEqual(code, gpu_lease.gpu_watchdog.EXIT_GPU_HANG)
        self.assertIn('watchdog stopped the job (exit 86): ' + reason, errors.getvalue())
        self.assertIn('the card was full', errors.getvalue())
        self.assertIn(str(self.directory / 'watchdog.log'), errors.getvalue())
        self.assertIn('reason=' + reason, self.status()['last_watchdog_stop'])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli(['status']), 0)
        self.assertIn('last watchdog stop: ', output.getvalue())
        self.assertIn(reason, output.getvalue())

    def test_queue_off_refuses_new_jobs(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli(['off']), 0)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(self.cli(['run', '--no-pause', 'x', '--', 'true']), 2)
        self.assertIn('turned the GPU queue off', errors.getvalue())
        self.assertTrue(self.status()['queue_off'])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli(['on']), 0)
        job = self.start('after')
        self.started(job)
        self.finish(job)

    def test_status_says_why_the_queue_waits(self):
        self.memory_used = 5134
        job = self.start('blocked', vram=100)
        self.waiting(job)
        state = self.status()
        self.assertEqual(state['holders'], [])
        self.assertIn('GPU busy: 5134 MiB', state['waiting_reason'])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli(['status']), 0)
        self.assertIn('queue waits: GPU busy: 5134 MiB used outside the queue', output.getvalue())

    def test_status_lists_holder_and_queue(self):
        self.memory_used = 512
        first = self.start('holder')
        info = self.started(first)
        self.maps[info['pid']] = 'mapped /usr/lib/libnvidia-test.so'
        second = self.start('queued', vram=100)
        self.waiting(second)
        state = self.status()
        self.assertEqual([(h['id'], h['pid'], h['cmd'], h['vram_mib']) for h in state['holders']],
                         [(info['lease'], info['pid'], first.cmd, None)])
        self.assertEqual([(q['pid'], q['cmd'], q['vram_mib']) for q in state['queue']],
                         [(os.getpid(), second.cmd, 100)])
        self.assertEqual(state['external_pids'], [])
        self.assertEqual(state['memory_used_mib'], 512)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli(['status']), 0)
        self.assertIn('holders (1)', output.getvalue())
        self.assertIn('queue (1)', output.getvalue())
        self.finish(first)
        self.started(second)
        self.finish(second)

    def lease_queue(self, grace=None):
        config = dict(gpu_lease.DEFAULTS)
        if grace is not None:
            config['gpu_yield_grace_s'] = grace
        return gpu_lease.LeaseQueue(self.directory, config, self.maps.get, self.read_smi)

    def spawn(self, source='import time; time.sleep(30)', *args):
        child = subprocess.Popen([sys.executable, '-c', source, *args], start_new_session=True)

        def stop():
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        self.addCleanup(stop)
        return child

    def ticket(self, lease_id, cmd, **fields):
        pid = os.getpid()
        return dict(dict(id=lease_id, pid=pid, start_time=gpu_lease._process(pid).start_time, pgid=pid,
                         boot_id=gpu_lease._boot_id(), project=str(self.directory), cmd=cmd,
                         vram_mib=None, queued_at=time.time()), **fields)

    def test_yield_granted_only_when_idle(self):
        self.assertEqual(self.cli(['run', '--yield', '--', sys.executable, '-c', 'pass']), 0)
        queue = self.lease_queue()
        queue.enqueue('yield-idle', self.directory, ['idle'], None, 'yield')
        self.assertTrue(queue.launch_head('yield-idle', self.spawn))
        holder, = self.status()['holders']
        self.assertEqual((holder['id'], holder['lease_class']), ('yield-idle', 'yield'))
        queue.enqueue('yield-second', self.directory, ['second'], None, 'yield')
        self.assertFalse(queue.launch_head('yield-second', self.spawn))    # a yield holder exists
        queue.release('yield-idle')
        queue.enqueue('normal', self.directory, ['normal'], None)
        self.assertTrue(queue.launch_head('normal', self.spawn))
        self.assertFalse(queue.launch_head('yield-second', self.spawn))    # a normal holder exists
        state = self.status()
        self.assertEqual([h['id'] for h in state['holders']], ['normal'])
        self.assertNotIn('lease_class', state['holders'][0])
        self.assertEqual([q['id'] for q in state['queue']], ['yield-second'])
        queue.release('normal')
        self.assertTrue(queue.launch_head('yield-second', self.spawn))
        self.assertEqual([h['id'] for h in self.status()['holders']], ['yield-second'])

    def test_yield_never_granted_while_queued(self):
        queue = self.lease_queue()
        queue.enqueue('yield', self.directory, ['review'], None, 'yield')
        queue.enqueue('normal', self.directory, ['train'], None)
        self.assertEqual([q['id'] for q in self.status()['queue']], ['yield', 'normal'])
        self.assertFalse(queue.launch_head('yield', self.spawn))
        self.assertTrue(queue.launch_head('normal', self.spawn))
        self.assertFalse(queue.launch_head('yield', self.spawn))
        queue.enqueue('later', self.directory, ['eval'], None)
        queue.release('normal')
        self.assertFalse(queue.launch_head('yield', self.spawn))           # 'later' is still queued
        self.assertTrue(queue.launch_head('later', self.spawn))
        state = self.status()
        self.assertEqual([h['id'] for h in state['holders']], ['later'])
        self.assertEqual([q['id'] for q in state['queue']], ['yield'])
        queue.release('later')
        self.assertTrue(queue.launch_head('yield', self.spawn))

    def test_yield_preempted_by_normal_request(self):
        grace = .5
        queue = self.lease_queue(grace)
        ready = self.directory / 'ready'
        stubborn = ('import pathlib, signal, sys, time\n'
                    'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                    'pathlib.Path(sys.argv[1]).touch()\n'
                    'time.sleep(30)\n')
        children = []

        def launch(source=stubborn):
            children.append(self.spawn(source, str(ready)))
            return children[-1]

        queue.enqueue('yield', self.directory, ['review'], None, 'yield')
        self.assertTrue(queue.launch_head('yield', launch))
        child = children[-1]
        self.assertEqual(os.getpgid(child.pid), child.pid)
        self.assertNotEqual(child.pid, os.getpgrp())
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(ready.exists(), 'yield child did not start')
        with mock.patch.object(gpu_lease.os, 'killpg', wraps=os.killpg) as killpg:
            started = time.monotonic()
            queue.enqueue('normal', self.directory, ['train'], None)
            elapsed = time.monotonic() - started
        self.assertEqual(killpg.call_args_list,
                         [mock.call(child.pid, signal.SIGTERM), mock.call(child.pid, signal.SIGKILL)])
        self.assertGreaterEqual(elapsed, grace)
        self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)
        self.assertEqual(self.status()['holders'], [])
        self.assertTrue(queue.launch_head('normal', self.spawn))
        self.assertEqual([h['id'] for h in self.status()['holders']], ['normal'])

        # A launch_head poll that finds a normal ticket waiting behind a yield holder preempts it too;
        # a child that obeys SIGTERM is never sent SIGKILL.
        queue.release('normal')
        queue.enqueue('yield-again', self.directory, ['review'], None, 'yield')
        self.assertTrue(queue.launch_head('yield-again', lambda: launch('import time; time.sleep(30)')))
        polite = children[-1]
        path = self.directory / 'state.json'
        state = json.loads(path.read_text())
        state['queue'].append(self.ticket('poll', ['eval']))
        path.write_text(json.dumps(state))
        with mock.patch.object(gpu_lease.os, 'killpg', wraps=os.killpg) as killpg:
            self.assertTrue(queue.launch_head('poll', self.spawn))
        self.assertEqual(killpg.call_args_list, [mock.call(polite.pid, signal.SIGTERM)])
        self.assertEqual(polite.wait(timeout=5), -signal.SIGTERM)
        self.assertEqual([h['id'] for h in self.status()['holders']], ['poll'])

    def test_status_marks_yield(self):
        pid = os.getpid()
        project = str(self.directory)
        state = {'holders': [self.ticket('normal-holder', ['train']),
                             self.ticket('yield-holder', ['review'], lease_class='yield')],
                 'queue': [self.ticket('normal-ticket', ['eval'], vram_mib=100),
                           self.ticket('yield-ticket', ['review', 'again'], lease_class='yield')]}
        (self.directory / 'state.json').write_text(json.dumps(state))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli(['status']), 0)
        lines = output.getvalue().splitlines()

        def line(lease_id):
            return next(text for text in lines if text.startswith(f'  {lease_id} '))

        self.assertEqual(line('normal-holder'), f'  normal-holder pid {pid} exclusive {project} train')
        self.assertEqual(line('normal-ticket'), f'  normal-ticket pid {pid} 100 MiB {project} eval')
        self.assertEqual(line('yield-holder'), f'  yield-holder pid {pid} exclusive [yield] {project} review')
        self.assertEqual(line('yield-ticket'),
                         f'  yield-ticket pid {pid} exclusive [yield] {project} review again')
        self.assertIn('holders (2)', lines)
        self.assertIn('queue (2)', lines)


class ProcMapsProbeLogTest(unittest.TestCase):
    # bug 20261210-144440-VoiceCloner: the probe warned per watchdog sample into the job's stderr
    def setUp(self):
        gpu_lease._MAPS_WARNED.clear()

    def probe(self, error):
        def read_maps(pid):
            raise error
        with self.assertLogs(gpu_lease.LOG, level='DEBUG') as logs:
            gpu_lease.LOG.debug('marker')
            gpu_lease._external_pids([], read_maps)
            gpu_lease._external_pids([], read_maps)
        return [r for r in logs.records if r.levelname == 'WARNING']

    def test_permission_denied_maps_never_warn(self):
        self.assertEqual(self.probe(PermissionError('denied')), [])

    def test_other_read_errors_warn_once_per_process(self):
        warned = self.probe(OSError('io'))
        self.assertEqual(len(warned), 1, warned)
        self.assertIn('could not read', warned[0].getMessage())


if __name__ == '__main__':
    unittest.main()
