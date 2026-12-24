"""Tests for release.run when git push fails (stdlib unittest; no real remote)."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HARNESS = os.path.dirname(HERE)
if HARNESS not in sys.path:
    sys.path.insert(0, HARNESS)

import release  # noqa: E402


def git(root, *args):
    p = subprocess.run(['git'] + list(args), cwd=root, capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError('git %s failed: %s' % (' '.join(args), p.stderr))
    return p.stdout


class StubRunner:
    def __init__(self):
        self.calls = []

    def selftest(self, root):
        self.calls.append(('selftest', root))
        return 0

    def project(self, project_root, cmd):
        self.calls.append(('project', project_root, cmd))
        return 0

    def close(self, root, id, note):
        self.calls.append(('close', root, id, note))
        return 0


class PushFailTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='release-push-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = os.path.join(self.tmp, 'project')
        os.makedirs(self.project)
        self.root = os.path.join(self.tmp, 'clone')
        os.makedirs(os.path.join(self.root, 'templates', 'harness'))
        os.makedirs(os.path.join(self.root, 'docs', 'inbox'))
        with open(os.path.join(self.root, 'install.py'), 'w', encoding='utf-8') as f:
            f.write("VERSION = '1.0.9'\n")
        with open(os.path.join(self.root, 'templates', 'harness', 'harness.py'), 'w', encoding='utf-8') as f:
            f.write('# harness\n')
        self.ticket = 'bug-1'
        with open(os.path.join(self.root, 'docs', 'inbox', self.ticket + '.md'), 'w', encoding='utf-8') as f:
            f.write('# Push fails test\n\nroot: %s\n' % self.project)
        git(self.root, 'init', '-q')
        git(self.root, 'config', 'user.name', 'Release Test')
        git(self.root, 'config', 'user.email', 'release-test@example.invalid')
        git(self.root, 'config', 'commit.gpgsign', 'false')
        git(self.root, 'config', 'core.hooksPath', os.path.join(self.tmp, 'no-hooks'))
        git(self.root, 'add', '--', 'install.py', 'templates/harness/harness.py',
            'docs/inbox/%s.md' % self.ticket)
        git(self.root, 'commit', '-q', '-m', 'initial')
        self.initial = git(self.root, 'rev-parse', 'HEAD').strip()
        git(self.root, 'remote', 'add', 'origin', os.path.join(self.tmp, 'missing-origin.git'))

    def test_push_fail_names_sha(self):
        runner = StubRunner()
        lines = []
        rc = release.run(self.root, self.ticket, 'fix push', runner=runner, out=lines.append)
        output = '\n'.join(lines)
        self.assertEqual(rc, 1, output)
        self.assertIn('release: step push failed', output)
        head = git(self.root, 'rev-parse', 'HEAD').strip()
        self.assertNotEqual(head, self.initial)
        short = git(self.root, 'rev-parse', '--short', 'HEAD').strip()
        self.assertIn(short, output)
        m = re.search(r'done: ([^;]*);', output)
        self.assertIsNotNone(m, output)
        done = [s.strip() for s in m.group(1).split(',')]
        for step in ('bump', 'selftest', 'commit'):
            self.assertIn(step, done)
        self.assertIn('--from push', output)
        shown = git(self.root, 'show', 'HEAD:install.py')
        self.assertIn("VERSION = '1.0.10'", shown)
        names = [c[0] for c in runner.calls]
        self.assertNotIn('project', names)
        self.assertNotIn('close', names)


if __name__ == '__main__':
    unittest.main()
