#!/usr/bin/env python3
"""Tests for route_run.py CPU queue wiring (wrapper, bypass cases, clock pause, cap, mark cleanup)."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import route_run  # noqa: E402
import queue_eta  # noqa: E402


def _runtime(root, **kw):
    args = dict(
        root=root,
        state=os.path.join(root, '.state'),
        timeouts=(60, 10),
        codex_limit=lambda: None,
        free_key=lambda: 'FREEKEY',
        gemini_login=lambda: True,
        spend=lambda: False,
        codex_spent=lambda thread, since, tag: {},
        fallback_ok=lambda: True,
        providers_off=lambda: {},
        week_high=lambda: False,
        balance=lambda: {'first': 'neon', 'neon_paused': False},
    )
    args.update(kw)
    return route_run.Runtime(**args)


def _write_fake_lease(td, used_path=None, mark_record_path=None, queue_sleep=0.0, hold_forever=False,
                      argv_record_path=None):
    path = os.path.join(td, 'fake_cpu_lease.py')
    lines = [
        'import os, sys, time',
        'import json',
        'mark = os.environ.get("HX_CPU_QUEUE_FILE", "")',
        'def note(state):',
        '    if mark:',
        '        with open(mark, "a") as f:',
        '            f.write("%s %d %.0f\\n" % (state, os.getpid(), time.time()))',
    ]
    if used_path is not None:
        lines.append('with open(%r, "w") as f: f.write("used\\n")' % (used_path,))
    if mark_record_path is not None:
        lines.append('with open(%r, "w") as f: f.write(mark)' % (mark_record_path,))
    if argv_record_path is not None:
        lines.append('with open(%r, "w") as f: json.dump(sys.argv[1:], f)' % (argv_record_path,))
    if hold_forever:
        lines.extend([
            'note("queued")',
            'while True:',
            '    time.sleep(1)',
        ])
    else:
        lines.append('note("queued")')
        if queue_sleep > 0:
            lines.append('time.sleep(%r)' % (queue_sleep,))
        lines.extend([
            'note("granted")',
            'cmd = sys.argv[sys.argv.index("--") + 1:]',
            'os.execvp(cmd[0], cmd)',
        ])
    with open(path, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    return path


class RouteCpuQueueTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('HX_CPU_SLOT', None)
        os.environ.pop('HX_CPU_QUEUE_FILE', None)

    def test_cpu_queue_runs_command_through_lease(self):
        with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
            used = os.path.join(td, 'used')
            fake = _write_fake_lease(td, used_path=used)
            rt = _runtime(td, cpu_queue=True)
            with mock.patch.object(route_run, 'CPU_LEASE', fake):
                code, log = rt.shell('echo ran; exit 7')
            self.assertEqual(code, 7, log)
            self.assertIn('ran', log)
            self.assertTrue(os.path.exists(used))

    def test_lease_not_used_when_slot_held_quiet_or_disabled(self):
        with self.subTest('slot_held'):
            with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
                used = os.path.join(td, 'used')
                fake = _write_fake_lease(td, used_path=used)
                rt = _runtime(td, cpu_queue=True)
                with mock.patch.dict(os.environ, {'HX_CPU_SLOT': 'held-slot'}), \
                        mock.patch.object(route_run, 'CPU_LEASE', fake):
                    code, log = rt.shell('echo direct')
                self.assertEqual(code, 0, log)
                self.assertIn('direct', log)
                self.assertFalse(os.path.exists(used))

        with self.subTest('quiet'):
            with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
                used = os.path.join(td, 'used')
                fake = _write_fake_lease(td, used_path=used)
                rt = _runtime(td, cpu_queue=True)
                with mock.patch.object(route_run, 'CPU_LEASE', fake):
                    code, log = rt.shell('echo probe', quiet=True)
                self.assertEqual(code, 0, log)
                self.assertIn('probe', log)
                self.assertFalse(os.path.exists(used))

        with self.subTest('disabled_default'):
            with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
                used = os.path.join(td, 'used')
                fake = _write_fake_lease(td, used_path=used)
                rt = _runtime(td)
                self.assertFalse(rt.cpu_queue)
                with mock.patch.object(route_run, 'CPU_LEASE', fake):
                    code, log = rt.shell('echo off')
                self.assertEqual(code, 0, log)
                self.assertIn('off', log)
                self.assertFalse(os.path.exists(used))

    def test_queued_wait_is_off_the_test_clock(self):
        with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
            used = os.path.join(td, 'used')
            fake = _write_fake_lease(td, used_path=used, queue_sleep=2.0)
            rt = _runtime(td, timeouts=(60, 1), cpu_queue=True, cpu_queue_max=60)
            with mock.patch.object(route_run, 'CPU_LEASE', fake):
                code, log = rt.shell('echo finished; exit 3')
            self.assertEqual(code, 3, log)
            self.assertIn('finished', log)
            self.assertTrue(os.path.exists(used))

    def test_queue_cap_stops_test_with_cpu_slot_never_granted(self):
        with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
            used = os.path.join(td, 'used')
            fake = _write_fake_lease(td, used_path=used, hold_forever=True)
            rt = _runtime(td, timeouts=(60, 1), cpu_queue=True, cpu_queue_max=1)
            with mock.patch.object(route_run, 'CPU_LEASE', fake):
                code, log = rt.shell('echo never')
            self.assertEqual(code, 124, log)
            self.assertTrue(log.startswith('CPU slot never granted'), log)
            self.assertTrue(os.path.exists(used))

    def test_cpu_mark_file_removed_after_shell(self):
        with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
            mark_record = os.path.join(td, 'mark_path')
            fake = _write_fake_lease(td, mark_record_path=mark_record)
            rt = _runtime(td, cpu_queue=True)
            with mock.patch.object(route_run, 'CPU_LEASE', fake):
                code, log = rt.shell('echo done')
            self.assertEqual(code, 0, log)
            with open(mark_record) as f:
                recorded = f.read().strip()
            self.assertTrue(recorded)
            self.assertTrue(os.path.basename(recorded).startswith('cpu-queue.'), recorded)
            self.assertEqual(os.path.dirname(recorded), rt.state)
            self.assertFalse(os.path.exists(recorded))

    def _run_with_history(self, history, cmd='echo eta-ran'):
        """Run rt.shell through the fake lease with queue_eta.history_seconds patched; return
        (code, log, recorded lease argv, captured stderr, timeout)."""
        with tempfile.TemporaryDirectory(prefix='route-cpu-') as td:
            argv_record = os.path.join(td, 'argv.json')
            fake = _write_fake_lease(td, argv_record_path=argv_record)
            rt = _runtime(td, cpu_queue=True)
            err = io.StringIO()
            with mock.patch.object(route_run, 'CPU_LEASE', fake), \
                    mock.patch.object(queue_eta, 'history_seconds', history), \
                    contextlib.redirect_stderr(err):
                code, log = rt.shell(cmd)
            with open(argv_record) as f:
                recorded = json.load(f)
            return code, log, recorded, err.getvalue(), rt.timeouts[1]

    def test_shell_passes_eta_from_timeout_without_history(self):
        code, log, argv, _, timeout = self._run_with_history(mock.Mock(return_value=[]))
        self.assertEqual(code, 0, log)
        i = argv.index('run')
        self.assertEqual(argv[i + 1:i + 4], ['--eta', '%ds' % int(timeout), '--'], argv)

    def test_shell_omits_eta_with_history(self):
        code, log, argv, _, _ = self._run_with_history(mock.Mock(return_value=[12.0]))
        self.assertEqual(code, 0, log)
        self.assertNotIn('--eta', argv)
        self.assertEqual(argv[argv.index('run') + 1], '--', argv)

    def test_shell_eta_fails_open(self):
        boom = mock.Mock(side_effect=RuntimeError('history unreadable'))
        code, log, argv, err, timeout = self._run_with_history(boom, cmd='echo still-ran')
        self.assertTrue(boom.called)
        self.assertEqual(code, 0, log)
        self.assertIn('still-ran', log)
        dash = argv.index('--')
        self.assertIn('--eta', argv[:dash])
        self.assertEqual(argv[argv.index('--eta') + 1], '%ds' % int(timeout), argv)
        self.assertLess(argv.index('--eta'), dash)
        self.assertNotIn('Traceback', log)
        self.assertNotIn('Traceback', err)


if __name__ == '__main__':
    unittest.main()
