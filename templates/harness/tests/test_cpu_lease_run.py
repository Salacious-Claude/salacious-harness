#!/usr/bin/env python3
"""Run `cpu_lease.py run -- cmd` end to end: exit codes, reaping, nesting, HX_CPU_SLOT, RAM warning, queue marks, signals."""

import json
import os
from pathlib import Path
import shutil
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
import cpu_lease  # noqa: E402

SCRIPT = str(HARNESS / 'cpu_lease.py')
TIMEOUT = 20
# Readings never block a grant in the subprocess cases; the poll loop stays fast.
OPEN_CONFIG = {'cpu_min_free_gib': 0, 'cpu_busy_pct': 101, 'cpu_poll_s': 0.05, 'cpu_warn_ram_pct': 100}


class CpuLeaseRunTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='hx-test-cpu-run-'))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.env = dict(os.environ, HARNESS_CPU_DIR=str(self.dir))
        self.env.pop('HX_CPU_SLOT', None)
        self.env.pop('HX_CPU_QUEUE_FILE', None)
        self.state_path = self.dir / 'state.json'

    def write_config(self, **overrides):
        (self.dir / 'config.json').write_text(json.dumps({**OPEN_CONFIG, **overrides}), encoding='utf-8')

    def run_cli(self, *cmd):
        return subprocess.run([sys.executable, SCRIPT, 'run', '--', *cmd], env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT)

    def state(self):
        return json.loads(self.state_path.read_text(encoding='utf-8'))

    def test_exit_code_is_returned_and_slot_released(self):
        self.write_config()
        result = self.run_cli('sh', '-c', 'exit 7')
        self.assertEqual(result.returncode, 7, result.stderr)
        state = self.state()
        self.assertEqual(state['holders'], [])
        self.assertEqual(state['queue'], [])

    def test_dead_holder_is_reaped_and_run_is_granted(self):
        self.write_config(cpu_slots=1)
        gone = subprocess.Popen(['true'])
        gone.wait(timeout=TIMEOUT)
        stale = dict(id='stale-lease', pid=gone.pid, start_time=0, boot_id=cpu_lease._boot_id(),
                     project='elsewhere', cmd=['sleep', '999'], queued_at=1.0, granted_at=2.0)
        self.state_path.write_text(json.dumps({'holders': [stale], 'queue': []}), encoding='utf-8')
        started = time.monotonic()
        result = self.run_cli('true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(time.monotonic() - started, TIMEOUT)
        state = self.state()
        self.assertNotIn('stale-lease', [entry['id'] for entry in state['holders'] + state['queue']])
        self.assertEqual(state['holders'], [])

    def test_nested_run_passes_straight_through(self):
        self.write_config(cpu_slots=0)
        self.env['HX_CPU_SLOT'] = 'outer-lease'
        self.assertFalse(self.state_path.exists())
        result = self.run_cli('true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.state_path.exists())
        before = json.dumps({'holders': [], 'queue': [], 'last_forced_grant': None, 'last_warning': None}).encode()
        self.state_path.write_bytes(before)
        result = self.run_cli('true')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_job_sees_its_lease_id_in_hx_cpu_slot(self):
        self.write_config()
        slot_file, copy_file = self.dir / 'slot.txt', self.dir / 'state-copy.json'
        result = self.run_cli('sh', '-c', 'printf %s "$HX_CPU_SLOT" > "$1" && cp "$2" "$3"', 'sh',
                              str(slot_file), str(self.state_path), str(copy_file))
        self.assertEqual(result.returncode, 0, result.stderr)
        slot = slot_file.read_text(encoding='utf-8')
        self.assertTrue(slot)
        holders = json.loads(copy_file.read_text(encoding='utf-8'))['holders']
        self.assertEqual([holder['id'] for holder in holders], [slot])

    def test_ram_warning_alerts_once_and_never_kills(self):
        alerts = []
        env = mock.patch.dict(os.environ, {'HARNESS_CPU_DIR': str(self.dir)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('HX_CPU_SLOT', None)
        os.environ.pop('HX_CPU_QUEUE_FILE', None)
        sample = mock.patch.object(cpu_lease, 'RSS_SAMPLE_S', 0.02)
        sample.start()
        self.addCleanup(sample.stop)
        job = [sys.executable, '-c', 'import sys, time; time.sleep(0.5); sys.exit(3)']
        code = cpu_lease.main(['run', '--', *job], root=self.dir, config={},
                              read_mem=lambda: (16.0, 32.0), read_cpu=lambda: 0.0,
                              read_rss=lambda _pgid: 20000.0, sleep=lambda _s: time.sleep(0.01),
                              alert=alerts.append)
        self.assertEqual(code, 3)
        self.assertEqual(len(alerts), 1)
        warning = self.state()['last_warning']
        self.assertIsNotNone(warning)
        self.assertEqual(warning['rss_mib'], 20000.0)

    def test_queue_file_marks_queued_then_granted(self):
        self.write_config()
        marks = self.dir / 'queue-marks.txt'
        self.env['HX_CPU_QUEUE_FILE'] = str(marks)
        proc = subprocess.Popen([sys.executable, SCRIPT, 'run', '--', 'true'], env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        _out, err = proc.communicate(timeout=TIMEOUT)
        self.assertEqual(proc.returncode, 0, err)
        lines = marks.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[0], rf'^queued {proc.pid} \d+$')
        self.assertRegex(lines[1], rf'^granted {proc.pid} \d+$')
        self.assertLessEqual(int(lines[0].split()[2]), int(lines[1].split()[2]))

    def test_sigterm_is_forwarded_to_the_job(self):
        self.write_config()
        proc = subprocess.Popen([sys.executable, SCRIPT, 'run', '--', 'sleep', '30'], env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        jobs = []

        def stop():
            for pgid in jobs:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=TIMEOUT)
        self.addCleanup(stop)
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            try:
                holders = self.state()['holders']
            except (OSError, ValueError):
                holders = []
            # adopt() moves the holder pid from the run process to the job leader once the job is started.
            if holders and holders[0]['pid'] != proc.pid:
                jobs.append(holders[0]['pid'])
                break
            self.assertIsNone(proc.poll())
            time.sleep(0.05)
        else:
            self.fail('no adopted holder in state.json')
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=TIMEOUT)
        self.assertEqual(proc.returncode, 143)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.state()['holders'], [])

class GpuJobPassThroughTest(unittest.TestCase):
    """Owner 2026-12-16: a ./hx gpu run job held a CPU slot while the CPU queue stalled."""

    def test_gpu_jobs_are_recognised(self):
        import cpu_lease
        yes = (['./hx', 'gpu', 'run', '--', 'python', 'x.py'],
               ['/usr/bin/bash', '-o', 'pipefail', '-c', './hx gpu run --vram 4000 -- python t.py | tail -5'],
               ['bash', '-c', 'cd sub && ../hx gpu run -- make'],
               ['python3', '/p/.claude/harness/gpu_lease.py', 'run', '--', 'x'])
        no = (['bash', '-o', 'pipefail', '-c', 'cargo test && ./hx gpu run -- x'],
              ['./hx', 'gpu', 'status'], ['python', 'gpu_run.py'], ['bash', '-c', 'echo hx gpu run'])
        for cmd in yes:
            self.assertTrue(cpu_lease.is_gpu_job(cmd), cmd)
        for cmd in no:
            self.assertFalse(cpu_lease.is_gpu_job(cmd), cmd)



if __name__ == '__main__':
    unittest.main()
