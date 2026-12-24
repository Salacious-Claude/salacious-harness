#!/usr/bin/env python3
"""Test the disk guard with isolated state and simulated free space."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import disk_cap
import disk_guard
import gpu_lease
import spend_guard


class DiskGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'test-state'
        self.env = {'HARNESS_STATE_DIR': str(self.state)}
        self.free = {'/': 80}
        self.statvfs = Mock(side_effect=self.disk)
        self.run = Mock(side_effect=AssertionError('unexpected command'))
        alerts = patch.object(spend_guard, 'send_alert')
        self.alert = alerts.start()
        self.addCleanup(alerts.stop)
        self.inputs = dict(root=self.root, env=self.env, statvfs=self.statvfs, run=self.run)
        self.config = {'disk_check_s': 0}

    def disk(self, path):
        bfree = getattr(self, 'bfree', {}).get(path, self.free[path])
        return SimpleNamespace(f_bavail=self.free[path] * 1024 ** 2, f_bfree=bfree * 1024 ** 2, f_frsize=1024)

    def ledger(self):
        directory = self.state / 'harness-disk'
        directory.mkdir(parents=True)
        return directory

    def test_applied_cap_does_not_lower_free_root(self):
        ledger = self.ledger()
        self.free['/'], self.bfree = 10, {'/': 85}
        cap = dict(applied=True, baseline_blocks=5 * 1024 ** 2)
        (ledger / 'cap.json').write_text(json.dumps(cap))
        with patch.object(disk_cap, 'on_event'):
            result = disk_guard.check(self.state, self.config, 100, **self.inputs)
            self.assertEqual(result['free_root'], 80)
            self.assertEqual(result['status'], 'ok')
            (ledger / 'cap.json').write_text(json.dumps(dict(cap, applied=False)))
            result = disk_guard.check(self.state, self.config, 101, **self.inputs)
        self.assertEqual(result['free_root'], 10)
        self.assertEqual(result['status'], 'trip')

    def test_live_claims_lower_host_free_in_status(self):
        ledger = self.ledger()
        self.env['WSL_DISTRO_NAME'] = 'TestDistro'
        config = dict(self.config, disk_host_mount='/mnt/e')
        self.free['/mnt/e'] = 60
        with patch.object(disk_cap, 'on_event'):
            result = disk_guard.check(self.state, config, 100, **self.inputs)
            self.assertEqual((result['status'], result['claimed']), ('ok', 0))
            claim = dict(id='c1', drive='/mnt/e', bytes=15 * 1024 ** 3, created_at=101,
                         boot_id=gpu_lease._boot_id(), pid=None)
            (ledger / 'claims.json').write_text(json.dumps({'claims': [claim]}))
            result = disk_guard.check(self.state, config, 101, **self.inputs)
        self.assertEqual(result['status'], 'warn')
        self.assertEqual(result['free_host'], 60)
        self.assertEqual(result['claimed'], 15 * 1024 ** 3)
        self.assertEqual(disk_guard.line(result), 'DISK WARN: / free 80.0 GiB, /mnt/e free 60.0 GiB, '
                                                  'claimed 15.0 GiB, free space below 50 GiB')

    def test_event_called_once_per_real_measurement_not_on_cache_hit(self):
        ledger = self.ledger()
        config = {'disk_check_s': 10}
        with patch.object(disk_cap, 'on_event') as event:
            disk_guard.check(self.state, config, 100, **self.inputs)
            self.assertEqual(event.call_count, 1)
            args, kwargs = event.call_args
            self.assertEqual(args, ('check', config, self.root))
            self.assertEqual(kwargs['directory'], ledger)
            disk_guard.check(self.state, config, 109, **self.inputs)
            self.assertEqual(event.call_count, 1)
            disk_guard.check(self.state, config, 110, **self.inputs)
            self.assertEqual(event.call_count, 2)
            disk_guard.check(self.state, dict(config, disk_guard=False), 130, **self.inputs)
            self.assertEqual(event.call_count, 2)

    def test_event_failure_keeps_check_result(self):
        self.ledger()
        self.free['/'] = 35
        with patch.object(disk_cap, 'on_event', side_effect=RuntimeError('boom')) as event:
            result = disk_guard.check(self.state, self.config, 100, **self.inputs)
        self.assertEqual(event.call_count, 1)
        self.assertEqual(result, dict(status='warn', free_root=35, free_host=None, host_mount=None,
                                      claimed=0, reason='free space below 50 GiB'))
        self.assertEqual(json.loads((self.state / 'disk_guard.json').read_text())['status'], 'warn')

    def test_status_uses_min_of_root_and_host_free(self):
        self.env['WSL_DISTRO_NAME'] = 'TestDistro'
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=r'\\?\E:\wsl\TestDistro' + '\n')
        self.free['/mnt/e'] = 10
        result = disk_guard.check(self.state, self.config, 100, **self.inputs)
        self.assertEqual(result['status'], 'trip')
        self.assertEqual(result['free_root'], 80)
        self.assertEqual(result['free_host'], 10)
        self.assertEqual(result['host_mount'], '/mnt/e')
        args, kwargs = self.run.call_args
        self.assertEqual(args[0][:4], ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command'])
        self.assertEqual(kwargs['timeout'], 5)

        self.free['/mnt/e'] = 90
        self.free['/'] = 10
        self.assertEqual(disk_guard.check(self.state, self.config, 101, **self.inputs)['status'], 'trip')
        self.assertEqual(self.run.call_count, 1)

        config = dict(self.config, disk_host_mount='/mnt/d')
        self.free['/mnt/d'] = 10
        self.free['/'] = 80
        result = disk_guard.check(self.state, config, 102, **self.inputs)
        self.assertEqual(result['host_mount'], '/mnt/d')
        self.assertEqual(result['status'], 'trip')
        self.assertEqual(self.run.call_count, 1)

        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=r'F:\wsl\TestDistro')
        self.free['/mnt/f'] = 90
        self.assertEqual(disk_guard.check(self.state, self.config, 86499, **self.inputs)['host_mount'], '/mnt/d')
        self.assertEqual(self.run.call_count, 1)
        result = disk_guard.check(self.state, self.config, 86500, **self.inputs)
        self.assertEqual(result['host_mount'], '/mnt/f')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(self.run.call_count, 2)

    def test_trip_holds_until_free_reaches_warn_then_clears(self):
        for now, free, status in [(100, 20, 'warn'), (101, 19, 'trip'), (102, 20, 'trip'),
                                  (103, 49, 'trip'), (104, 50, 'ok'), (105, 49, 'warn')]:
            with self.subTest(free=free, now=now):
                self.free['/'] = free
                self.assertEqual(disk_guard.check(self.state, self.config, now, **self.inputs)['status'], status)
        config = dict(self.config, disk_trip_gib=5, disk_warn_gib=10)
        self.free['/'] = 4
        self.assertEqual(disk_guard.check(self.state, config, 106, **self.inputs)['status'], 'trip')
        self.free['/'] = 9
        self.assertEqual(disk_guard.check(self.state, config, 107, **self.inputs)['status'], 'trip')
        disabled = disk_guard.check(self.state, dict(config, disk_guard=False), 108, **self.inputs)
        self.assertEqual(disabled['status'], 'ok')
        self.free['/'] = 10
        self.assertEqual(disk_guard.check(self.state, config, 109, **self.inputs)['status'], 'ok')

    def test_check_is_cached_for_disk_check_s(self):
        config = {'disk_check_s': 10}
        first = disk_guard.check(config=config, now=100, **self.inputs)
        self.assertEqual(first['status'], 'ok')
        cache = json.loads((self.state / 'disk_guard.json').read_text())
        self.assertEqual(cache, dict(checked_at=100, free_root=80, free_host=None, host_mount=None,
                                     host_resolved_at=None, status='ok', tripped_at=None, alerted_at=None))
        self.free['/'] = 10
        self.assertEqual(disk_guard.check(config=config, now=109, **self.inputs), first)
        self.statvfs.assert_called_once_with('/')
        result = disk_guard.check(config=config, now=110, **self.inputs)
        self.assertEqual(result['status'], 'trip')
        self.assertEqual(result['free_root'], 10)
        self.assertEqual(self.statvfs.call_args_list, [call('/'), call('/')])

    def test_non_wsl_skips_host_and_checks_root(self):
        self.free['/'] = 35
        result = disk_guard.check(self.state, self.config, 100, **self.inputs)
        self.assertEqual(result['status'], 'warn')
        self.assertEqual(result['free_root'], 35)
        self.assertIsNone(result['free_host'])
        self.assertIsNone(result['host_mount'])
        self.statvfs.assert_called_once_with('/')
        self.run.assert_not_called()

        self.env['WSL_DISTRO_NAME'] = 'TestDistro'
        self.run.side_effect = FileNotFoundError('powershell.exe')
        self.assertEqual(disk_guard.check(self.state, self.config, 101, **self.inputs), result)

    def test_alert_sent_once_per_trip(self):
        config = dict(self.config, spend={'alert_methods': ['tmux']})
        self.free['/'] = 35
        self.assertEqual(disk_guard.check(self.state, config, 100, **self.inputs)['status'], 'warn')
        self.alert.assert_not_called()
        self.free['/'] = 10
        result = disk_guard.check(self.state, config, 101, **self.inputs)
        self.assertEqual(result['status'], 'trip')
        self.assertEqual(self.alert.call_count, 1)
        cache = json.loads((self.state / 'disk_guard.json').read_text())
        self.assertEqual(cache['tripped_at'], 101)
        self.assertEqual(cache['alerted_at'], 101)
        owner, message = self.alert.call_args.args
        self.assertEqual(owner.config['alert_methods'], ['tmux'])
        self.assertEqual(message, disk_guard.line(result))

        self.assertTrue(disk_guard.tripped(self.state, config, now=102, **self.inputs))
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as exit_info:
            disk_guard.guard('./hx route run', self.state, config, now=103, **self.inputs)
        self.assertNotEqual(exit_info.exception.code, 0)
        self.assertIn('/ free 10.0 GiB', err.getvalue())
        self.assertEqual(self.alert.call_count, 1)

        self.free['/'] = 50
        self.assertEqual(disk_guard.check(self.state, config, 104, **self.inputs)['status'], 'ok')
        self.assertEqual(self.alert.call_count, 1)
        self.free['/'] = 10
        self.assertEqual(disk_guard.check(self.state, config, 105, **self.inputs)['status'], 'trip')
        self.assertEqual(self.alert.call_count, 2)


if __name__ == '__main__':
    unittest.main()
