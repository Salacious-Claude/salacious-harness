#!/usr/bin/env python3
"""Exercise the CPU queue with a temporary HARNESS_CPU_DIR and injected RAM, CPU and RSS readers."""

import json
import os
from pathlib import Path
import sys
import signal
import subprocess
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cpu_lease  # noqa: E402


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class CpuQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cpu-lease-test-')
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / 'harness-cpu'
        env = mock.patch.dict(os.environ, {'HARNESS_CPU_DIR': str(self.dir)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('HX_CPU_SLOT', None)
        os.environ.pop('HX_CPU_QUEUE_FILE', None)
        self.mem = (16.0, 32.0)
        self.cpu = 10.0
        self.clock = Clock()
        self.alerts = []

    def read_mem(self):
        return self.mem

    def read_cpu(self):
        return self.cpu

    def read_rss(self, _pgid):
        return 0.0

    def queue(self, **config):
        settings = {**cpu_lease.DEFAULTS, **config}
        return cpu_lease.CpuQueue(Path(cpu_lease.cpu_dir()), settings, self.read_mem, self.read_cpu,
                                  self.read_rss, self.clock)

    def state(self):
        return json.loads((self.dir / 'state.json').read_text(encoding='utf-8'))

    def test_waiters_are_granted_in_fifo_order(self):
        queue = self.queue(cpu_slots=3)
        for lease in ('a', 'b', 'c'):
            queue.enqueue(lease, 'proj', ['job', lease])
            self.clock.now += 1
        self.assertFalse(queue.poll('b'))
        self.assertFalse(queue.poll('c'))
        self.assertTrue(queue.poll('a'))
        self.assertFalse(queue.poll('c'))
        self.assertTrue(queue.poll('b'))
        self.assertTrue(queue.poll('c'))
        state = self.state()
        self.assertEqual([h['id'] for h in state['holders']], ['a', 'b', 'c'])
        self.assertEqual(state['queue'], [])
        self.assertEqual(Path(cpu_lease.cpu_dir()), self.dir)

    def test_no_more_than_cpu_slots_holders(self):
        queue = self.queue(cpu_slots=2)
        for lease in ('a', 'b', 'c'):
            queue.enqueue(lease, 'proj', ['job', lease])
        self.assertTrue(queue.poll('a'))
        self.assertTrue(queue.poll('b'))
        self.assertFalse(queue.poll('c'))
        # A full slot count never force-grants, however long the waiter waits.
        self.clock.now += 3600
        self.assertFalse(queue.poll('c'))
        self.assertEqual(len(self.state()['holders']), 2)
        self.assertIn('cpu_slots', queue.status()['waiting_reason'])
        queue.release('a')
        self.assertTrue(queue.poll('c'))
        self.assertEqual([h['id'] for h in self.state()['holders']], ['b', 'c'])
        self.assertIsNone(self.state()['last_forced_grant'])

    def test_low_free_ram_blocks_grant(self):
        queue = self.queue()
        queue.enqueue('a', 'proj', ['job'])
        self.mem = (7.9, 32.0)
        self.assertFalse(queue.poll('a'))
        status = queue.status()
        self.assertIn('RAM low', status['waiting_reason'])
        self.assertEqual(status['mem_available_gib'], 7.9)
        self.assertEqual([q['id'] for q in status['queue']], ['a'])
        self.mem = (8.0, 32.0)
        self.assertTrue(queue.poll('a'))
        self.assertEqual([h['id'] for h in self.state()['holders']], ['a'])

    def test_busy_cpu_blocks_grant(self):
        queue = self.queue()
        queue.enqueue('a', 'proj', ['job'])
        self.cpu = 80.0
        self.assertFalse(queue.poll('a'))
        self.assertIn('CPU busy', queue.status()['waiting_reason'])
        self.cpu = 79.0
        self.assertTrue(queue.poll('a'))
        self.assertEqual([h['id'] for h in self.state()['holders']], ['a'])

    def test_forced_grant_after_wait_limit_is_logged(self):
        self.mem = (1.0, 32.0)
        self.cpu = 95.0
        job = [sys.executable, '-c',
               'import os, sys; sys.exit(5 if os.environ.get("HX_CPU_SLOT") else 3)']
        code = cpu_lease.main(['run', '--', *job], root=self.tmp.name, config={},
                              read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                              sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
        self.assertEqual(code, 5)
        # Granted only after cpu_force_after_min (10 min) of polls every cpu_poll_s (2 s).
        self.assertEqual(sum(self.clock.slept), 600)
        self.assertTrue(all(s == 2 for s in self.clock.slept))
        state = self.state()
        self.assertEqual(state['holders'], [])
        forced = state['last_forced_grant']
        self.assertEqual((forced['mem_available_gib'], forced['mem_total_gib'], forced['cpu_pct']),
                         (1.0, 32.0, 95.0))
        self.assertEqual(forced['cmd'], job)
        log = (self.dir / 'cpu.log').read_text(encoding='utf-8')
        self.assertIn('forced grant', log)
        self.assertIn('mem_available_gib=1.0', log)
        self.assertIn('cpu_pct=95.0', log)
        self.assertEqual(self.alerts, [])


    def test_stopped_job_frees_its_slot_and_takes_it_back_on_resume(self):
        job = subprocess.Popen(['sleep', '60'], start_new_session=True)
        self.addCleanup(job.wait)
        self.addCleanup(job.kill)
        queue = self.queue(cpu_slots=1)
        queue.enqueue('a', 'proj', ['job', 'a'])
        self.assertTrue(queue.poll('a'))
        queue.adopt('a', job.pid)
        queue.enqueue('b', 'proj', ['job', 'b'])
        self.assertFalse(queue.poll('b'))

        def signal_and_wait(sig, stopped):
            os.killpg(job.pid, sig)
            for _ in range(200):
                if (cpu_lease._process(job.pid).state == 'T') == stopped:
                    return
                time.sleep(0.01)
            self.fail('job did not change state')

        signal_and_wait(signal.SIGSTOP, True)
        self.assertTrue(queue.status()['holders'][0]['suspended'])
        # What a waiter on older code reads: state.json's holders, counted with len().
        def old_view():
            path = queue.directory / 'state.json'
            return [h['id'] for h in json.loads(path.read_text())['holders']]
        self.assertEqual(old_view(), [])
        self.assertTrue(queue.poll('b'))
        signal_and_wait(signal.SIGCONT, False)
        queue.check_overruns()  # the holder's own watcher thread calls this
        self.assertEqual(sorted(old_view()), ['a', 'b'])
        queue.enqueue('c', 'proj', ['job', 'c'])
        self.assertFalse(queue.poll('c'))
        self.assertFalse(queue.status()['holders'][0]['suspended'])


if __name__ == '__main__':
    unittest.main()
