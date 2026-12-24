#!/usr/bin/env python3
"""Tests for release.py. Every repo, bare origin and project dir is a temp dir; the runner is a stub.
Run: python3 templates/harness/tests/test_release.py"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HARNESS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, HARNESS)
import release  # noqa: E402

TID = '20261210-120000-ABCD'
TITLE = 'Release step fails on fresh clone'
NOTE = 'Fixed the release step'


def git(cwd, *args):
    p = subprocess.run(['git'] + list(args), cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError('git %s failed: %s' % (' '.join(args), p.stderr))
    return p.stdout


class StubRunner:
    def __init__(self, selftest_rc=0):
        self.calls = []
        self.selftest_rc = selftest_rc

    def selftest(self, root):
        self.calls.append(('selftest', root))
        return self.selftest_rc

    def project(self, project_root, cmd):
        self.calls.append(('project', project_root, cmd))
        return 0

    def close(self, root, id, note):
        self.calls.append(('close', root, id, note))
        return 0


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix='test_release_')
        self.origin = os.path.join(self.base, 'origin.git')
        self.clone = os.path.join(self.base, 'clone')
        self.project = os.path.join(self.base, 'project')
        os.makedirs(self.project)
        git(self.base, 'init', '--bare', '-q', self.origin)
        git(self.base, 'clone', '-q', self.origin, self.clone)
        git(self.clone, 'config', 'user.name', 'Release Test')
        git(self.clone, 'config', 'user.email', 'release-test@example.invalid')
        git(self.clone, 'config', 'commit.gpgsign', 'false')
        _write(os.path.join(self.clone, 'install.py'), "#!/usr/bin/env python3\nVERSION = '1.0.9'\n")
        _write(os.path.join(self.clone, 'templates', 'harness', 'harness.py'), '# harness\n')
        _write(os.path.join(self.clone, 'docs', 'inbox', TID + '.md'),
               '# %s\nstatus: open\nroot: %s\n\nDetail.\n' % (TITLE, self.project))
        _write(os.path.join(self.clone, 'CLAUDE.md'), '# rules\n')
        git(self.clone, 'add', '--', 'install.py', 'templates', 'docs', 'CLAUDE.md')
        git(self.clone, 'commit', '-q', '-m', 'initial')
        git(self.clone, 'push', '-q', '-u', 'origin', 'HEAD')
        with open(os.path.join(self.clone, 'CLAUDE.md'), 'a', encoding='utf-8') as f:
            f.write('local edit\n')
        self.lines = []
        self.runner = StubRunner()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _install_bytes(self):
        with open(os.path.join(self.clone, 'install.py'), 'rb') as f:
            return f.read()

    def _run(self, **kw):
        return release.run(self.clone, TID, NOTE, runner=self.runner, out=self.lines.append, **kw)

    def test_dry_run_changes_nothing(self):
        before = self._install_bytes()
        head = git(self.clone, 'rev-parse', 'HEAD')
        self.assertEqual(self._run(dry_run=True), 0)
        self.assertEqual(self._install_bytes(), before)
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), head)
        self.assertEqual(self.runner.calls, [])

    def test_commit_message_and_push_to_fake_remote(self):
        self.assertEqual(self._run(), 0, '\n'.join(self.lines))
        branch = git(self.clone, 'rev-parse', '--abbrev-ref', 'HEAD').strip()
        msg = git(self.origin, 'log', '-1', '--format=%B', branch)
        self.assertIn(TITLE, msg)
        self.assertIn(TID, msg)
        self.assertIn(NOTE, msg)
        self.assertIn('Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>', msg)
        self.assertTrue(msg.startswith('Harness 1.0.10: %s (%s)' % (TITLE, TID)), msg)
        self.assertIn("VERSION = '1.0.10'", self._install_bytes().decode('utf-8'))
        self.assertIn("VERSION = '1.0.10'", git(self.origin, 'show', branch + ':install.py'))

    def test_claude_md_never_staged(self):
        self.assertEqual(self._run(), 0, '\n'.join(self.lines))
        names = git(self.clone, 'show', '--name-only', '--format=', 'HEAD').split()
        self.assertIn('install.py', names)
        self.assertNotIn('CLAUDE.md', names)
        status = git(self.clone, 'status', '--porcelain')
        self.assertIn(' M CLAUDE.md', status)

    def test_selftest_fail_restores_version_and_stops(self):
        self.runner = StubRunner(selftest_rc=1)
        before = self._install_bytes()
        head = git(self.clone, 'rev-parse', 'HEAD')
        self.assertEqual(self._run(), 1)
        self.assertEqual(self._install_bytes(), before)
        self.assertEqual(git(self.clone, 'rev-parse', 'HEAD'), head)
        self.assertIn('release: step selftest failed', '\n'.join(self.lines))
        self.assertEqual([c[0] for c in self.runner.calls], ['selftest'])

    def test_not_harness_repo_exit_2(self):
        empty = os.path.join(self.base, 'not_harness')
        os.makedirs(empty)
        lines = []
        self.assertEqual(release.run(empty, TID, NOTE, runner=self.runner, out=lines.append), 2)
        self.assertIn('release: only in the harness repo', lines)
        self.assertEqual(self.runner.calls, [])


if __name__ == '__main__':
    unittest.main()
