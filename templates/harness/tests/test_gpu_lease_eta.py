#!/usr/bin/env python3
"""Exercise GPU lease ETA ordering, history, overrun logging and status output."""

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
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
import queue_eta  # noqa: E402


def watch_until_exit(_pid, *, stop_event, **_kwargs):
    stop_event.wait(20)
    return ''


class GpuLeaseEtaTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(tempfile.TemporaryDirectory())
        self.directory = Path(directory).resolve()
        contexts.enter_context(mock.patch.dict(os.environ, HARNESS_GPU_DIR=str(self.directory)))
        contexts.enter_context(mock.patch.object(gpu_lease.gpu_watchdog, 'watch', watch_until_exit))
        self.maps = {}
        self.memory_used = 0
        self.utilization = 0
        self.total = 16000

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

    def lease_queue(self, grace=None, **overrides):
        config = dict(gpu_lease.DEFAULTS, **overrides)
        if grace is not None:
            config['gpu_yield_grace_s'] = grace
        return gpu_lease.LeaseQueue(self.directory, config, self.maps.get, self.read_smi)

    def spawn(self, source='import time; time.sleep(30)', *args):
        child = subprocess.Popen([sys.executable, '-c', source, *args], start_new_session=True)

        def stop():
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            child.wait()
        self.addCleanup(stop)
        return child

    def ticket(self, lease_id, cmd, **fields):
        pid = os.getpid()
        return dict(dict(id=lease_id, pid=pid, start_time=gpu_lease._process(pid).start_time, pgid=pid,
                         boot_id=gpu_lease._boot_id(), project=str(self.directory), cmd=cmd,
                         vram_mib=None, queued_at=time.time()), **fields)

    def test_short_normal_ticket_launches_before_long(self):
        self.assertEqual(gpu_lease.DEFAULTS['queue_max_skip_min'], 60)
        self.assertEqual(gpu_lease.DEFAULTS['gpu_default_eta_min'], 60)
        now = [10_000.0]
        queue = self.lease_queue()
        with mock.patch.object(gpu_lease.time, 'time', lambda: now[0]):
            queue.enqueue('long', self.directory, ['train'], None, eta_s=3 * 3600, eta_source='declared')
            now[0] += 60.0
            queue.enqueue('short', self.directory, ['eval'], None, eta_s=120, eta_source='declared')
            now[0] += 60.0
            # At t=10120: long waited 120s (score ~1.011), short waited 60s (score 1.5).
            self.assertFalse(queue.launch_head('long', self.spawn))
            self.assertTrue(queue.launch_head('short', self.spawn))
            state = json.loads((self.directory / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual([h['id'] for h in state['holders']], ['short'])
            self.assertEqual(state['holders'][0]['granted_at'], 10_120.0)
            self.assertEqual(state['holders'][0]['eta_s'], 120)
            self.assertEqual([q['id'] for q in state['queue']], ['long'])
            self.assertEqual(state['queue'][0]['skipped'], 1)
            self.assertEqual(state['queue'][0]['skipped_at'], 10_120.0)

            # Skip cap: after queue_max_skip_min (60m = 3600s) past skipped_at, long goes next.
            queue.release('short')
            now[0] = 10_120.0 + 3601.0
            queue.enqueue('short2', self.directory, ['eval2'], None, eta_s=60, eta_source='declared')
            now[0] += 30.0
            self.assertFalse(queue.launch_head('short2', self.spawn))
            self.assertTrue(queue.launch_head('long', self.spawn))
            self.assertEqual([h['id'] for h in self.status()['holders']], ['long'])

    def test_yield_ticket_rules_unchanged(self):
        now = [20_000.0]
        queue = self.lease_queue(grace=0.2)
        with mock.patch.object(gpu_lease.time, 'time', lambda: now[0]):
            queue.enqueue('yield1', self.directory, ['bg1'], None, 'yield')
            queue.enqueue('long', self.directory, ['train'], None, eta_s=7200, eta_source='declared')
            now[0] += 60.0
            queue.enqueue('short', self.directory, ['eval'], None, eta_s=60, eta_source='declared')
            queue.enqueue('yield2', self.directory, ['bg2'], None, 'yield')
            now[0] += 60.0

            status = queue.status()
            by_id = {row['id']: row for row in status['queue']}
            self.assertIsNone(by_id['yield1']['score'])
            self.assertIsNone(by_id['yield2']['score'])
            self.assertFalse(by_id['yield1']['next'])
            self.assertTrue(by_id['short']['next'])

            # Yield never launches while any normal ticket waits; normal tickets still use ETA order.
            self.assertFalse(queue.launch_head('yield1', self.spawn))
            self.assertFalse(queue.launch_head('yield2', self.spawn))
            self.assertFalse(queue.launch_head('long', self.spawn))
            self.assertTrue(queue.launch_head('short', self.spawn))
            queue.release('short')
            self.assertFalse(queue.launch_head('yield1', self.spawn))
            self.assertTrue(queue.launch_head('long', self.spawn))
            queue.release('long')

            # With no normal tickets left, yield tickets launch in FIFO order only when idle.
            self.assertFalse(queue.launch_head('yield2', self.spawn))
            self.assertTrue(queue.launch_head('yield1', self.spawn))
            self.assertFalse(queue.launch_head('yield2', self.spawn))

            # Normal request still preempts the running yield holder.
            queue.enqueue('normal-preempt', self.directory, ['urgent'], None, eta_s=60, eta_source='declared')
            self.assertEqual(queue.status()['holders'], [])
            self.assertTrue(queue.launch_head('normal-preempt', self.spawn))
            queue.release('normal-preempt')
            queue.release('yield2')

        # Yield CLI run never appends to history.jsonl.
        cmd = [sys.executable, '-c', 'pass']
        self.assertEqual(self.cli(['run', '--yield', '--', *cmd]), 0)
        self.assertEqual(queue_eta.history_seconds(self.directory, self.directory, cmd), [])

    def test_legacy_ticket_without_eta_keeps_fifo(self):
        now = [30_000.0]
        queue = self.lease_queue()
        with mock.patch.object(gpu_lease.time, 'time', lambda: now[0]):
            legacy = self.ticket('legacy', ['old-job'], queued_at=now[0])
            (self.directory / 'state.json').write_text(
                json.dumps({'holders': [], 'queue': [legacy]}), encoding='utf-8',
            )
            now[0] += 10.0
            queue.enqueue('short', self.directory, ['fast'], None, eta_s=30, eta_source='declared')
            now[0] += 60.0
            # Legacy head without eta_s goes first (FIFO) even though short has a much smaller ETA.
            self.assertFalse(queue.launch_head('short', self.spawn))
            self.assertTrue(queue.launch_head('legacy', self.spawn))
            self.assertEqual([h['id'] for h in queue.status()['holders']], ['legacy'])
            queue.release('legacy')
            self.assertTrue(queue.launch_head('short', self.spawn))
            self.assertEqual([h['id'] for h in queue.status()['holders']], ['short'])

    def test_eta_flag_and_history_append(self):
        # Bad --eta prints ValueError to stderr, exits 2, and never enqueues.
        for bad in ('bogus', '0s'):
            err = io.StringIO()
            with redirect_stderr(err):
                code = self.cli(['run', '--eta', bad, '--', sys.executable, '-c', 'pass'])
            self.assertEqual(code, 2)
            self.assertTrue(err.getvalue().strip())
            self.assertFalse((self.directory / 'state.json').exists())

        # Missing --eta without history: uses gpu_default_eta_min (60m), prints ONE --eta hint,
        # never refuses, and appends history on exit.
        cmd_ok = [sys.executable, '-c', 'import sys; sys.exit(0)']
        observed = []
        real_enqueue = gpu_lease.LeaseQueue.enqueue

        def spy_enqueue(q, *args, **kwargs):
            observed.append((args, kwargs))
            return real_enqueue(q, *args, **kwargs)

        err = io.StringIO()
        with mock.patch.object(gpu_lease.LeaseQueue, 'enqueue', spy_enqueue), redirect_stderr(err):
            code = self.cli(['run', '--no-pause', 'test job', '--', *cmd_ok])
        self.assertEqual(code, 0)
        hint_lines = [line for line in err.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(hint_lines), 1)
        self.assertIn('--eta', hint_lines[0])
        self.assertEqual(observed[-1][1]['eta_s'], 3600)
        self.assertEqual(observed[-1][1]['eta_source'], 'default')
        hist = queue_eta.history_seconds(self.directory, self.directory, cmd_ok)
        self.assertEqual(len(hist), 1)
        self.assertGreaterEqual(hist[0], 0.0)

        # Missing --eta WITH history uses history median with no hint; --eta + history uses max.
        cmd_hist = [sys.executable, '-c', 'import sys; sys.exit(0)  # hist']
        for seconds, at in ((100.0, 1000.0), (300.0, 1001.0), (200.0, 1002.0)):
            queue_eta.append_history(self.directory, self.directory, cmd_hist, seconds, at)
        err = io.StringIO()
        with mock.patch.object(gpu_lease.LeaseQueue, 'enqueue', spy_enqueue), redirect_stderr(err):
            self.assertEqual(self.cli(['run', '--', *cmd_hist]), 0)
        self.assertEqual(err.getvalue(), '')
        self.assertEqual(observed[-1][1]['eta_s'], 200.0)
        self.assertEqual(observed[-1][1]['eta_source'], 'history')

        cmd_max = [sys.executable, '-c', 'import sys; sys.exit(0)  # max']
        for seconds, at in ((100.0, 1000.0), (300.0, 1001.0), (200.0, 1002.0)):
            queue_eta.append_history(self.directory, self.directory, cmd_max, seconds, at)
        err = io.StringIO()
        with mock.patch.object(gpu_lease.LeaseQueue, 'enqueue', spy_enqueue), redirect_stderr(err):
            self.assertEqual(self.cli(['run', '--eta', '1m', '--', *cmd_max]), 0)
        self.assertEqual(err.getvalue(), '')
        self.assertEqual(observed[-1][1]['eta_s'], 200.0)
        self.assertEqual(observed[-1][1]['eta_source'], 'max')

        # Non-zero exit code (not 86) still appends history.
        cmd_fail = [sys.executable, '-c', 'import sys; sys.exit(7)']
        self.assertEqual(self.cli(['run', '--eta', '2m', '--', *cmd_fail]), 7)
        self.assertEqual(len(queue_eta.history_seconds(self.directory, self.directory, cmd_fail)), 1)

        # Watchdog stop (exit 86) does NOT append history.
        cmd_hang = [sys.executable, '-c', 'import sys; sys.exit(0)  # hang']
        with mock.patch.object(gpu_lease.gpu_watchdog, 'watch', lambda *_a, **_kw: 'hang test'), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(self.cli(['run', '--eta', '1m', '--', *cmd_hang]),
                             gpu_lease.gpu_watchdog.EXIT_GPU_HANG)
        self.assertEqual(queue_eta.history_seconds(self.directory, self.directory, cmd_hang), [])

        # Forwarded signal kill does NOT append history.
        cmd_sig = [sys.executable, '-c',
                   'import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)',
                   str(self.directory / 'sig.ready')]
        captured = []

        @contextmanager
        def capture_signals(handler):
            captured.append(handler)
            yield

        def send_sig():
            deadline = time.monotonic() + 8
            while not (self.directory / 'sig.ready').exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            if captured:
                captured[-1](signal.SIGTERM, None)

        sender = threading.Thread(target=send_sig, daemon=True)
        sender.start()
        with mock.patch.object(gpu_lease, '_signal_handlers', capture_signals):
            sig_code = self.cli(['run', '--eta', '1m', '--', *cmd_sig])
        sender.join(timeout=5)
        self.assertEqual(sig_code, 128 + signal.SIGTERM)
        self.assertEqual(queue_eta.history_seconds(self.directory, self.directory, cmd_sig), [])

        # Never-granted ticket does NOT append history.
        blocker = self.spawn()
        (self.directory / 'state.json').write_text(json.dumps({
            'holders': [self.ticket('busy', ['hold'], pid=blocker.pid, pgid=blocker.pid,
                                    start_time=gpu_lease._process(blocker.pid).start_time)],
            'queue': [],
        }), encoding='utf-8')
        cmd_never = [sys.executable, '-c', 'import sys; sys.exit(42)']

        def cancel_on_poll(_seconds):
            captured[-1](signal.SIGTERM, None)

        with mock.patch.object(gpu_lease, '_signal_handlers', capture_signals):
            wait_code = self.cli(['run', '--eta', '1m', '--', *cmd_never], sleep=cancel_on_poll)
        self.assertEqual(wait_code, 128 + signal.SIGTERM)
        self.assertEqual(queue_eta.history_seconds(self.directory, self.directory, cmd_never), [])
        self.lease_queue().release('busy')

        # History write failure is swallowed (<= 1 stderr line) and never changes the exit code.
        cmd_err = [sys.executable, '-c', 'import sys; sys.exit(5)']
        err = io.StringIO()
        with mock.patch.object(queue_eta, 'append_history', side_effect=OSError('disk full')), \
                redirect_stderr(err):
            code = self.cli(['run', '--eta', '1m', '--', *cmd_err])
        self.assertEqual(code, 5)
        self.assertLessEqual(len([line for line in err.getvalue().splitlines() if line.strip()]), 1)

    def test_status_shows_eta_score_next(self):
        now = [40_000.0]
        holder = self.ticket('holder', ['train'], eta_s=60, eta_source='declared',
                             queued_at=now[0] - 250.0, granted_at=now[0] - 200.0)
        long_ticket = self.ticket('long', ['long-job'], eta_s=3600, eta_source='declared',
                                  queued_at=now[0] - 60.0, skipped=0, skipped_at=None)
        short_ticket = self.ticket('short', ['short-job'], eta_s=120, eta_source='history',
                                   queued_at=now[0] - 60.0, skipped=0, skipped_at=None)
        (self.directory / 'state.json').write_text(
            json.dumps({'holders': [holder], 'queue': [long_ticket, short_ticket]}),
            encoding='utf-8',
        )
        with mock.patch.object(gpu_lease.time, 'time', lambda: now[0]):
            first = self.status()
            second = self.status()
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(self.cli(['status']), 0)

        # Additive status --json keys preserved and ETA/overrun fields added.
        for key in ('holders', 'queue', 'external_pids', 'memory_used_mib',
                    'last_watchdog_stop', 'waiting_reason'):
            self.assertIn(key, first)
        self.assertEqual(len(first['holders']), 1)
        h = first['holders'][0]
        self.assertEqual(h['eta_s'], 60)
        self.assertEqual(h['granted_at'], now[0] - 200.0)
        self.assertIs(h['overrun'], True)
        self.assertIs(second['holders'][0]['overrun'], True)

        # Overrun logged ONCE to queue.log and NEVER to watchdog.log.
        queue_log = (self.directory / 'queue.log').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(queue_log), 1)
        self.assertIn('overrun', queue_log[0])
        self.assertIn('id=holder', queue_log[0])
        self.assertFalse((self.directory / 'watchdog.log').exists())
        self.assertIsNone(first['last_watchdog_stop'])

        # Waiters carry eta_s, eta_source, wait_s, score, skipped, next, why.
        by_id = {q['id']: q for q in first['queue']}
        self.assertEqual(by_id['short']['eta_s'], 120)
        self.assertEqual(by_id['short']['eta_source'], 'history')
        self.assertEqual(by_id['short']['wait_s'], 60.0)
        self.assertAlmostEqual(by_id['short']['score'], 1.5)
        self.assertEqual(by_id['short']['skipped'], 0)
        self.assertIs(by_id['short']['next'], True)
        self.assertEqual(by_id['short']['why'], 'highest score')

        self.assertEqual(by_id['long']['eta_s'], 3600)
        self.assertEqual(by_id['long']['eta_source'], 'declared')
        self.assertEqual(by_id['long']['wait_s'], 60.0)
        self.assertAlmostEqual(by_id['long']['score'], (60.0 + 3600.0) / 3600.0)
        self.assertEqual(by_id['long']['skipped'], 0)
        self.assertIs(by_id['long']['next'], False)
        self.assertEqual(by_id['long']['why'], 'waits')

        # Text status shows ETA and score per waiter and marks the next one (and overrun holder).
        lines = output.getvalue().splitlines()
        holder_line = next(line for line in lines if line.startswith('  holder '))
        long_line = next(line for line in lines if line.startswith('  long '))
        short_line = next(line for line in lines if line.startswith('  short '))
        self.assertIn('eta=1m', holder_line)
        self.assertIn('[overrun]', holder_line)
        self.assertIn('eta=1h', long_line)
        self.assertIn('score=1.02', long_line)
        self.assertNotIn('[next]', long_line)
        self.assertIn('eta=2m', short_line)
        self.assertIn('score=1.50', short_line)
        self.assertIn('[next]', short_line)


if __name__ == '__main__':
    unittest.main()
