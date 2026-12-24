from contextlib import contextmanager
import fcntl
import importlib.util
import io
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2] if len(Path(__file__).resolve().parents) > 2 else HERE

def _find_session_send():
    for p in (HERE / 'session_send.py', ROOT / 'templates/console/session_send.py'):
        if p.is_file():
            return p
    raise FileNotFoundError('session_send.py not found')

def _load_aug():
    for p in (HERE / 'aug_input.py', ROOT / 'templates/console/aug_input.py',
              Path('/srv/example-project/.claude/harness/console/aug_input.py')):
        if p.is_file():
            spec = importlib.util.spec_from_file_location('aug_input_for_send', p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    # Minimal faithful stand-in when running on a machine without the installed harness.
    class TmuxSendError(Exception):
        def __init__(self, cause, pasted):
            super().__init__(str(cause))
            self.pasted = pasted
            self.reason = 'permission' if isinstance(cause, PermissionError) else 'tmux'

    class InputLease:
        def __init__(self, state_dir):
            self.state_dir = Path(state_dir)
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.path = self.state_dir / 'input_lease.json'
            self._writer = threading.local()
            self.last_console_write = 0.0

        @contextmanager
        def writing(self, who, timeout=10.0):
            if getattr(self._writer, 'active', False):
                yield
                return
            with (self.state_dir / 'input_lease.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._writer.active = True
                try:
                    yield
                finally:
                    self._writer.active = False
                    fcntl.flock(lock, fcntl.LOCK_UN)

        def get(self):
            empty = dict(owner=None, session='', generation='', since=0.0)
            try:
                data = json.loads(self.path.read_text())
                return {k: data[k] for k in empty}
            except Exception:
                return empty

        def _write(self, owner, session, generation):
            state = dict(owner=owner, session=session, generation=generation, since=time.time())
            self.path.write_text(json.dumps(state))
            return state

        def take(self, owner, session, generation):
            with self.writing('lease'):
                return self._write(owner, session, generation)

    def send_text(pane, text, run=subprocess.run):
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        text = ''.join(c for c in text if c in '\n\t' or (ord(c) >= 32 and ord(c) != 127))
        pasted = False
        try:
            run(['tmux', 'load-buffer', '-b', 'hxaug', '-'], input=text, text=True, check=True)
            run(['tmux', 'paste-buffer', '-p', '-d', '-b', 'hxaug', '-t', pane], check=True)
            pasted = True
            run(['tmux', 'send-keys', '-t', pane, 'Enter'], check=True)
        except (subprocess.CalledProcessError, OSError) as exc:
            raise TmuxSendError(exc, pasted) from exc

    return SimpleNamespace(InputLease=InputLease, TmuxSendError=TmuxSendError, send_text=send_text, time=time)

spec = importlib.util.spec_from_file_location('session_send', _find_session_send())
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)
aug = _load_aug()

IDLE = 'some output\n\u276f \n  bypass permissions on\n'
BUSY = 'Thinking... (esc to interrupt)\n'


class FakeTmux:
    def __init__(self, screen=IDLE, command='claude', sessions=('hg',), fail_00=False, fail_cmd=None):
        self.screen, self.command, self.sessions = screen, command, set(sessions)
        self.fail_00, self.fail_cmd, self.calls = fail_00, fail_cmd, []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw.get('input')))
        args = argv[1:]
        if self.fail_cmd and args[0] == self.fail_cmd:
            raise subprocess.CalledProcessError(1, argv, stderr=b'tmux boom')
        out, rc = b'', 0
        if args[0] == 'has-session':
            rc = 0 if args[-1].lstrip('=') in self.sessions else 1
        elif args[0] == 'display-message':
            fmt = args[-1]
            target = args[args.index('-t') + 1] if '-t' in args else ''
            if self.fail_00 and target.endswith(':0.0'):
                rc = 1
            else:
                out = ('%7 ' + self.command if 'pane_id' in fmt else ('$1' if 'session_id' in fmt else 'hg')).encode()
        elif args[0] == 'list-panes':
            out = ('%9 ' + self.command + '\n').encode()
        elif args[0] == 'capture-pane':
            out = self.screen.encode()
        elif args[0] == 'list-sessions':
            out = b'$1 hg /srv/example-project\n$2 \'my proj\' /tmp\n'
        return SimpleNamespace(returncode=rc, stdout=out, stderr=b'' if rc == 0 else b"can't find session")

    def sent(self):
        return [c for c in self.calls if c[0][1] in ('load-buffer', 'paste-buffer', 'send-keys')]


class SessionSendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hdir = self.tmp.name
        aug.time = SimpleNamespace(sleep=lambda _s: None, monotonic=time.monotonic, time=time.time)

    def test_classify(self):
        self.assertEqual(s.classify('claude', IDLE), 'ready')
        self.assertEqual(s.classify('node', BUSY), 'busy')
        self.assertEqual(s.classify('claude', 'Do you want to proceed?\n\u276f \n'), 'blocked')
        self.assertEqual(s.classify('bash', IDLE), 'not_claude')

    def test_session_name_validation(self):
        for bad in ('', '-x', 'a:b', 'a.b', '=hg', '%1', 'a\nb', 'x' * 200):
            self.assertFalse(s.valid_session_name(bad), bad)
        for good in ('hg', 'example-sim-platform', 'ExampleSim', 'my proj', 'exampleharness'):
            self.assertTrue(s.valid_session_name(good), good)

    def test_dry_run_sends_nothing(self):
        fake = FakeTmux()
        r = s.send('hg', 'hello', harness_dir=self.hdir, dry_run=True, run=fake, aug=aug)
        self.assertTrue(r['ok'] and r['dry_run'])
        self.assertEqual(r['pane'], '%7')
        self.assertEqual(fake.sent(), [])
        self.assertFalse((Path(self.hdir) / 'state/aug_input').exists())

    def test_send_pastes_then_enter_to_claude_pane(self):
        fake = FakeTmux()
        r = s.send('hg', 'fix the\r\nbug\x1b[31m', harness_dir=self.hdir, run=fake, aug=aug)
        self.assertTrue(r['ok'])
        sent = fake.sent()
        self.assertEqual(sent[0], (['tmux', 'load-buffer', '-b', 'hxaug', '-'], b'fix the\nbug[31m'))
        self.assertEqual(sent[1][0], ['tmux', 'paste-buffer', '-p', '-d', '-b', 'hxaug', '-t', '%7'])
        self.assertEqual(sent[2][0], ['tmux', 'send-keys', '-t', '%7', 'Enter'])

    def test_fallback_to_list_panes_when_00_missing(self):
        fake = FakeTmux(fail_00=True)
        r = s.send('hg', 'hello', harness_dir=self.hdir, dry_run=True, run=fake, aug=aug)
        self.assertEqual(r['pane'], '%9')

    def test_busy_refused_unless_forced(self):
        fake = FakeTmux(screen=BUSY)
        with self.assertRaises(s.SendError) as cm:
            s.send('hg', 'x', harness_dir=self.hdir, run=fake, aug=aug)
        self.assertEqual(cm.exception.reason, 'busy')
        self.assertEqual(fake.sent(), [])
        self.assertTrue(s.send('hg', 'x', harness_dir=self.hdir, force=True, run=fake, aug=aug)['ok'])

    def test_wait_until_ready(self):
        fake = FakeTmux(screen=BUSY)
        ticks = iter(range(100))
        def sleep(_):
            fake.screen = IDLE
        r = s.send('hg', 'x', harness_dir=self.hdir, wait=5, run=fake, aug=aug,
                   clock=lambda: next(ticks) * 0.1, sleep=sleep)
        self.assertEqual(r['state'], 'ready')

    def test_unknown_session_and_empty_and_oversize(self):
        fake = FakeTmux()
        for name, text, reason in (('nope', 'x', 'session'), ('hg', '  \n', 'empty'),
                                   ('hg', 'x' * (s.MAX_MESSAGE + 1), 'size')):
            with self.assertRaises(s.SendError) as cm:
                s.send(name, text, harness_dir=self.hdir, run=fake, aug=aug)
            self.assertEqual(cm.exception.reason, reason)
        self.assertEqual(fake.sent(), [])

    def test_lease_relabelled_only_for_same_session(self):
        lease = aug.InputLease(Path(self.hdir) / 'state/aug_input')
        lease.take('composer', 'other', '3')
        s.send('hg', 'x', harness_dir=self.hdir, run=FakeTmux(), aug=aug)
        self.assertEqual(lease.get()['owner'], 'composer')
        lease.take('composer', 'hg', '3')
        s.send('hg', 'x', harness_dir=self.hdir, run=FakeTmux(), aug=aug)
        self.assertEqual((lease.get()['owner'], lease.get()['generation']), ('helper', '3'))

    def test_recent_terminal_typing_blocks(self):
        aug.InputLease(Path(self.hdir) / 'state/aug_input').take('terminal', 'hg', '1')
        fake = FakeTmux()
        with self.assertRaises(s.SendError) as cm:
            s.send('hg', 'x', harness_dir=self.hdir, run=fake, aug=aug)
        self.assertEqual(cm.exception.reason, 'owner')
        self.assertEqual(fake.sent(), [])


    def test_session_id_lease_blocks_and_relabels(self):
        lease = aug.InputLease(Path(self.hdir) / 'state/aug_input')
        lease.take('terminal', '$1', '2')
        fake = FakeTmux()
        with self.assertRaises(s.SendError) as cm:
            s.send('hg', 'x', harness_dir=self.hdir, run=fake, aug=aug)
        self.assertEqual(cm.exception.reason, 'owner')
        self.assertEqual(fake.sent(), [])

        lease.take('composer', '$1', '2')
        s.send('hg', 'x', harness_dir=self.hdir, run=fake, aug=aug)
        self.assertEqual((lease.get()['owner'], lease.get()['session'], lease.get()['generation']),
                         ('helper', '$1', '2'))

    def test_pane_must_belong_to_session(self):
        fake = FakeTmux()
        with self.assertRaises(s.SendError):
            s.send('hg', 'x', pane='bad', harness_dir=self.hdir, run=fake, aug=aug)
        fake.sessions.add('other')
        with self.assertRaises(s.SendError) as cm:
            s.send('other', 'x', pane='%7', harness_dir=self.hdir, run=fake, aug=aug)
        self.assertEqual(cm.exception.reason, 'pane')

    def test_paste_error_reports_pasted_status(self):
        fake = FakeTmux(fail_cmd='send-keys')
        with self.assertRaises(s.SendError) as cm:
            s.send('hg', 'x', harness_dir=self.hdir, run=fake, aug=aug)
        self.assertEqual(cm.exception.reason, 'tmux')
        self.assertIn('pasted=True', str(cm.exception))

    def test_list_sessions(self):
        rows = s.list_sessions(run=FakeTmux())
        self.assertEqual([r['name'] for r in rows], ['hg', 'my proj'])
        self.assertEqual(rows[0]['state'], 'ready')

    def test_tmux_default_goes_through_session_api(self):
        result = SimpleNamespace(returncode=0, stdout=b'test output\n')
        with mock.patch.object(s.subprocess, 'run', side_effect=AssertionError('unexpected process launch')):
            with mock.patch.object(s._session_api(), 'raw_bytes', return_value=result) as raw_bytes:
                self.assertEqual(s.tmux('display-message', '-p', 'test output'), 'test output\n')
        raw_bytes.assert_called_once_with('display-message', '-p', 'test output', run=None)

    def test_cli_json_and_stdin(self):
        fake = FakeTmux()
        with mock.patch.object(s.subprocess, 'run', fake):
            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                rc = s.main(['list', '--json'])
            self.assertEqual(rc, 0)
            self.assertEqual([r['name'] for r in json.loads(buf.getvalue())['sessions']], ['hg', 'my proj'])

            buf = io.StringIO()
            with mock.patch('sys.stdin', io.StringIO('ping from stdin')), mock.patch('sys.stdout', buf):
                rc = s.main(['send', '--harness-dir', self.hdir, '--dry-run', '--json', '--', 'hg', '-'])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertTrue(data['ok'] and data['dry_run'] and data['bytes'] == 15)


if __name__ == '__main__':
    unittest.main()
