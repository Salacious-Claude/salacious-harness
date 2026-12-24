"""Tests for importing an external folder as a new session (docs/specs/2026-12-16-import-external-project-design.md).

Covers backend.py class NewProjects, submit() mode 'import', import_target, console config key imported_projects and
the newprojectlist listing 'imported'. tmux and the installer are stubbed; HOME, roots and scratch folders are tempfile.
"""
import importlib.util
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('backend', Path(__file__).resolve().parents[2] / 'templates/console/backend.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


class ImportProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.realpath(self.tmp.name)
        env = mock.patch.dict(os.environ, {'HOME': self.home})
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        self.running = set()  # tmux sessions the stubbed tmux reports as running
        self.fail_install = False
        config = mock.patch.object(b, 'console_config', return_value={})
        self.console_config = config.start()
        self.addCleanup(config.stop)
        tmux = mock.patch.object(b, 'tmux', side_effect=self.fake_tmux)
        self.tmux_mock = tmux.start()
        self.addCleanup(tmux.stop)
        for name, value in [('live_session_names', []), ('launch_project', True),
                            ('project_installer', os.path.join(self.home, 'fake-source', 'install.py'))]:
            patch = mock.patch.object(b, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        self.harness = self.scratch()
        self.cfg_path = Path(self.harness) / 'config.json'
        harness_dir = mock.patch.object(b, 'HARNESS_DIR', self.harness)
        harness_dir.start()
        self.addCleanup(harness_dir.stop)
        self.manager = b.NewProjects(home=self.home, runner=self.runner, ready=lambda s: True,
                                     config_path=str(Path(self.home) / 'claude.json'),
                                     trust_writer=mock.Mock())

    def scratch(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def fake_tmux(self, *args):
        if args and args[0] == 'has-session':
            target = args[-1].lstrip('=')
            if target not in self.running:
                raise subprocess.CalledProcessError(1, ['tmux'] + list(args))
        return b''

    def runner(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[:2] == ['git', '-C'] and 'rev-parse' in argv:
            return mock.Mock(returncode=128, stdout=b'', stderr=b'not a git repository\n')
        if argv[:1] == ['./hx']:
            # Run the folder's own hx for real, so a run that must not happen leaves its marker behind.
            cwd = kwargs['cwd']
            done = subprocess.run([os.path.join(cwd, 'hx')] + list(argv[1:]), cwd=cwd,
                                  capture_output=True, timeout=30, check=False)
            return mock.Mock(returncode=done.returncode, stdout=done.stdout, stderr=done.stderr)
        if b.project_installer() in argv:
            if self.fail_install:
                return mock.Mock(returncode=1, stdout=b'', stderr=b'install boom\n')
        return mock.Mock(returncode=0, stdout=b'', stderr=b'')

    def wait(self, jid):
        for _ in range(1000):
            result = self.manager.status(jid)
            if result['state'] != 'running':
                return result
            time.sleep(.01)
        self.fail('job did not finish')

    def folder(self, name='External App'):
        path = Path(self.scratch()) / name
        path.mkdir()
        return path

    def read_cfg(self):
        return json.loads(self.cfg_path.read_text())

    def test_running_tmux_session_name_is_refused(self):
        ext = self.folder()
        (ext / 'README.md').write_text('keep\n')
        self.running.add('taken')
        with self.assertRaises(ValueError) as caught:
            self.manager.submit(dict(mode='import', path=str(ext), name='taken', request_key='taken'))
        self.assertIn('taken', str(caught.exception),
                      'spec 2: a running tmux session of the requested name is refused, error names the session')
        self.assertTrue(any(c.args[:1] == ('has-session',) for c in self.tmux_mock.call_args_list),
                        'spec 2: the running session check must ask tmux')
        self.assertFalse(any(b.project_installer() in argv for argv, _ in self.calls),
                         'spec 2: a refused import must not run the installer')
        self.assertEqual((ext / 'README.md').read_text(), 'keep\n')

    def test_import_records_path_once_and_keeps_other_config_keys(self):
        ext = self.folder()
        real_ext = os.path.realpath(str(ext))
        seeded = {'source': 'keep-source', 'version': 7,
                  'console': {'other': 42, 'theme': 'dark', 'project_roots': ['~'],
                              'imported_projects': []}}
        self.cfg_path.write_text(json.dumps(seeded))
        for key in ('imp1', 'imp2'):
            result = self.wait(self.manager.submit(dict(mode='import', path=str(ext), name='ext-app',
                                                        request_key=key))['job_id'])
            self.assertEqual(result['state'], 'done', result)
        cfg = self.read_cfg()
        self.assertEqual(cfg['console']['imported_projects'].count(real_ext), 1,
                         'spec 4: the imported absolute path is in console imported_projects exactly once')
        self.assertTrue(os.path.isabs(cfg['console']['imported_projects'][0]),
                        'spec 4: imported_projects stores absolute paths')
        for key, value in seeded['console'].items():
            if key != 'imported_projects':
                self.assertEqual(cfg['console'].get(key), value,
                                 'spec 4: console config key %s seeded before the import must be unchanged' % key)
        self.assertEqual({k: v for k, v in cfg.items() if k != 'console'},
                         {k: v for k, v in seeded.items() if k != 'console'},
                         'spec 4: config keys outside console must be unchanged')

    def test_hx_with_harness_config_updates_else_installer_without_running_hx(self):
        marker_dir = Path(self.scratch())

        managed = self.folder('managed')
        managed_marker = marker_dir / 'managed-ran'
        (managed / 'hx').write_text('#!/bin/sh\ntouch %s\n' % shlex.quote(str(managed_marker)))
        (managed / 'hx').chmod(0o755)
        (managed / '.claude' / 'harness').mkdir(parents=True)
        (managed / '.claude' / 'harness' / 'config.json').write_text('{}')
        real_managed = os.path.realpath(str(managed))
        res = self.wait(self.manager.submit(dict(mode='import', path=str(managed), name='managed',
                                                 request_key='managed'))['job_id'])
        self.assertEqual(res['state'], 'done', res)
        self.assertIn((['./hx', 'update'], real_managed), [(argv, kw.get('cwd')) for argv, kw in self.calls],
                      'spec builder answer: executable hx with .claude/harness/config.json goes the ./hx update way')
        self.assertIn('update', [s['name'] for s in res['steps']])
        self.assertNotIn('install', [s['name'] for s in res['steps']])
        self.assertTrue(managed_marker.exists(), 'test stub check: the ./hx update run must execute the hx script')

        self.calls.clear()
        foreign = self.folder('foreign')
        foreign_marker = marker_dir / 'foreign-ran'
        (foreign / 'hx').write_text('#!/bin/sh\ntouch %s\n' % shlex.quote(str(foreign_marker)))
        (foreign / 'hx').chmod(0o755)
        real_foreign = os.path.realpath(str(foreign))
        res = self.wait(self.manager.submit(dict(mode='import', path=str(foreign), name='foreign',
                                                 request_key='foreign'))['job_id'])
        self.assertEqual(res['state'], 'done', res)
        self.assertIn([b.sys.executable, b.project_installer(), '--project-dir', real_foreign, '--name', 'foreign'],
                      [argv for argv, _ in self.calls],
                      'spec builder answer: executable hx without .claude/harness/config.json goes the installer way')
        self.assertFalse(any(argv[:1] == ['./hx'] for argv, _ in self.calls),
                         'spec builder answer: a foreign executable hx is never executed')
        self.assertFalse(foreign_marker.exists(),
                         'spec builder answer: a foreign executable hx is never executed (marker file was written)')

    def test_failed_install_keeps_files_and_is_retryable_with_absolute_path(self):
        ext = self.folder('My External App')
        (ext / 'README.md').write_text('keep me\n')
        (ext / 'src').mkdir()
        (ext / 'src' / 'main.py').write_text('print(1)\n')
        (ext / '.gitignore').write_text('build/\n')
        before = sorted(str(p.relative_to(ext)) for p in ext.rglob('*'))
        real_ext = os.path.realpath(str(ext))
        self.fail_install = True
        failed_jid = self.manager.submit(dict(mode='import', path=str(ext), name='my-app',
                                              request_key='fail'))['job_id']
        failed = self.wait(failed_jid)
        self.assertEqual(failed['state'], 'failed', failed)
        self.assertTrue(ext.is_dir(), 'spec 3: a failed import never removes the folder')
        self.assertEqual(sorted(str(p.relative_to(ext)) for p in ext.rglob('*')), before,
                         'spec non-goals: no file of the imported folder is deleted or moved')
        self.assertEqual((ext / 'README.md').read_text(), 'keep me\n')
        self.assertEqual((ext / 'src' / 'main.py').read_text(), 'print(1)\n')
        self.assertEqual((ext / '.gitignore').read_text(), 'build/\n')
        self.assertTrue(failed['retryable'], 'spec 3: a failed import is retryable')
        self.assertTrue(real_ext in failed.get('error', '') or failed.get('path') == real_ext,
                        'spec 3: the error or status shows the folder absolute path: %r' % failed)

        self.fail_install = False
        retried = self.wait(self.manager.submit(dict(mode='import', path=str(ext), name='my-app',
                                                     request_key='retry', retry_job=failed_jid))['job_id'])
        self.assertEqual(retried['state'], 'done', retried)

    def test_listing_skips_missing_imported_path_and_keeps_config(self):
        ext = self.folder('Kept Project')
        real_ext = os.path.realpath(str(ext))
        missing = str(Path(self.scratch()) / 'gone')
        self.cfg_path.write_text(json.dumps({'console': {'other': 1, 'imported_projects': [real_ext, missing]}}))
        self.console_config.side_effect = lambda: self.read_cfg()['console']

        listing = self.manager.listing()
        paths = [item['path'] for item in listing['imported']]
        self.assertNotIn(missing, paths, 'spec 4: a missing imported path is skipped by the listing')
        self.assertIn(real_ext, paths, 'spec 4: an existing imported path is listed')
        self.assertIn(missing, self.read_cfg()['console']['imported_projects'],
                      'spec 4: a missing imported path is skipped, not removed, from console imported_projects')

        # A later import rewrites the config; the missing path still stays.
        res = self.wait(self.manager.submit(dict(mode='import', path=str(ext), name='kept',
                                                 request_key='kept'))['job_id'])
        self.assertEqual(res['state'], 'done', res)
        self.manager.listing()
        self.assertIn(missing, self.read_cfg()['console']['imported_projects'],
                      'spec 4: a missing imported path is skipped, not removed, from console imported_projects')


if __name__ == "__main__":
    unittest.main()
