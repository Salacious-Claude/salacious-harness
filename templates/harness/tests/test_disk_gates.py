#!/usr/bin/env python3
"""Exercise the route and Codex command gates with isolated state."""
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import codex_delegate
import disk_guard
import freeze
import providers
import route_run


class DiskGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'test-state'
        self.state.mkdir()
        checks = partial(disk_guard.check, root=self.root, now=100,
                         statvfs=Mock(side_effect=AssertionError('unexpected disk probe')),
                         run=Mock(side_effect=AssertionError('unexpected command')))
        for fixture in (
            patch.dict(os.environ, HARNESS_STATE_DIR=str(self.state)),
            patch.object(freeze, 'LOCK', self.state / 'freeze.json'),
            patch.object(providers, 'FILE', self.state / 'providers.json'),
            patch.object(codex_delegate, 'STATE', self.state / 'codex'),
            patch.object(disk_guard, 'check', wraps=checks),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def set_disk(self, status, root_free):
        (self.state / 'disk_guard.json').write_text(json.dumps(dict(
            status=status, checked_at=100, free_root=root_free, free_host=70,
            host_mount='/mnt/e', host_resolved_at=100,
            tripped_at=100 if status == 'trip' else None,
            alerted_at=100 if status == 'trip' else None,
        )))

    def assert_disk_refusal(self, command, error, stderr):
        self.assertEqual(error.exception.code, disk_guard.EXIT_DISK_TRIPPED)
        self.assertEqual(stderr.getvalue(), f'harness disk guard: {command} refused. '
                         'DISK TRIP: / free 9.0 GiB, /mnt/e free 70.0 GiB, free space below 20 GiB\n')

    def test_route_run_refused_when_disk_tripped(self):
        self.set_disk('trip', 9)
        stderr = io.StringIO()
        with patch.object(route_run, '_real_runtime', side_effect=AssertionError('route started')), \
                redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
            route_run.main(['run', 'request'])
        self.assert_disk_refusal('./hx route run', error, stderr)

    def test_route_run_allowed_when_disk_ok(self):
        self.set_disk('ok', 80)
        runtime = SimpleNamespace(state=str(self.root / 'route-state'))
        with patch.object(route_run, '_real_runtime', return_value=runtime), \
                patch.object(route_run, 'drive', return_value={'status': 'done'}) as drive, \
                patch.object(route_run, '_summary', return_value='done'), redirect_stdout(io.StringIO()):
            self.assertEqual(route_run.main(['run', 'request', '--test', 'true']), 0)
        disk_guard.check.assert_called_once()
        drive.assert_called_once_with(runtime, 'request', test_cmd='true', apply=False, preset=None)

    def test_codex_add_refused_when_disk_tripped(self):
        self.set_disk('trip', 9)
        commands = (['add', '--mode', 'review', '--title', 'task'], ['run', 'cx-001'], ['resume', 'cx-001'])
        for argv in commands:
            with self.subTest(command=argv[0]):
                stderr = io.StringIO()
                with patch.object(sys, 'argv', ['codex_delegate.py', *argv]), \
                        patch.object(codex_delegate, 'cmd_' + argv[0], side_effect=AssertionError('Codex started')), \
                        redirect_stderr(stderr), self.assertRaises(SystemExit) as error:
                    codex_delegate.main()
                self.assert_disk_refusal('./hx codex ' + argv[0], error, stderr)
        self.assertFalse(codex_delegate.STATE.exists())

    def test_codex_status_allowed_when_disk_tripped(self):
        self.set_disk('trip', 9)
        stdout = io.StringIO()
        with patch.object(sys, 'argv', ['codex_delegate.py', 'status']), \
                patch.object(codex_delegate, 'installed', return_value=None), redirect_stdout(stdout):
            self.assertEqual(codex_delegate.main(), 0)
        self.assertEqual(json.loads(stdout.getvalue())['queue'], {})
        disk_guard.check.assert_not_called()
        with patch.object(sys, 'argv', ['codex_delegate.py', 'resume', 'cx-001']), \
                patch.object(codex_delegate, 'cmd_resume', side_effect=AssertionError('Codex started')), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            codex_delegate.main()
        self.assertEqual(error.exception.code, disk_guard.EXIT_DISK_TRIPPED)

    def test_route_status_reads_interrupted_report(self):
        self.set_disk('trip', 9)
        report = self.state / 'route' / 'runs' / '20261202-103000-1' / 'report.json'
        report.parent.mkdir(parents=True)
        report.write_text(json.dumps(dict(status='interrupted', was_status='paused', partial=True,
                                          interrupted_at=100, request='request')))
        stdout = io.StringIO()
        stderr = io.StringIO()
        engine = SimpleNamespace(health=route_run.route.Health())
        with patch.object(route_run, 'HERE', str(self.root)), \
                patch.object(route_run.Runtime, 'engine', return_value=engine), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(route_run.main(['status']), 0)
        self.assertEqual(stdout.getvalue().splitlines()[-1], f'last run: {report} (interrupted)')
        self.assertEqual(stderr.getvalue(), '')
        disk_guard.check.assert_not_called()


if __name__ == '__main__':
    unittest.main()
