import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import perm_popup_ask  # noqa: E402


class R:
    def __init__(self, returncode=0, stdout=''):
        self.returncode = returncode
        self.stdout = stdout


class FakeRun:
    def __init__(self, wsl=None, ps=None, exc=None):
        self.wsl = wsl if wsl is not None else R(0, 'C:\\x\\perm_popup.ps1\n')
        self.ps = ps if ps is not None else R(0, 'once\n')
        self.exc = exc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.exc is not None:
            raise self.exc
        if argv[0] == 'wslpath':
            return self.wsl
        return self.ps

    def ps_calls(self):
        return [c for c in self.calls if c[0][0] == 'powershell.exe']


def which_ok(name):
    return '/mnt/c/powershell.exe'


class AskTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(perm_popup_ask.perm_console, 'ask', return_value=(False, None))
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, run, which=which_ok, **kw):
        return perm_popup_ask.ask('Bash', 'ls -la', 'Bash(ls:*)', True,
                                  run=run, which=which, **kw)

    def test_remaining_budget(self):
        run = FakeRun()
        with mock.patch.object(perm_popup_ask.time, 'monotonic', side_effect=[100, 102, 104]):
            self.assertEqual(self.ask(run, timeout=7), 'once')
        data = json.loads(base64.b64decode(run.ps_calls()[0][0][-1]))
        self.assertEqual(data['timeout'], 3)

    def test_no_powershell(self):
        run = FakeRun()
        self.assertIsNone(self.ask(run, which=lambda n: None))
        self.assertEqual(len(run.calls), 0)

    def test_wslpath_fails(self):
        run = FakeRun(wsl=R(1, 'C:\\x\\perm_popup.ps1\n'))
        self.assertIsNone(self.ask(run))
        self.assertEqual(run.ps_calls(), [])

    def test_wslpath_empty(self):
        run = FakeRun(wsl=R(0, '  \n'))
        self.assertIsNone(self.ask(run))
        self.assertEqual(run.ps_calls(), [])

    def test_answers(self):
        for out, expected in (('forever\r\n', 'forever'), ('once', 'once'),
                              ('deny', 'deny'), ('', None), ('maybe', None)):
            with self.subTest(out=out):
                self.assertEqual(self.ask(FakeRun(ps=R(0, out))), expected)

    def test_nonzero_exit(self):
        self.assertIsNone(self.ask(FakeRun(ps=R(1, 'deny'))))

    def test_timeout_expired(self):
        run = FakeRun(exc=subprocess.TimeoutExpired(cmd='powershell.exe', timeout=1))
        self.assertIsNone(self.ask(run))

    def test_oserror(self):
        self.assertIsNone(self.ask(FakeRun(exc=OSError('boom'))))

    def test_argv_and_timeouts(self):
        run = FakeRun(wsl=R(0, 'C:\\x\\perm_popup.ps1\n'), ps=R(0, 'once\n'))
        res = perm_popup_ask.ask('Bash', 'ls -la', 'Bash(ls:*)', True, timeout=7,
                                 run=run, which=which_ok)
        self.assertEqual(res, 'once')
        wsl_argv, wsl_kw = run.calls[0]
        self.assertEqual(wsl_argv, ['wslpath', '-w', perm_popup_ask.PS1])
        self.assertEqual(wsl_kw.get('timeout'), 10)
        ps_argv, ps_kw = run.ps_calls()[0]
        self.assertIn('-STA', ps_argv)
        self.assertEqual(ps_argv[ps_argv.index('-File') + 1], 'C:\\x\\perm_popup.ps1')
        expected = perm_popup_ask.encode_payload('Bash', 'ls -la', 'Bash(ls:*)', True, 7)
        self.assertEqual(ps_argv[ps_argv.index('-Payload') + 1], expected)
        self.assertEqual(ps_kw.get('timeout'), 37)

    def test_no_stdout(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.ask(FakeRun())
            perm_popup_ask.encode_payload('t', 'd', 'l', True, 5)
            self.ask(FakeRun(), which=lambda n: None)
        self.assertEqual(buf.getvalue(), '')


class ModuleTests(unittest.TestCase):
    def test_default_timeout(self):
        self.assertEqual(perm_popup_ask.DEFAULT_TIMEOUT, 540)

    def test_encode_roundtrip(self):
        detail = 'h\u00e9llo \u2713 \u65e5\u672c'
        s = perm_popup_ask.encode_payload('Write', detail, 'Write(x)', False, 12)
        self.assertIsInstance(s, str)
        s.encode('ascii')
        self.assertEqual(
            json.loads(base64.b64decode(s).decode('utf-8')),
            {'tool': 'Write', 'detail': detail, 'label': 'Write(x)',
             'forever_ok': False, 'timeout': 12})

    def test_ps1_contents(self):
        self.assertTrue(os.path.isfile(perm_popup_ask.PS1))
        with open(perm_popup_ask.PS1, encoding='utf-8') as f:
            text = f.read()
        for needle in ('TopMost', 'Approve forever', 'Approve once',
                       "Don't approve", 'CancelButton'):
            self.assertIn(needle, text)
        self.assertNotIn('AcceptButton', text)


if __name__ == '__main__':
    unittest.main()
