#!/usr/bin/env python3
"""Tests for `hx proposer stats`, `hx proposer mode` and the drive/score/category in `hx proposer status`.

Runs harness.cmd_proposer against a temp ROOT and a temp HX_PROPOSER_HOME; no daemon is started.
Run: python3 templates/harness/tests/test_proposer_cli.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HARNESS)
import harness  # noqa: E402
import proposer_daemon  # noqa: E402
import proposer_inbox  # noqa: E402
import proposer_profile  # noqa: E402


class ProposerCliTest(unittest.TestCase):
    """`hx proposer` against a temp ROOT and temp HX_PROPOSER_HOME; no daemon is started."""

    def setUp(self):
        self._root = tempfile.TemporaryDirectory(prefix='proposer-cli-root-')
        self._home = tempfile.TemporaryDirectory(prefix='proposer-cli-home-')
        self.root = self._root.name
        self.home = self._home.name
        env = mock.patch.dict(os.environ, {'HX_PROPOSER_HOME': self.home, 'HX_TEST_RUN': '1'})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._home.cleanup)
        self.addCleanup(self._root.cleanup)

    def _run(self, args):
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(harness, 'ROOT', self.root), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = harness.cmd_proposer(args)
        return rc, out.getvalue()

    def test_stats_prints_format_stats_default_7_days(self):
        now = time.time()
        proposer_profile.append(self.home, {'ts': now - 3 * 86400, 'project': self.root, 'mode': 'scan',
                                            'wall_s': 12, 'tokens': 100, 'candidates': 4, 'kept': 2,
                                            'dropped': 2, 'scores': [3, 7]})
        proposer_profile.append(self.home, {'ts': now - 10 * 86400, 'project': self.root, 'mode': 'scan',
                                            'wall_s': 50, 'tokens': 900, 'candidates': 9, 'kept': 9,
                                            'dropped': 0, 'scores': [9]})
        with open(os.path.join(self.home, 'projects.json'), 'w', encoding='utf-8') as fh:
            json.dump({self.root: {}}, fh)
        proposer_inbox.add(self.root, {'id': 'F1', 'title': 't', 'file': 'a.py', 'line': 1},
                           category='bug', score=8, model='m1')
        proposer_inbox.done(self.root, 'F1', 'fixed')
        self.assertEqual(proposer_daemon.load_projects(self.home), {self.root: {}})

        rc, out = self._run(['stats'])
        self.assertEqual(rc, 0, out)
        expected = proposer_profile.format_stats(proposer_profile.stats(self.home, [self.root], days=7))
        self.assertEqual(out.rstrip('\n'), expected)
        self.assertIn('passes: 1', out)
        self.assertIn('tokens: 100', out)
        self.assertIn('category bug: useful 1', out)

        rc, out = self._run(['stats', '--days', '30'])
        self.assertEqual(rc, 0, out)
        expected = proposer_profile.format_stats(proposer_profile.stats(self.home, [self.root], days=30))
        self.assertEqual(out.rstrip('\n'), expected)
        self.assertIn('passes: 2', out)

    def test_stats_bad_days_is_usage_exit_2(self):
        for args in (['stats', '--days', 'x'], ['stats', '--days', '0'], ['stats', '--days', '-3'],
                     ['stats', '--days'], ['stats', '--days', '1.5']):
            rc, out = self._run(args)
            self.assertEqual(rc, 2, (args, out))
            self.assertEqual(out.rstrip('\n'), harness.PROPOSER_USAGE, args)

    def test_mode_prints_and_sets_drive(self):
        rc, out = self._run(['mode'])
        self.assertEqual(rc, 0, out)
        self.assertIn('auto', out)
        self.assertEqual(proposer_daemon.get_drive(), 'auto')

        rc, out = self._run(['mode', 'manual'])
        self.assertEqual(rc, 0, out)
        self.assertEqual(proposer_daemon.get_drive(), 'manual')
        self.assertTrue(os.path.isfile(os.path.join(self.home, 'drive.json')))
        rc, out = self._run(['mode'])
        self.assertEqual(rc, 0, out)
        self.assertIn('manual', out)

        rc, out = self._run(['mode', 'auto'])
        self.assertEqual(rc, 0, out)
        self.assertEqual(proposer_daemon.get_drive(), 'auto')

    def test_mode_bad_value_is_usage_exit_2(self):
        proposer_daemon.set_drive('manual')
        for args in (['mode', 'fast'], ['mode', 'AUTO'], ['mode', 'auto', 'manual']):
            rc, out = self._run(args)
            self.assertEqual(rc, 2, (args, out))
            self.assertEqual(out.rstrip('\n'), harness.PROPOSER_USAGE, args)
        self.assertEqual(proposer_daemon.get_drive(), 'manual')

    def test_status_shows_drive_and_finding_score_category(self):
        proposer_daemon.set_drive('manual')
        proposer_inbox.add(self.root, {'id': 'S1', 'title': 'leak', 'file': 'b.py', 'line': 7},
                           category='perf', score=6)
        rc, out = self._run(['status'])
        self.assertEqual(rc, 0, out)
        self.assertIn('drive: manual', out)
        lines = [ln for ln in out.splitlines() if 'S1' in ln]
        self.assertEqual(len(lines), 1, out)
        self.assertIn('6', lines[0])
        self.assertIn('perf', lines[0])
        self.assertIn('score=6', lines[0])
        self.assertIn('category=perf', lines[0])
        self.assertIn('leak', lines[0])


if __name__ == '__main__':
    unittest.main()
