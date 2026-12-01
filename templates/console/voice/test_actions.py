"""Tests for actions.py: no real claude binary, spawn is injected."""
import json, os, subprocess, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import actions


class FakeProc:
    def __init__(self, out='', rc=0, hang=False):
        self.out, self.rc, self.hang, self.killed = out, rc, hang, False
    def communicate(self, timeout=None):
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired('claude', timeout)
        return self.out, ''
    def kill(self):
        self.killed = True
    @property
    def returncode(self):
        return self.rc


def stream(*texts):
    lines = [json.dumps({'type': 'system', 'subtype': 'init'})]
    for t in texts:
        lines.append(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': t}]}}))
    lines.append(json.dumps({'type': 'result', 'result': texts[-1] if texts else ''}))
    return '\n'.join(lines) + '\n'


class Esc(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.counter = os.path.join(self.tmp, 'c.json')
        self.calls = []
        self.proc = FakeProc(stream('thinking', 'All green, Sir.'))
        self.day = ['2026-11-20']
        def spawn(argv, cwd):
            self.calls.append((argv, cwd))
            return self.proc
        self.esc = actions.Escalator(spawn=spawn, counter_path=self.counter,
                                     today=lambda: self.day[0], persona='PERSONA')

    def test_argv_read_only_and_cwd(self):
        r = self.esc.ask('how are tests', '/proj')
        argv, cwd = self.calls[0]
        self.assertEqual(cwd, '/proj')
        self.assertEqual(argv[0], 'claude')
        self.assertEqual(argv[argv.index('-p') + 1], 'how are tests')
        self.assertEqual(argv[argv.index('--allowedTools') + 1], 'Read,Grep,Glob')
        dis = argv[argv.index('--disallowedTools') + 1]
        for t in ('Edit', 'Write', 'Bash', 'NotebookEdit'):
            self.assertIn(t, dis.split(','))
            self.assertNotIn(t, argv[argv.index('--allowedTools') + 1].split(','))
        self.assertEqual(argv[argv.index('--output-format') + 1], 'stream-json')
        self.assertIn('--verbose', argv)
        self.assertEqual(argv[argv.index('--model') + 1], 'sonnet')
        self.assertEqual(argv[argv.index('--append-system-prompt') + 1], 'PERSONA')
        self.assertEqual(r, 'All green, Sir.')

    def test_parse_without_result_line(self):
        out = stream('a', 'b').rsplit('\n', 2)[0] + '\nnot json\n'
        self.proc.out = out
        self.assertEqual(self.esc.ask('q', '/p'), 'a b')

    def test_timeout_kills(self):
        self.proc.hang = True
        r = self.esc.ask('q', '/p')
        self.assertTrue(self.proc.killed)
        self.assertIn('Sir', r)

    def test_cancel_kills_running_claude(self):
        import threading
        self.proc.hang = True
        ev = threading.Event()
        ev.set()
        r = self.esc.ask('q', '/p', cancel=ev)
        self.assertTrue(self.proc.killed)
        self.assertIsNone(r)

    def test_spend_tripped_never_spawns(self):
        r = self.esc.ask('q', '/p', spend_tripped=True)
        self.assertEqual(self.calls, [])
        self.assertIn('Sir', r)
        self.assertEqual(self.esc.count(), 0)

    def test_nonzero_exit_no_output(self):
        self.proc.out, self.proc.rc = '', 1
        self.assertIn('Sir', self.esc.ask('q', '/p'))

    def test_counter_per_day(self):
        self.esc.ask('q', '/p'); self.esc.ask('q', '/p')
        self.assertEqual(self.esc.count(), 2)
        self.day[0] = '2026-11-21'
        self.assertEqual(self.esc.count(), 0)
        self.esc.ask('q', '/p')
        self.assertEqual(self.esc.count(), 1)
        self.assertEqual(json.load(open(self.counter))['date'], '2026-11-21')


class Tell(unittest.TestCase):
    names = ['session', 'session-two', 'console']
    def test_basic(self):
        self.assertEqual(actions.parse_tell('tell session to run the tests', self.names),
                         ('session', 'run the tests'))
    def test_fuzzy(self):
        self.assertEqual(actions.parse_tell('Jarvis, tell sessions to run the tests.', self.names),
                         ('session', 'run the tests'))
        # owner 2026-11-20: STT adds a full stop; 'echo hello.' was typed into the shell
        self.assertEqual(actions.parse_tell('tell session to echo hello.', self.names),
                         ('session', 'echo hello'))
        self.assertEqual(actions.parse_tell('tell session to ls ...', self.names), ('session', 'ls ...'))
        self.assertEqual(actions.parse_tell('tell session two to build', self.names), ('session-two', 'build'))
    def test_unknown_and_nonmatch(self):
        self.assertIsNone(actions.parse_tell('tell banana to run the tests', self.names))
        self.assertIsNone(actions.parse_tell('what is the status', self.names))
        self.assertIsNone(actions.parse_tell('tell session', self.names))
        self.assertIsNone(actions.parse_tell('tell session to', self.names))
        self.assertIsNone(actions.parse_tell('tell session to run', []))


class YesNo(unittest.TestCase):
    def test_yes(self):
        for s in ('yes', 'Yes please', 'yeah', 'Yes, Sir.', 'go ahead', 'do it', 'confirm'):
            self.assertTrue(actions.is_yes(s), s)
    def test_not_yes(self):
        for s in ('yes but wait', 'no', '', 'yesterday', 'maybe', 'yes no'):
            self.assertFalse(actions.is_yes(s), s)
    def test_no(self):
        for s in ('no', 'No.', 'cancel', 'never mind', 'nope'):
            self.assertTrue(actions.is_no(s), s)
        for s in ('yes', '', 'no but yes'):
            self.assertFalse(actions.is_no(s), s)


class Conf(unittest.TestCase):
    def setUp(self):
        self.t = [100.0]
        self.c = actions.Confirmation(clock=lambda: self.t[0])
    def test_none_pending(self):
        self.assertEqual(self.c.resolve('yes'), ('none', None))
    def test_yes(self):
        self.c.set('hg', 'run tests')
        self.assertTrue(self.c.pending())
        self.assertEqual(self.c.resolve('yes please'), ('yes', ('hg', 'run tests')))
        self.assertFalse(self.c.pending())
    def test_other_cancels(self):
        self.c.set('hg', 'x')
        self.assertEqual(self.c.resolve('yes but wait')[0], 'cancel')
        self.assertFalse(self.c.pending())
        self.c.set('hg', 'x')
        self.assertEqual(self.c.resolve('no')[0], 'cancel')
    def test_expiry(self):
        self.c.set('hg', 'x')
        self.t[0] += 29.9
        self.assertTrue(self.c.pending())
        self.t[0] += 0.2
        self.assertFalse(self.c.pending())
        self.assertEqual(self.c.resolve('yes'), ('expired', None))
        self.assertEqual(self.c.resolve('yes'), ('none', None))


class Imports(unittest.TestCase):
    def test_stdlib_only(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'actions.py')).read()
        for bad in ('import requests', 'import torch', 'import numpy'):
            self.assertNotIn(bad, src)


if __name__ == '__main__':
    r = unittest.main(exit=False, verbosity=0).result
    ok = r.wasSuccessful()
    print('actions self-test: PASS' if ok else 'actions self-test: FAIL')
    sys.exit(0 if ok else 1)
