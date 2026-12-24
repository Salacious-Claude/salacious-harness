#!/usr/bin/env python3
"""./hx cpu run and ./hx gpu run: disk claim at job start, release at job exit (temp dirs only)."""

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import scratch_tmp  # noqa: F401

HARNESS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARNESS))
import cpu_lease  # noqa: E402
import disk_cap  # noqa: E402
import disk_ledger  # noqa: E402
import disk_preflight  # noqa: E402
import gpu_lease  # noqa: E402

GIB = 1024 ** 3
FREE_GIB = 100  # fake free space of every drive; disk_warn_gib default is 50
OPEN_CONFIG = {'cpu_min_free_gib': 0, 'cpu_busy_pct': 101, 'cpu_poll_s': 0.05, 'cpu_warn_ram_pct': 100}
COPY = 'import shutil, sys; shutil.copy(sys.argv[1], sys.argv[2])'
TOUCH = 'import sys; open(sys.argv[1], "w").close(); sys.exit(int(sys.argv[2]))'


def fake_statvfs(_path):
    blocks = FREE_GIB * GIB // 4096
    return SimpleNamespace(f_bavail=blocks, f_bfree=blocks, f_blocks=4 * blocks, f_frsize=4096)


def watch_until_exit(_pid, *, stop_event, **_kwargs):
    stop_event.wait(20)
    return ''


def read_smi(fields):
    return '0, 0\n' if fields == 'memory.used,utilization.gpu' else '16000\n'


class DiskLeaseTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='hx-test-disk-lease-'))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.disk = self.dir / 'disk'
        self.marker = self.dir / 'started'
        self.seen = self.dir / 'claims-seen.json'
        env = mock.patch.dict(os.environ, HARNESS_CPU_DIR=str(self.dir / 'cpu'),
                              HARNESS_GPU_DIR=str(self.dir / 'gpu'), HARNESS_DISK_DIR=str(self.disk))
        env.start()
        self.addCleanup(env.stop)
        for key in ('HX_CPU_SLOT', 'HX_CPU_QUEUE_FILE', 'HX_GPU_QUEUE_FILE', 'HX_COPY_GIB'):
            os.environ.pop(key, None)
        for patch in (mock.patch.object(gpu_lease, '_disk_statvfs', fake_statvfs),
                      mock.patch.object(gpu_lease.gpu_watchdog, 'watch', watch_until_exit)):
            patch.start()
            self.addCleanup(patch.stop)
        gpu_lease._DISK_FAULT['logged'] = False

    def bulk(self, gib):
        """Make disk_preflight.assess report the job as a bulk copy of gib GiB onto self.dir."""
        found = dict(kind='rsync', destination=str(self.dir / 'dest'), drive=str(self.dir), via='ntfs',
                     size=gib * GIB, bytes=gib * GIB, inner_sha=None, wrapped=False, needle=[],
                     declared=False)
        patch = mock.patch.object(disk_preflight, 'assess', return_value=found)
        self.addCleanup(patch.stop)
        return patch.start()

    def cpu(self, *cmd):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = cpu_lease.main(['run', '--', *cmd], root=self.dir, config=dict(OPEN_CONFIG))
        return code, stderr.getvalue()

    def gpu(self, *cmd):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = gpu_lease.main(['run', '--eta', '1m', '--', *cmd], root=self.dir, config={'gpu_poll_s': 0.05},
                                  read_maps={}.get, read_smi=read_smi, sleep=lambda _s: time.sleep(0.01))
        return code, stderr.getvalue()

    def claims(self, path=None):
        path = self.disk / 'claims.json' if path is None else path
        if not path.exists():  # the ledger writes claims.json only when the claims changed
            return []
        return json.loads(path.read_text(encoding='utf-8'))['claims']

    def log_events(self):
        lines = (self.disk / 'disk.log').read_text(encoding='utf-8').splitlines()
        return [json.loads(line)['event'] for line in lines]

    def test_cpu_run_bulk_job_refused_exit_4_and_never_started(self):
        assess = self.bulk(60)  # 100 free - 0 claimed - 50 warn < 60
        with mock.patch.object(cpu_lease.CpuQueue, 'enqueue') as enqueue, \
                mock.patch.object(cpu_lease.subprocess, 'Popen') as popen:
            code, stderr = self.cpu(sys.executable, '-c', TOUCH, str(self.marker), '0')
        self.assertEqual(code, 4, stderr)
        self.assertEqual(code, cpu_lease.disk_guard.EXIT_DISK_TRIPPED)
        assess.assert_called_once()
        enqueue.assert_not_called()
        popen.assert_not_called()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.claims(), [])
        for part in ('DISK PRE-FLIGHT: rsync of 60.0 GiB', f'Drive {self.dir}: free 100.0 GiB',
                     'other live claims 0.0 GiB', 'warn level 50.0 GiB', 'free after 40.0 GiB',
                     'free 10.0 GiB on', 'write to another drive', '`! ./hx disk allow-copy`'):
            self.assertIn(part, stderr)

    def test_cpu_run_claim_held_while_job_runs_and_released_at_exit(self):
        self.bulk(10)
        cmd = [sys.executable, '-c', COPY, str(self.disk / 'claims.json'), str(self.seen)]
        with mock.patch.object(disk_cap, 'on_event', wraps=disk_cap.on_event) as on_event:
            code, stderr = self.cpu(*cmd)
        self.assertEqual(code, 0, stderr)
        self.assertTrue(self.seen.exists(), stderr)
        held = self.claims(self.seen)
        self.assertEqual(len(held), 1)
        claim = held[0]
        self.assertEqual(claim['pid'], os.getpid())
        self.assertEqual(claim['start_time'], gpu_lease._process(os.getpid()).start_time)
        self.assertEqual(claim['bytes'], 10 * GIB)
        self.assertEqual(claim['drive'], str(self.dir))
        self.assertEqual(claim['project'], str(self.dir.resolve()))
        self.assertEqual(claim['cmd_sha'], disk_ledger.cmd_sha(disk_ledger.shlex.join(cmd)))
        self.assertTrue(claim['wrapped'])
        self.assertEqual(self.claims(), [])
        self.assertEqual([event for event in self.log_events() if event in ('claim', 'release')],
                         ['claim', 'release'])
        self.assertEqual([call.args[0] for call in on_event.call_args_list], ['job_start', 'job_exit'])

    def test_gpu_run_claim_released_at_exit(self):
        self.bulk(10)
        with mock.patch.object(disk_cap, 'on_event', wraps=disk_cap.on_event) as on_event:
            code, stderr = self.gpu(sys.executable, '-c', COPY, str(self.disk / 'claims.json'),
                                    str(self.seen))
        self.assertEqual(code, 0, stderr)
        held = self.claims(self.seen)
        self.assertEqual([(c['pid'], c['bytes']) for c in held], [(os.getpid(), 10 * GIB)])
        self.assertEqual(self.claims(), [])
        self.assertEqual(self.log_events().count('release'), 1)
        self.assertEqual([call.args[0] for call in on_event.call_args_list], ['job_start', 'job_exit'])

    def test_gpu_run_bulk_job_refused_exit_4(self):
        self.bulk(60)
        code, stderr = self.gpu(sys.executable, '-c', TOUCH, str(self.marker), '0')
        self.assertEqual(code, 4, stderr)
        self.assertIn('DISK PRE-FLIGHT', stderr)
        self.assertFalse(self.marker.exists())

    def test_non_bulk_job_takes_no_claim(self):
        cmd = [sys.executable, '-c', TOUCH, str(self.marker), '3']
        code, stderr = self.cpu(*cmd)  # no ledger dir yet: it is not even created
        self.assertEqual(code, 3, stderr)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.disk.exists())
        self.disk.mkdir()
        for run in (self.cpu, self.gpu):
            code, stderr = run(*cmd)
            self.assertEqual(code, 3, stderr)
            self.assertNotIn('disk ledger fault', stderr)
            self.assertNotIn('DISK PRE-FLIGHT', stderr)
            self.assertEqual(self.claims(), [])
            log = self.disk / 'disk.log'
            self.assertEqual(self.log_events() if log.exists() else [], [])

    def test_ledger_fault_does_not_block_job(self):
        self.bulk(10)
        self.disk.mkdir()
        boom = RuntimeError('boom')
        with mock.patch.object(disk_ledger.Ledger, 'job_start', side_effect=boom) as job_start, \
                mock.patch.object(disk_cap, 'on_event', side_effect=boom) as on_event:
            code, stderr = self.cpu(sys.executable, '-c', TOUCH, str(self.marker), '7')
            self.assertEqual(code, 7, stderr)
            self.assertTrue(self.marker.exists())
            self.marker.unlink()
            gpu_code, gpu_stderr = self.gpu(sys.executable, '-c', TOUCH, str(self.marker), '7')
        self.assertEqual(gpu_code, 7, gpu_stderr)
        self.assertTrue(self.marker.exists())
        self.assertEqual(job_start.call_count, 2)
        self.assertEqual(on_event.call_count, 4)
        # Three faults in the cpu run (job_start, both events) are logged to stderr once.
        self.assertEqual(stderr.count('disk ledger fault'), 1, stderr)
        self.assertIn('RuntimeError: boom', stderr)
        self.assertEqual(gpu_stderr.count('disk ledger fault'), 0, gpu_stderr)


if __name__ == '__main__':
    unittest.main()
