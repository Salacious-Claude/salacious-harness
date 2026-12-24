#!/usr/bin/env python3
"""A ./hx gpu run job that is heavy (cpu_preflight.heavy) or has --cpu also takes a CPU slot; others take none."""

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import scratch_tmp  # noqa: F401

HARNESS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARNESS))
import cpu_lease  # noqa: E402
import cpu_preflight  # noqa: E402
import gpu_lease  # noqa: E402

# Readings never block a CPU grant; the poll loop stays fast.
OPEN_CONFIG = {'cpu_min_free_gib': 0, 'cpu_busy_pct': 101, 'cpu_poll_s': 0.05, 'cpu_warn_ram_pct': 100}

JOB = '''
import json, os, sys

def read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None

info = dict(pid=os.getpid(), slot=os.environ.get('HX_CPU_SLOT'), lease=os.environ.get('HX_GPU_LEASE'),
            cpu=read(sys.argv[2]), gpu=read(sys.argv[3]))
with open(sys.argv[1], 'w') as f:
    json.dump(info, f)
'''


def watch_until_exit(_pid, *, stop_event, **_kwargs):
    stop_event.wait(20)
    return ''


def read_smi(fields):
    return '0, 0\n' if fields == 'memory.used,utilization.gpu' else '16000\n'


class GpuCpuSlotTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='hx-test-gpu-cpu-'))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.gpu_dir, self.cpu_dir = self.dir / 'gpu', self.dir / 'cpu'
        self.cpu_dir.mkdir()
        self.cpu_state, self.gpu_state = self.cpu_dir / 'state.json', self.gpu_dir / 'state.json'
        env = mock.patch.dict(os.environ, HARNESS_GPU_DIR=str(self.gpu_dir), HARNESS_CPU_DIR=str(self.cpu_dir),
                              HARNESS_DISK_DIR=str(self.dir / 'disk'))
        env.start()
        self.addCleanup(env.stop)
        for name in ('HX_CPU_SLOT', 'HX_GPU_LEASE', 'HX_GPU_QUEUE_FILE', 'HX_CPU_QUEUE_FILE'):
            os.environ.pop(name, None)
        watch = mock.patch.object(gpu_lease.gpu_watchdog, 'watch', watch_until_exit)
        watch.start()
        self.addCleanup(watch.stop)
        self.out = self.dir / 'out.json'
        self.write_config()

    def write_config(self, **overrides):
        (self.cpu_dir / 'config.json').write_text(json.dumps({**OPEN_CONFIG, **overrides}), encoding='utf-8')

    def job(self, name):
        script = self.dir / name
        script.write_text(JOB, encoding='utf-8')
        return [sys.executable, str(script), str(self.out), str(self.cpu_state), str(self.gpu_state)]

    def run_gpu(self, *argv, sleep=time.sleep):
        with redirect_stderr(io.StringIO()):
            return gpu_lease.main(['run', '--eta', '1m', *argv], root=self.dir, read_maps={}.get,
                                  read_smi=read_smi, sleep=sleep)

    def info(self):
        return json.loads(self.out.read_text(encoding='utf-8'))

    def assert_held_both(self, info):
        self.assertTrue(info['slot'])
        self.assertEqual(info['slot'], info['lease'])
        self.assertEqual([(h['id'], h['pid']) for h in info['cpu']['holders']], [(info['slot'], info['pid'])])
        self.assertEqual(info['cpu']['queue'], [])
        self.assertEqual([(h['id'], h['pid']) for h in info['gpu']['holders']], [(info['lease'], info['pid'])])
        after = json.loads(self.cpu_state.read_text(encoding='utf-8'))
        self.assertEqual((after['holders'], after['queue']), ([], []))
        after = json.loads(self.gpu_state.read_text(encoding='utf-8'))
        self.assertEqual((after['holders'], after['queue']), ([], []))

    def test_heavy_gpu_job_takes_a_cpu_slot(self):
        cmd = self.job('train_model.py')
        self.assertTrue(cpu_preflight.heavy(' '.join(cmd), env={}))
        self.assertTrue(cpu_lease.gpu_job_wants_slot(cmd, False))
        self.assertEqual(self.run_gpu('--', *cmd), 0)
        self.assert_held_both(self.info())

    def test_cpu_flag_takes_a_cpu_slot(self):
        cmd = self.job('plain_job.py')
        self.assertIsNone(cpu_preflight.heavy(' '.join(cmd), env={}))
        self.assertFalse(cpu_lease.gpu_job_wants_slot(cmd, False))
        self.assertTrue(cpu_lease.gpu_job_wants_slot(cmd, True))
        self.assertEqual(self.run_gpu('--cpu', '--', *cmd), 0)
        self.assert_held_both(self.info())

    def test_plain_gpu_job_takes_no_cpu_slot(self):
        self.assertEqual(self.run_gpu('--', *self.job('plain_job.py')), 0)
        info = self.info()
        self.assertIsNone(info['slot'])
        self.assertTrue(info['lease'])
        self.assertIsNone(info['cpu'])
        self.assertFalse(self.cpu_state.exists())

    def test_job_waits_in_cpu_queue_after_gpu_grant(self):
        self.write_config(cpu_slots=1)
        me = os.getpid()
        other = dict(id='other', pid=me, start_time=gpu_lease._process(me).start_time, boot_id=gpu_lease._boot_id(),
                     project='elsewhere', cmd=['sleep', '9'], queued_at=1.0, granted_at=time.time(), eta_s=None,
                     eta_source=None, skipped=0, skipped_at=None)
        self.cpu_state.write_text(json.dumps({'holders': [other], 'queue': []}), encoding='utf-8')
        seen = []

        def sleep(seconds):
            self.assertEqual(seconds, 0.05)
            self.assertLess(len(seen), 200)
            cpu = json.loads(self.cpu_state.read_text(encoding='utf-8'))
            gpu = json.loads(self.gpu_state.read_text(encoding='utf-8'))
            seen.append(dict(cpu=cpu, gpu=gpu, started=self.out.exists()))
            freed = {**cpu, 'holders': [h for h in cpu['holders'] if h['id'] != 'other']}  # keep the snapshot intact
            self.cpu_state.write_text(json.dumps(freed), encoding='utf-8')

        self.assertEqual(self.run_gpu('--', *self.job('train_model.py'), sleep=sleep), 0)
        self.assertEqual(len(seen), 1)
        waiting = seen[0]
        self.assertFalse(waiting['started'])
        self.assertEqual(len(waiting['gpu']['holders']), 1)
        lease = waiting['gpu']['holders'][0]['id']
        self.assertEqual([h['id'] for h in waiting['cpu']['holders']], ['other'])
        self.assertEqual([q['id'] for q in waiting['cpu']['queue']], [lease])
        info = self.info()
        self.assertEqual(info['slot'], lease)
        self.assert_held_both(info)

    def test_verify_and_nested_jobs_never_join(self):
        self.assertFalse(cpu_lease.gpu_job_wants_slot(['./hx', 'verify'], False, env={}))
        self.assertFalse(cpu_lease.gpu_job_wants_slot(['./hx', 'verify'], True, env={}))
        heavy = self.job('train_model.py')
        self.assertTrue(cpu_lease.gpu_job_wants_slot(heavy, False, env={}))
        self.assertFalse(cpu_lease.gpu_job_wants_slot(heavy, True, env={'HX_CPU_SLOT': 'outer'}))
        self.assertFalse(self.cpu_state.exists())

    def other_holder(self, **fields):
        """A live holder entry of another project; its PID is this test process."""
        me = os.getpid()
        return dict(id='other', pid=me, start_time=gpu_lease._process(me).start_time, boot_id=gpu_lease._boot_id(),
                    project='elsewhere', cmd=['sleep', '9'], queued_at=1.0, granted_at=time.time(), **fields)

    def gpu_status(self):
        return gpu_lease.LeaseQueue(self.gpu_dir, gpu_lease.DEFAULTS, {}.get, read_smi).status()

    def gpu_queue_row(self, *argv):
        """Run a job behind an exclusive GPU holder; its gpu status()['queue'] row while it waits."""
        self.gpu_dir.mkdir(exist_ok=True)
        other = self.other_holder(vram_mib=None, pgid=os.getpgrp())
        self.gpu_state.write_text(json.dumps({'holders': [other], 'queue': []}), encoding='utf-8')
        seen = []

        def sleep(_seconds):
            self.assertEqual(seen, [])    # the GPU is free after the first poll
            seen.append(self.gpu_status())
            gpu = json.loads(self.gpu_state.read_text(encoding='utf-8'))
            self.gpu_state.write_text(json.dumps({**gpu, 'holders': []}), encoding='utf-8')

        self.assertEqual(self.run_gpu(*argv, sleep=sleep), 0)
        status, = seen
        self.assertEqual([h['id'] for h in status['holders']], ['other'])
        row, = status['queue']
        self.assertEqual(row['id'], self.info()['lease'])
        return row

    def test_heavy_gpu_ticket_is_marked_wants_cpu(self):
        heavy, plain = self.job('train_model.py'), self.job('plain_job.py')
        for argv in (['--', *heavy], ['--cpu', '--', *plain], ['--pausable', '--', *heavy],
                     ['--no-pause', 'cannot checkpoint', '--', *heavy]):
            with self.subTest(argv=argv):
                self.assertIs(self.gpu_queue_row(*argv).get('wants_cpu'), True)

    def test_plain_gpu_ticket_has_no_wants_cpu(self):
        plain = self.job('plain_job.py')
        for argv in (['--', *plain], ['--pausable', '--', *plain],
                     ['--no-pause', 'cannot checkpoint', '--', *plain]):
            with self.subTest(argv=argv):
                self.assertNotIn('wants_cpu', self.gpu_queue_row(*argv))

    def test_wants_cpu_kept_on_the_gpu_holder_while_it_waits_for_cpu(self):
        self.write_config(cpu_slots=1)
        other = self.other_holder(eta_s=None, eta_source=None, skipped=0, skipped_at=None)
        self.cpu_state.write_text(json.dumps({'holders': [other], 'queue': []}), encoding='utf-8')
        cpu_queue = cpu_lease.CpuQueue(self.cpu_dir, {**cpu_lease.DEFAULTS, **OPEN_CONFIG, 'cpu_slots': 1},
                                       read_mem=lambda: (8.0, 16.0), read_cpu=lambda: 0, read_rss=lambda _pid: None)
        seen = []

        def sleep(_seconds):
            self.assertEqual(seen, [])    # the CPU slot is free after the first poll
            seen.append((self.gpu_status(), cpu_queue.status()))
            cpu_queue.release('other')

        self.assertEqual(self.run_gpu('--', *self.job('train_model.py'), sleep=sleep), 0)
        (gpu, cpu), = seen
        holder, = gpu['holders']
        self.assertIs(holder.get('wants_cpu'), True)
        self.assertEqual(gpu['queue'], [])
        self.assertEqual([q['id'] for q in cpu['queue']], [holder['id']])
        self.assertEqual(self.info()['lease'], holder['id'])


if __name__ == '__main__':
    unittest.main()
