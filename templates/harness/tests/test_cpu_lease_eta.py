#!/usr/bin/env python3
"""Exercise CPU queue ETA ordering, skip cap, history learning, overrun and status output."""

import contextlib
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
import cpu_lease  # noqa: E402
import queue_eta  # noqa: E402

SCRIPT = str(HARNESS / 'cpu_lease.py')
TIMEOUT = 20
OPEN_CONFIG = {'cpu_min_free_gib': 0, 'cpu_busy_pct': 101, 'cpu_poll_s': 0.05, 'cpu_warn_ram_pct': 100}


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class CpuLeaseEtaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cpu-lease-eta-test-')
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

    def test_short_job_granted_before_long_waiter(self):
        queue = self.queue(cpu_slots=1)
        queue.enqueue('busy', 'proj', ['hold'], eta_s=60, eta_source='declared')
        self.assertTrue(queue.poll('busy'))
        queue.enqueue('long', 'proj', ['job', 'long'], eta_s=3 * 3600, eta_source='declared')
        self.clock.now += 10
        queue.enqueue('short', 'proj', ['job', 'short'], eta_s=120, eta_source='declared')
        self.clock.now += 60
        queue.release('busy')
        self.assertFalse(queue.poll('long'))
        self.assertTrue(queue.poll('short'))
        state = self.state()
        self.assertEqual([h['id'] for h in state['holders']], ['short'])
        self.assertEqual([q['id'] for q in state['queue']], ['long'])
        self.assertEqual(state['queue'][0]['skipped'], 1)
        self.assertEqual(state['queue'][0]['skipped_at'], self.clock.now)
        # Legacy head ticket without eta_s is still granted first (FIFO).
        queue.release('short')
        self.assertTrue(queue.poll('long'))
        queue.release('long')
        queue.enqueue('legacy', 'proj', ['job', 'legacy'])
        self.clock.now += 10
        queue.enqueue('fast', 'proj', ['job', 'fast'], eta_s=60, eta_source='declared')
        self.clock.now += 60
        self.assertFalse(queue.poll('fast'))
        self.assertTrue(queue.poll('legacy'))

    def test_skip_cap_grants_passed_over_waiter(self):
        self.assertEqual(cpu_lease.DEFAULTS['queue_max_skip_min'], 60)
        self.assertEqual(cpu_lease.DEFAULTS['cpu_default_eta_min'], 15)
        queue = self.queue(cpu_slots=1)
        queue.enqueue('h0', 'proj', ['hold'], eta_s=60, eta_source='declared')
        self.assertTrue(queue.poll('h0'))
        queue.enqueue('long', 'proj', ['job', 'long'], eta_s=10 * 3600, eta_source='declared')
        self.clock.now += 10
        queue.enqueue('s1', 'proj', ['job', 's1'], eta_s=60, eta_source='declared')
        self.clock.now += 60
        queue.release('h0')
        self.assertTrue(queue.poll('s1'))
        self.assertEqual(self.state()['queue'][0]['skipped'], 1)
        queue.enqueue('s2', 'proj', ['job', 's2'], eta_s=60, eta_source='declared')
        self.clock.now += 60 * 60 + 1
        queue.release('s1')
        self.assertFalse(queue.poll('s2'))
        self.assertTrue(queue.poll('long'))
        state = self.state()
        self.assertEqual([h['id'] for h in state['holders']], ['long'])
        self.assertEqual([q['id'] for q in state['queue']], ['s2'])

    def test_run_without_eta_uses_history_then_default_hint(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cpu_lease.main(['run', '--eta', 'not-a-time', '--', 'true'], root=self.tmp.name, config={},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
        self.assertEqual(code, 2)
        self.assertTrue(err.getvalue().strip())
        self.assertFalse((self.dir / 'state.json').exists())

        project = Path(self.tmp.name).resolve()
        snap = Path(self.tmp.name) / 'holder.json'

        def make_cmd(tag):
            return [sys.executable, '-c',
                    'import json, pathlib, sys; '
                    's = json.loads(pathlib.Path(sys.argv[1]).read_text()); '
                    'pathlib.Path(sys.argv[2]).write_text(json.dumps(s["holders"][0]))',
                    str(self.dir / 'state.json'), str(snap), tag]

        # Without --eta when history exists: uses history median.
        cmd_hist = make_cmd('with-history')
        for secs in (120, 180, 240):
            queue_eta.append_history(self.dir, project, cmd_hist, secs, self.clock.now)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cpu_lease.main(['run', '--', *cmd_hist], root=self.tmp.name, config={},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
        self.assertEqual(code, 0, err.getvalue())
        holder = json.loads(snap.read_text(encoding='utf-8'))
        self.assertEqual(holder['eta_s'], 180)
        self.assertEqual(holder['eta_source'], 'history')
        self.assertEqual(err.getvalue(), '')

        # With both --eta and history: uses effective_eta max.
        cmd_both = make_cmd('both')
        for secs in (300, 360, 420):
            queue_eta.append_history(self.dir, project, cmd_both, secs, self.clock.now)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cpu_lease.main(['run', '--eta', '2m', '--', *cmd_both], root=self.tmp.name, config={},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
        self.assertEqual(code, 0, err.getvalue())
        holder = json.loads(snap.read_text(encoding='utf-8'))
        self.assertEqual(holder['eta_s'], 360)
        self.assertEqual(holder['eta_source'], 'max')
        self.assertEqual(err.getvalue(), '')

        # Without --eta and without history: uses lane default and prints one stderr hint naming --eta.
        cmd_default = make_cmd('no-history')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cpu_lease.main(['run', '--', *cmd_default], root=self.tmp.name, config={},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
        self.assertEqual(code, 0, err.getvalue())
        holder = json.loads(snap.read_text(encoding='utf-8'))
        self.assertEqual(holder['eta_s'], 15 * 60)
        self.assertEqual(holder['eta_source'], 'default')
        hint_lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(hint_lines), 1, hint_lines)
        self.assertIn('--eta', hint_lines[0])

        # Nested run inside an existing slot strips --eta before exec.
        nested_out = Path(self.tmp.name) / 'nested.txt'
        nested_cmd = [sys.executable, '-c',
                      'import pathlib, sys; pathlib.Path(sys.argv[1]).write_text("ok")', str(nested_out)]
        with mock.patch.dict(os.environ, {'HX_CPU_SLOT': 'outer-slot'}):
            code = cpu_lease.main(['run', '--eta', '5m', '--', *nested_cmd], root=self.tmp.name, config={},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
        self.assertEqual(code, 0)
        self.assertEqual(nested_out.read_text(encoding='utf-8'), 'ok')

    def test_history_appended_on_job_exit(self):
        project = Path(self.tmp.name).resolve()
        orig_adopt = cpu_lease.CpuQueue.adopt

        def adopt_and_advance(q_self, lease_id, pid):
            orig_adopt(q_self, lease_id, pid)
            self.clock.now += 42.0

        with mock.patch.object(cpu_lease.CpuQueue, 'adopt', adopt_and_advance):
            cmd_ok = [sys.executable, '-c', 'import sys; sys.exit(0)']
            code = cpu_lease.main(['run', '--eta', '5m', '--', *cmd_ok], root=self.tmp.name, config={},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
            self.assertEqual(code, 0)
            self.assertEqual(queue_eta.history_seconds(self.dir, project, cmd_ok), [42.0])

            cmd_fail = [sys.executable, '-c', 'import sys; sys.exit(7)']
            code = cpu_lease.main(['run', '--eta', '5m', '--', *cmd_fail], root=self.tmp.name, config={},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
            self.assertEqual(code, 7)
            self.assertEqual(queue_eta.history_seconds(self.dir, project, cmd_fail), [42.0])

        # History write failure is swallowed with at most one stderr line and keeps the exit code.
        cmd_err = [sys.executable, '-c', 'import sys; sys.exit(4)']
        err = io.StringIO()
        with mock.patch.object(queue_eta, 'append_history', side_effect=OSError('disk full')):
            with contextlib.redirect_stderr(err):
                code = cpu_lease.main(['run', '--eta', '5m', '--', *cmd_err], root=self.tmp.name, config={},
                                      read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                      sleep=self.clock.sleep, clock=self.clock, alert=self.alerts.append)
        self.assertEqual(code, 4)
        err_lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertLessEqual(len(err_lines), 1, err_lines)

        # Killed by forwarded signal: do not append history.
        sig_dir = Path(self.tmp.name) / 'sig-cpu'
        sig_dir.mkdir()
        (sig_dir / 'config.json').write_text(json.dumps(OPEN_CONFIG), encoding='utf-8')
        env = dict(os.environ, HARNESS_CPU_DIR=str(sig_dir))
        env.pop('HX_CPU_SLOT', None)
        env.pop('HX_CPU_QUEUE_FILE', None)
        proc = subprocess.Popen([sys.executable, SCRIPT, 'run', '--eta', '1m', '--', 'sleep', '30'], env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        jobs = []

        def stop_proc(p=proc, job_list=jobs):
            for pgid in job_list:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
            if p.poll() is None:
                p.kill()
                p.wait(timeout=TIMEOUT)
        self.addCleanup(stop_proc)

        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            try:
                holders = json.loads((sig_dir / 'state.json').read_text(encoding='utf-8'))['holders']
            except (OSError, ValueError):
                holders = []
            if holders and holders[0]['pid'] != proc.pid:
                jobs.append(holders[0]['pid'])
                break
            self.assertIsNone(proc.poll())
            time.sleep(0.05)
        else:
            self.fail('no adopted holder in state.json')
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=TIMEOUT)
        self.assertEqual(proc.returncode, 143)
        self.assertFalse((sig_dir / queue_eta.HISTORY_FILE).exists())

        # Never granted (signalled while queued): do not append history.
        (sig_dir / 'config.json').write_text(json.dumps({**OPEN_CONFIG, 'cpu_slots': 0}), encoding='utf-8')
        queued_proc = subprocess.Popen([sys.executable, SCRIPT, 'run', '--eta', '1m', '--', 'sleep', '30'], env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True)
        self.addCleanup(lambda p=queued_proc: p.poll() is None and (p.kill(), p.wait(timeout=TIMEOUT)))
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            try:
                queued = json.loads((sig_dir / 'state.json').read_text(encoding='utf-8'))['queue']
            except (OSError, ValueError):
                queued = []
            if queued:
                break
            self.assertIsNone(queued_proc.poll())
            time.sleep(0.05)
        else:
            self.fail('ticket never appeared in queue')
        queued_proc.send_signal(signal.SIGTERM)
        queued_proc.communicate(timeout=TIMEOUT)
        self.assertEqual(queued_proc.returncode, 143)
        self.assertFalse((sig_dir / queue_eta.HISTORY_FILE).exists())

    def test_status_shows_eta_score_and_overrun(self):
        queue = self.queue(cpu_slots=1)
        queue.enqueue('h1', 'proj', ['run-holder'], eta_s=60, eta_source='declared')
        self.assertTrue(queue.poll('h1'))
        queue.enqueue('long', 'proj', ['run-long'], eta_s=3600, eta_source='declared')
        self.clock.now += 10
        queue.enqueue('short', 'proj', ['run-short'], eta_s=120, eta_source='declared')

        before = queue.status()
        self.assertEqual(before['holders'][0]['eta_s'], 60)
        self.assertFalse(before['holders'][0]['overrun'])
        self.assertFalse((self.dir / 'cpu.log').exists())

        self.clock.now += 120
        out_json = io.StringIO()
        with contextlib.redirect_stdout(out_json):
            code = cpu_lease.main(['status', '--json'], root=self.tmp.name, config={'cpu_slots': 1},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  clock=self.clock)
        self.assertEqual(code, 0)
        data = json.loads(out_json.getvalue())
        self.assertTrue({'holders', 'queue', 'mem_available_gib', 'mem_total_gib', 'cpu_pct',
                         'waiting_reason', 'last_forced_grant', 'last_warning'}.issubset(data.keys()))
        holder = data['holders'][0]
        self.assertEqual(holder['id'], 'h1')
        self.assertEqual(holder['eta_s'], 60)
        self.assertTrue(holder['overrun'])
        self.assertEqual(holder['age_s'], 130.0)
        self.assertIn('rss_mib', holder)

        by_id = {q['id']: q for q in data['queue']}
        self.assertEqual(by_id['short']['eta_s'], 120)
        self.assertEqual(by_id['short']['eta_source'], 'declared')
        self.assertEqual(by_id['short']['wait_s'], 120.0)
        self.assertAlmostEqual(by_id['short']['score'], 2.0)
        self.assertEqual(by_id['short']['skipped'], 0)
        self.assertTrue(by_id['short']['next'])
        self.assertEqual(by_id['short']['why'], 'highest score')

        self.assertEqual(by_id['long']['eta_s'], 3600)
        self.assertEqual(by_id['long']['eta_source'], 'declared')
        self.assertEqual(by_id['long']['wait_s'], 130.0)
        self.assertAlmostEqual(by_id['long']['score'], (130.0 + 3600) / 3600)
        self.assertEqual(by_id['long']['skipped'], 0)
        self.assertFalse(by_id['long']['next'])
        self.assertEqual(by_id['long']['why'], 'waits')

        log_lines = (self.dir / 'cpu.log').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len([line for line in log_lines if 'overrun' in line and 'id=h1' in line]), 1, log_lines)

        out_text = io.StringIO()
        with contextlib.redirect_stdout(out_text):
            code = cpu_lease.main(['status'], root=self.tmp.name, config={'cpu_slots': 1},
                                  read_mem=self.read_mem, read_cpu=self.read_cpu, read_rss=self.read_rss,
                                  clock=self.clock)
        self.assertEqual(code, 0)
        # Second status call must not duplicate the overrun log line.
        log_lines2 = (self.dir / 'cpu.log').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len([line for line in log_lines2 if 'overrun' in line and 'id=h1' in line]), 1, log_lines2)

        text_lines = out_text.getvalue().splitlines()
        holder_line = next(line for line in text_lines if ' h1 ' in line)
        short_line = next(line for line in text_lines if ' short ' in line)
        long_line = next(line for line in text_lines if ' long ' in line)
        self.assertIn('OVERRUN', holder_line)
        self.assertIn('60s', holder_line)
        self.assertIn('120s', short_line)
        self.assertIn('2.00', short_line)
        self.assertIn('[next]', short_line)
        self.assertIn('3600s', long_line)
        self.assertIn('1.04', long_line)
        self.assertNotIn('[next]', long_line)


if __name__ == '__main__':
    unittest.main()
