#!/usr/bin/env python3
"""Tests for the selftest / release commands, the Gemini week notice wiring and install.OWNED.

Run: python3 templates/harness/tests/test_cli_wiring.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(HARNESS))
sys.path.insert(0, HARNESS)
import harness  # noqa: E402
import ctx_guard  # noqa: E402
import selftest  # noqa: E402
import release  # noqa: E402
import week_notice  # noqa: E402
import spend_guard  # noqa: E402
import route  # noqa: E402
import quota_note  # noqa: E402

NOTICE_LINE = 'GEMINI WEEK 85%: test notice line'


def _load_install():
    spec = importlib.util.spec_from_file_location('_cli_wiring_install', os.path.join(REPO, 'install.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _status_result():
    return {
        'status': 'ok', 'reason': 'below spend thresholds', 'latch': {}, 'scan_age': 1.5, 'watcher': True,
        'thresholds': {'claude': {'120': [1000000, 1600000]}, 'codex': {'120': [450000, 700000]},
                       'week_percent': 90},
        'numbers': {'claude_120': 0, 'codex_120': 0},
        'gemini_week': {'used': 85.0, 'asof': 1000.0, 'high': False},
    }


def _spend_status(**notice_kwargs):
    fake_guard = mock.MagicMock()
    fake_guard.tripped.return_value = False
    out = io.StringIO()
    with mock.patch.object(spend_guard, '_guard', return_value=fake_guard), \
            mock.patch.object(spend_guard, 'status', return_value=_status_result()), \
            mock.patch.object(spend_guard, 'waste_line', return_value='waste: 0'), \
            mock.patch.object(week_notice, 'notice', **notice_kwargs), \
            mock.patch.object(week_notice, 'text', return_value=NOTICE_LINE), \
            contextlib.redirect_stdout(out):
        rc = harness.cmd_spend(['status'])
    return rc, out.getvalue()


class CliWiringTest(unittest.TestCase):
    def test_main_dispatches_selftest_and_release(self):
        for name, module in (('selftest', selftest), ('release', release)):
            with mock.patch.object(sys, 'argv', ['hx', name, '--help']), \
                    mock.patch.object(os, 'chdir'), \
                    mock.patch.object(module, 'main', return_value=7) as fake:
                rc = harness.main()
            fake.assert_called_once_with(['--help'], harness.ROOT)
            self.assertEqual(rc, 7)

    def test_main_dispatches_quota(self):
        off = {'codex': {'meter': 'codex_week', 'reset_at': 3.0, 'since': 1.0, 'off_at': 2.0},
               'last_on': {'gemini': 1.0}}
        off_line = 'codex switched off by the system'
        for note, autooff, expected in (
                ({'return_value': 'QUOTA: test note'}, off, ['QUOTA: test note', off_line]),
                ({'return_value': ''}, off, ['quota: no watch or hard meters', off_line]),
                ({'return_value': ''}, {}, ['quota: no watch or hard meters']),
                ({'side_effect': Exception('boom')}, {}, ['quota: forecast unavailable'])):
            out = io.StringIO()
            with mock.patch.object(sys, 'argv', ['hx', 'quota']), \
                    mock.patch.object(os, 'chdir'), \
                    mock.patch.object(quota_note, 'note', **note) as fake, \
                    mock.patch.object(quota_note, 'load', return_value=({}, autooff, [])), \
                    contextlib.redirect_stdout(out):
                rc = harness.main()
            fake.assert_called_once_with()
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().splitlines(), expected)

    def test_statusline_dispatched_and_documented(self):
        for args in ([], ['full'], ['min'], ['show'], ['--render']):
            with mock.patch.object(sys, 'argv', ['hx', 'statusline'] + args), \
                    mock.patch.object(os, 'chdir'), \
                    mock.patch.object(harness, 'cmd_statusline', return_value=7) as fake:
                rc = harness.main()
            fake.assert_called_once_with(args)
            self.assertEqual(rc, 7)
        self.assertIn('hx statusline [full|min|show]', harness.__doc__)
        self.assertNotIn('--render', harness.__doc__)   # hidden flag
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['hx', 'help']), \
                mock.patch.object(os, 'chdir'), contextlib.redirect_stdout(out):
            self.assertEqual(harness.main(), 0)
        self.assertIn('hx statusline [full|min|show]', out.getvalue())
        self.assertNotIn('--render', out.getvalue())
        with open(os.path.join(REPO, 'templates', 'CLAUDE.section.md'), encoding='utf-8') as f:
            doc = f.read()
        self.assertIn('`./hx statusline [full|min|show]`', doc)
        self.assertNotIn('--render', doc)

    def test_park_override_and_unpark_remote_dispatched(self):
        import park_override

        def run(*args):
            out = io.StringIO()
            with mock.patch.object(sys, 'argv', ['hx'] + list(args)), \
                    mock.patch.object(os, 'chdir'), contextlib.redirect_stdout(out):
                rc = harness.main()
            return rc, out.getvalue().splitlines()

        with tempfile.TemporaryDirectory(prefix='cli-wiring-override-') as d, \
                mock.patch.dict(os.environ, {'HARNESS_ANNOUNCE_DIR': d}):
            self.assertEqual(run('park-override', 'status'), (0, ['inactive']))
            self.assertEqual(run('unpark', '--remote'), (3, [park_override._REFUSED_REASON]))
            for args, granted in (((), park_override.DEFAULT_MIN), (('5',), 5), (('999',), park_override.MAX_MIN),
                                  (('0',), 1)):
                rc, lines = run('park-override', *args)
                until = harness.time.strftime('%H:%M', harness.time.localtime(park_override.active()))
                self.assertEqual((rc, lines), (0, [
                    'park override active for %d min (until %s): external sessions may run ./hx unpark --remote'
                    % (granted, until)]))
            rc, lines = run('park-override', 'status')
            self.assertEqual((rc, lines), (0, ['1 min remaining']))
            rc, lines = run('park-override', 'bogus')
            self.assertEqual((rc, len(lines)), (2, 1))
            self.assertTrue(lines[0].startswith('usage:'), lines)
            self.assertEqual(run('park-override', 'off')[0], 0)
            self.assertEqual(park_override.active(), 0)

            result = {'refused': False, 'reason': '', 'unparked': ['a', 'b'], 'skipped': ['b', 'c'],
                      'restore': {'a': './hx park', 'b': './hx park --owner'}}
            with mock.patch.object(park_override, 'unpark_remote', return_value=result) as fake:
                rc, lines = run('unpark', '--remote', '--only', 'a')
                fake.assert_called_once_with(only='a')
                self.assertEqual((rc, lines), (0, [
                    'unparked: a', 'unparked: b',
                    'skipped: b (unparked, but not messaged: session busy or typing failed)',
                    'skipped: c (invalid session record or unpark failed)',
                    'restore a: ./hx park', 'restore b: ./hx park --owner']))
                fake.reset_mock()
                self.assertEqual(run('unpark', '--remote')[0], 0)
                fake.assert_called_once_with(only=None)
                fake.reset_mock()
                self.assertEqual(run('unpark', '--remote', '--only')[0], 2)
                with mock.patch.object(harness.subprocess, 'run', return_value=mock.Mock(returncode=4)) as plain:
                    self.assertEqual(run('unpark'), (4, []))
                plain.assert_called_once_with([sys.executable, harness.GUARD, 'unpark'])
                fake.assert_not_called()

    def test_spend_status_prints_week_notice(self):
        rc, out = _spend_status(return_value={'used': 85.0, 'line': 90, 'forecast': None, 'neon_share': 0.0})
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines().count(NOTICE_LINE), 1, out)
        self.assertEqual(out.count(NOTICE_LINE), 1, out)

    def test_spend_status_no_notice_when_none_or_raises(self):
        for kwargs in ({'return_value': None}, {'side_effect': Exception('boom')}):
            rc, out = _spend_status(**kwargs)
            self.assertEqual(rc, 0)
            self.assertNotIn(NOTICE_LINE, out)
            self.assertNotIn('GEMINI WEEK', out)

    def test_gemini_week_note_text_and_error(self):
        fake_guard = mock.MagicMock()
        with mock.patch.object(spend_guard, '_guard', return_value=fake_guard), \
                mock.patch.object(week_notice, 'notice', return_value={'used': 85.0, 'line': 90}), \
                mock.patch.object(week_notice, 'text', return_value=NOTICE_LINE):
            self.assertEqual(ctx_guard.gemini_week_note(), NOTICE_LINE)
        with mock.patch.object(spend_guard, '_guard', return_value=fake_guard), \
                mock.patch.object(week_notice, 'notice', side_effect=Exception('boom')), \
                mock.patch.object(week_notice, 'text', return_value=NOTICE_LINE):
            self.assertEqual(ctx_guard.gemini_week_note(), '')

    def test_install_owned_lists_modules(self):
        install = _load_install()
        for name in ('selftest.py', 'release.py', 'week_notice.py'):
            self.assertIn(name, install.OWNED)
        self.assertRegex(install.VERSION, r'^\d+\.\d+\.\d+$')


class ModelsPitchedTest(unittest.TestCase):
    """`hx models pitched ID` against a temp pin file; the real user-level pin file is never touched."""
    PINNED = 'gpt-7-zeta'

    def _run(self, args, seed=None):
        old_env, old_file = os.environ.get('HARNESS_MODEL_PINS_FILE'), route.PINS_FILE
        with tempfile.TemporaryDirectory(prefix='cli-wiring-pins-') as d:
            path = os.path.join(d, 'harness-model-pins.json')
            os.environ['HARNESS_MODEL_PINS_FILE'] = path
            route.PINS_FILE = path
            try:
                if seed is not None:
                    with open(path, 'w', encoding='utf-8') as fh:
                        json.dump(seed, fh)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = harness.cmd_models(args)
                pins = None
                if os.path.exists(path):
                    with open(path, encoding='utf-8') as fh:
                        pins = json.load(fh)
            finally:
                route.PINS_FILE = old_file
                if old_env is None:
                    os.environ.pop('HARNESS_MODEL_PINS_FILE', None)
                else:
                    os.environ['HARNESS_MODEL_PINS_FILE'] = old_env
        return rc, out.getvalue(), pins

    def test_models_pitched_writes_pin_file(self):
        rc, out, pins = self._run(['pitched', self.PINNED], seed={'new': {self.PINNED: '2026-12-01 09:30'}})
        self.assertEqual(rc, 0)
        self.assertRegex(pins['pitched'][self.PINNED], r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$')
        self.assertIn('pitched: %s (the NEW MODEL note stops)' % self.PINNED, out.splitlines())
        self.assertEqual(out.splitlines()[0], 'pitched: %s (the NEW MODEL note stops)' % self.PINNED)
        self.assertIn('./hx models skip %s' % self.PINNED, out.splitlines()[1])   # projects still wait
        self.assertEqual(pins['new'], {self.PINNED: '2026-12-01 09:30'})

    def test_models_pitched_unknown_id_warns_exit_0(self):
        rc, out, pins = self._run(['pitched', 'gpt-9-unknown'], seed={'new': {self.PINNED: '2026-12-01 09:30'}})
        self.assertEqual(rc, 0)
        self.assertRegex(pins['pitched']['gpt-9-unknown'], r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$')
        lines = out.splitlines()
        self.assertIn('pitched: gpt-9-unknown (the NEW MODEL note stops)', lines)
        warn = [ln for ln in lines if 'warning' in ln]
        self.assertEqual(len(warn), 1, out)
        self.assertIn('gpt-9-unknown', warn[0])

    def test_models_pitched_missing_id_usage_exit_2(self):
        rc, out, pins = self._run(['pitched'])
        self.assertEqual(rc, 2)
        self.assertIn('usage', out)
        self.assertIsNone(pins)
        self.assertNotIn('pitched:', out)


class GpuFeedTest(unittest.TestCase):
    def test_gpu_queue_feed_opens_beside_the_agent_feeds(self):
        self.assertEqual(harness.FEEDS[-1], 'queue')
        self.assertTrue(set(harness.ROLES) < set(harness.FEEDS))
        cmd = harness.watch_cmd('gpu')
        self.assertIn('gpu status', cmd)
        self.assertIn('sleep %d' % harness.GPU_FEED_SECONDS, cmd)
        self.assertNotIn('agent_watch', cmd)
        made = []

        def fake_tmux(*args, **_kwargs):
            made.append(args)
            return 0, 'main' if args[0] == 'list-windows' else '@1', ''
        with mock.patch.dict(os.environ, TMUX='x'), mock.patch.object(harness.session_api, 'raw', fake_tmux):
            self.assertEqual(harness.cmd_tabs(missing=True), 0)
        names = [a[a.index('-n') + 1] for a in made if a[0] == 'new-window']
        self.assertEqual(names, harness.FEEDS)
        self.assertIn(cmd, [a[-1] for a in made if a[0] == 'new-window'])


class _ChecksRan(Exception):
    """Raised by the mocked Check(): cmd_verify got past the CPU-slot gate into the real checks."""


class CpuQueueWiringTest(unittest.TestCase):
    """`hx cpu` dispatch, usage line, GPU feed CPU section and the full-verify CPU slot gate."""
    VARS = ('HX_CPU_SLOT', 'HARNESS_VERIFY_NO_CPU')

    def setUp(self):
        self._argv = list(sys.argv)
        self._env = {k: os.environ.get(k) for k in self.VARS}

    def tearDown(self):
        sys.argv[:] = self._argv
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _verify(self, argv, env):
        for k in self.VARS:
            os.environ.pop(k, None)
        os.environ.update(env)
        sys.argv[:] = argv
        with mock.patch.object(harness.subprocess, 'run', return_value=mock.Mock(returncode=3)) as run, \
                mock.patch.object(harness.subprocess, 'Popen') as popen, \
                mock.patch.object(harness, 'verify_imports') as imports, \
                mock.patch.object(harness, 'Check', side_effect=_ChecksRan):
            try:
                rc = harness.cmd_verify()
            except _ChecksRan:
                rc = 'checks'
        return rc, run, popen, imports

    def test_cpu_dispatches_to_cpu_lease_main(self):
        import cpu_lease
        sys.argv[:] = ['hx', 'cpu', 'status', '--json']
        with mock.patch.object(os, 'chdir'), mock.patch.object(cpu_lease, 'main', return_value=7) as fake:
            rc = harness.main()
        fake.assert_called_once_with(['status', '--json'])
        self.assertEqual(rc, 7)

    def test_usage_names_hx_cpu_run(self):
        self.assertIn('hx cpu run', harness.__doc__)
        lines = harness.__doc__.splitlines()
        gpu = [i for i, ln in enumerate(lines) if ln.strip().startswith('hx gpu run')]
        self.assertEqual(len(gpu), 1)
        self.assertEqual(lines[gpu[0] + 1].strip(), 'hx cpu run [--eta T] [--] cmd... | status [--json]  '
                         'machine-wide CPU/RAM admission queue for heavy jobs')

    def test_usage_names_eta_for_gpu_and_cpu(self):
        lines = [ln.strip() for ln in harness.__doc__.splitlines()]
        for prefix in ('hx gpu run', 'hx cpu run'):
            hits = [ln for ln in lines if ln.startswith(prefix)]
            self.assertEqual(len(hits), 1, prefix)
            self.assertIn('[--eta T]', hits[0])

    def test_gpu_feed_includes_cpu_status_and_feeds_unchanged(self):
        cmd = harness.watch_cmd('gpu')
        self.assertIn('cpu status', cmd)
        self.assertIn('gpu status', cmd)
        self.assertEqual(harness.FEEDS, ['explorer', 'worker', 'tester', 'planner', 'codex', 'queue'])
        self.assertEqual(harness.watch_cmd('gpu'), harness.watch_cmd('queue'))

    def test_verify_never_joins_the_cpu_queue(self):
        # Owner 2026-12-16: a full verify waited an hour behind long jobs holding both CPU slots.
        for argv, env in ((['hx', 'verify'], {}),
                          (['hx', 'verify'], {'HX_CPU_SLOT': 'held'}),
                          (['hx', 'verify', 'imports'], {}),
                          (['hx', 'verify', 'spend-watch'], {}),
                          (['hx', 'verify'], {'HARNESS_VERIFY_NO_CPU': '1'})):
            rc, run, popen, _ = self._verify(argv, env)
            self.assertNotEqual(rc, 3, (argv, env))
            run.assert_not_called()
            popen.assert_not_called()


class CallerCwdTest(unittest.TestCase):
    """bug 20261216-155948: './hx cpu run' ran the job in the project root, not the caller's cwd."""

    def test_cpu_and_gpu_run_use_caller_cwd_status_stays_at_root(self):
        import cpu_lease
        import gpu_lease
        seen = {}
        here = os.getcwd()
        with tempfile.TemporaryDirectory() as sub:
            sub = os.path.realpath(sub)
            try:
                for name, mod in (('cpu', cpu_lease), ('gpu', gpu_lease)):
                    for sub_cmd in ('run', 'status'):
                        os.chdir(sub)
                        with mock.patch.object(mod, 'main', lambda a, n=name: seen.__setitem__((n, a[0]), os.getcwd()) or 0), \
                                mock.patch.object(sys, 'argv', ['hx', name, sub_cmd, '--', 'true']):
                            harness.main()
            finally:
                os.chdir(here)
        root = os.path.realpath(harness.ROOT)
        self.assertEqual(seen[('cpu', 'run')], sub)
        self.assertEqual(seen[('gpu', 'run')], sub)
        self.assertEqual(os.path.realpath(seen[('cpu', 'status')]), root)
        self.assertEqual(os.path.realpath(seen[('gpu', 'status')]), root)


class ProposerCliTest(unittest.TestCase):
    """`hx proposer` against a temp ROOT; no daemon, Ollama or GPU job is started."""

    def _run(self, args, root):
        out = io.StringIO()
        with mock.patch.object(harness, 'ROOT', root), contextlib.redirect_stdout(out):
            rc = harness.cmd_proposer(args)
        return rc, out.getvalue()

    def test_proposer_wired(self):
        with mock.patch.object(sys, 'argv', ['hx', 'proposer', 'status']), \
                mock.patch.object(os, 'chdir'), \
                mock.patch.object(harness, 'cmd_proposer', return_value=5) as fake:
            rc = harness.main()
        fake.assert_called_once_with(['status'])
        self.assertEqual(rc, 5)
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['hx', 'help']), \
                mock.patch.object(os, 'chdir'), contextlib.redirect_stdout(out):
            rc = harness.main()
        self.assertEqual(rc, 0)
        self.assertIn('hx announce', out.getvalue())
        self.assertIn('hx proposer', out.getvalue())

    def test_proposer_done_requires_why(self):
        import proposer_inbox
        with tempfile.TemporaryDirectory(prefix='cli-wiring-proposer-') as d:
            proposer_inbox.add(d, {'id': 'X', 'title': 't', 'file': 'a.py', 'line': 3})
            for args in (['done', 'X'], ['done', 'X', '--why', ''], ['drop', 'X', '--why', '  ']):
                rc, out = self._run(args, d)
                self.assertEqual(rc, 2, (args, out))
                self.assertEqual(len(out.strip().splitlines()), 1, out)
            self.assertEqual([f['id'] for f in proposer_inbox.open(d)], ['X'])

    def test_proposer_done_drop_write_inbox_event(self):
        import proposer_inbox
        with tempfile.TemporaryDirectory(prefix='cli-wiring-proposer-') as d:
            proposer_inbox.add(d, {'id': 'A', 'title': 'first', 'file': 'a.py', 'line': 1})
            proposer_inbox.add(d, {'id': 'B', 'title': 'second', 'file': 'b.py', 'line': 2})
            rc, out = self._run(['done', 'A', '--why', 'fixed it'], d)
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(out.strip().splitlines()), 1, out)
            rc, out = self._run(['drop', 'B', '--why', 'not real'], d)
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(out.strip().splitlines()), 1, out)
            with open(proposer_inbox.path(d), encoding='utf-8') as fh:
                events = [json.loads(line) for line in fh if line.strip()]
            closes = [(e['ev'], e['id'], e['why']) for e in events if e['ev'] in ('done', 'drop')]
            self.assertEqual(closes, [('done', 'A', 'fixed it'), ('drop', 'B', 'not real')])
            self.assertEqual(proposer_inbox.open(d), [])
            rc, out = self._run(['done', 'A', '--why', 'again'], d)
            self.assertEqual(rc, 1)
            self.assertIn('no open finding A', out)


class ArchiveCliTest(unittest.TestCase):
    """owner 2026-12-16: ./hx archive is ./hx park --owner plus a move to the console's archived list."""

    def _run(self, park_rc, env):
        import announce
        sys.argv[:] = ['hx', 'archive', '--until', '2026-12-17 09:00']
        written = []
        with mock.patch.object(os, 'chdir'), mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(harness.subprocess, 'run', return_value=mock.Mock(returncode=park_rc)) as run, \
                mock.patch.object(harness, 'tmux', return_value='forge') as tm, \
                mock.patch.object(harness, 'register_freeze_waiter'), \
                mock.patch.object(announce, 'read_archived', return_value=['old']), \
                mock.patch.object(announce, 'write_archived', side_effect=written.append):
            rc = harness.main()
        return rc, run.call_args[0][0], written, tm

    def test_archive_runs_an_owner_park_then_archives_the_tmux_session(self):
        rc, argv, written, tm = self._run(0, {'TMUX': '/tmp/t', 'TMUX_PANE': '%9'})
        self.assertEqual(rc, 0)
        self.assertEqual(argv[-5:], ['compact', '--park', '--owner', '--until', '2026-12-17 09:00'])
        self.assertEqual(written, [['old', 'forge']])
        tm.assert_called_once_with('display-message', '-p', '-t', '%9', '#{session_name}')

    def test_a_refused_park_archives_nothing(self):
        rc, _argv, written, _tm = self._run(1, {'TMUX': '/tmp/t', 'TMUX_PANE': '%9'})
        self.assertEqual((rc, written), (1, []))


if __name__ == '__main__':
    unittest.main()
