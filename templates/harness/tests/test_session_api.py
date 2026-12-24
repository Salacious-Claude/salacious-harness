"""Exercise the session API with a fake tmux runner."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import session_api


class FakeRun:
    def __init__(self, stdout='', returncode=0, error=None):
        self.result = SimpleNamespace(returncode=returncode, stdout=stdout)
        self.error = error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error is not None:
            raise self.error
        return self.result

    @property
    def argv(self):
        return [argv for argv, _ in self.calls]


class SessionApiTests(unittest.TestCase):
    def test_tmux_returns_stdout_and_maps_errors(self):
        run = FakeRun(stdout=b'output\n')
        self.assertEqual(session_api._tmux('load-buffer', '-', run=run, input='text'), 'output\n')
        self.assertEqual(run.argv, [['tmux', 'load-buffer', '-']])
        self.assertEqual(run.calls[0][1]['timeout'], 5)
        self.assertEqual(run.calls[0][1]['input'], 'text')

        with self.assertRaises(session_api.SessionError):
            session_api._tmux('has-session', run=FakeRun(returncode=1))
        with self.assertRaises(session_api.SessionError):
            session_api._tmux('has-session', run=FakeRun(error=OSError('tmux unavailable')))

    def test_send_type_strips_control_chars_and_submits(self):
        run = FakeRun()
        session_api.send('%1', 'a\x00b\x1bc\r\nd\te\x7f\x9b', run=run)
        self.assertEqual(run.argv, [
            ['tmux', 'send-keys', '-t', '%1', '-l', 'abcde'],
            ['tmux', 'send-keys', '-t', '%1', 'Enter'],
        ])

        run = FakeRun()
        session_api.send('%1', '/clear\n', submit=False, run=run)
        self.assertEqual(run.argv, [['tmux', 'send-keys', '-t', '%1', '-l', '/clear']])

    def test_send_type_unchecked_passes_verbatim_text_and_submits_after_nonzero_exit(self):
        run = FakeRun(returncode=1)
        text = 'first\nsecond\tpart;'
        options = {'check': False, 'timeout': 10}
        self.assertIsNone(session_api.send('%1', text, how='type', run=run, unchecked_timeout=10))
        self.assertEqual(run.calls, [
            (['tmux', 'send-keys', '-t', '%1', '-l', text], options),
            (['tmux', 'send-keys', '-t', '%1', 'Enter'], options),
        ])

        run.calls.clear()
        self.assertIsNone(session_api.send('%1', text, submit=False, run=run, unchecked_timeout=10))
        self.assertEqual(run.calls, [(['tmux', 'send-keys', '-t', '%1', '-l', text], options)])

    def test_send_paste_uses_buffer(self):
        run = FakeRun()
        session_api.send('%2', 'one\ntwo', how='paste', run=run)
        load, paste, enter = run.argv
        buffer = load[3]
        self.assertEqual(load, ['tmux', 'load-buffer', '-b', buffer, '-'])
        self.assertEqual(run.calls[0][1]['input'], 'one\ntwo')
        self.assertEqual(paste, ['tmux', 'paste-buffer', '-p', '-d', '-b', buffer, '-t', '%2'])
        self.assertEqual(enter, ['tmux', 'send-keys', '-t', '%2', 'Enter'])

        run = FakeRun()
        session_api.send('%2', 'one', submit=False, how='paste', run=run)
        self.assertEqual(run.argv, [load, paste])

    def test_keys_capture_and_panes_argv(self):
        run = FakeRun()
        session_api.keys('%3', 'Escape', 'C-c', run=run)
        self.assertEqual(run.argv, [['tmux', 'send-keys', '-t', '%3', 'Escape', 'C-c']])

        run = FakeRun(stdout='screen\n')
        self.assertEqual(session_api.capture('%3', run=run), 'screen\n')
        self.assertEqual(run.argv, [['tmux', 'capture-pane', '-p', '-t', '%3', '-S', '-35']])

        run = FakeRun(stdout='%3 work:claude\n%4 my session:node\n')
        self.assertEqual(session_api.panes(run=run), [
            {'pane': '%3', 'session': 'work', 'command': 'claude'},
            {'pane': '%4', 'session': 'my session', 'command': 'node'},
        ])
        self.assertEqual(run.argv, [[
            'tmux', 'list-panes', '-a', '-F', '#{pane_id} #{session_name}:#{pane_current_command}',
        ]])

    def test_display_builds_argv_with_and_without_pane(self):
        fmt = '#{pane_id}'
        run = FakeRun(stdout=b'%3\n')
        self.assertEqual(session_api.display('%3', fmt, run=run), '%3\n')
        self.assertEqual(session_api.display(None, fmt, run=run), '%3\n')
        self.assertEqual(run.argv, [
            ['tmux', 'display', '-p', '-t', '%3', fmt],
            ['tmux', 'display', '-p', fmt],
        ])
        with self.assertRaises(session_api.SessionError):
            session_api.display('%3', fmt, run=FakeRun(returncode=1))

    def test_set_option_sets_and_unsets(self):
        run = FakeRun(stdout=b'\n')
        self.assertEqual(session_api.set_option('%3', '@flag', 'value', run=run), '\n')
        self.assertEqual(session_api.set_option('%3', '@flag', '', run=run), '\n')
        self.assertEqual(session_api.set_option('%3', '@flag', run=run), '\n')
        self.assertEqual(run.argv, [
            ['tmux', 'set-option', '-p', '-t', '%3', '@flag', 'value'],
            ['tmux', 'set-option', '-p', '-t', '%3', '@flag', ''],
            ['tmux', 'set-option', '-p', '-t', '%3', '-u', '@flag'],
        ])
        with self.assertRaises(session_api.SessionError):
            session_api.set_option('%3', '@flag', run=FakeRun(returncode=1))

    def test_notify_uses_display_message_duration(self):
        run = FakeRun(stdout=b'\n')
        self.assertEqual(session_api.notify('%3', 'message text', run=run), '\n')
        self.assertEqual(session_api.notify('%3', 'message text', ms=250, run=run), '\n')
        self.assertEqual(run.argv, [
            ['tmux', 'display-message', '-d', '15000', '-t', '%3', 'message text'],
            ['tmux', 'display-message', '-d', '250', '-t', '%3', 'message text'],
        ])
        with self.assertRaises(session_api.SessionError):
            session_api.notify('%3', 'message text', run=FakeRun(returncode=1))

    def test_list_panes_all_sessions_format(self):
        fmt = '#{pane_id}\t#{pane_current_path}'
        run = FakeRun(stdout=b'%3\t/tmp\n')
        self.assertEqual(session_api.list_panes(fmt, run=run), '%3\t/tmp\n')
        self.assertEqual(session_api.list_panes(fmt, all_sessions=False, run=run), '%3\t/tmp\n')
        self.assertEqual(run.argv, [
            ['tmux', 'list-panes', '-a', '-F', fmt],
            ['tmux', 'list-panes', '-F', fmt],
        ])
        with self.assertRaises(session_api.SessionError):
            session_api.list_panes(fmt, run=FakeRun(returncode=1))

    def test_list_panes_uses_requested_timeout_and_locale_encoding(self):
        fmt = '#{session_name}\t#{pane_id}\t#{pane_current_path}'
        stdout = 'work\t%3\t/tmp\n'
        run = FakeRun(stdout=stdout)
        self.assertEqual(session_api.list_panes(fmt, run=run, timeout=10, encoding=None), stdout)
        self.assertEqual(run.calls, [
            (['tmux', 'list-panes', '-a', '-F', fmt],
             dict(input=None, capture_output=True, text=True, encoding=None, errors=None, timeout=10)),
        ])

    def test_capture_join_escapes_and_no_lines(self):
        run = FakeRun(stdout=b'\x1b[1mscreen\n')
        self.assertEqual(session_api.capture('%3', lines=None, join=True, run=run), '\x1b[1mscreen\n')
        self.assertEqual(session_api.capture('%3', lines=None, escapes=True, run=run), '\x1b[1mscreen\n')
        self.assertEqual(session_api.capture('%3', 10, run, join=True, escapes=True), '\x1b[1mscreen\n')
        self.assertEqual(run.argv, [
            ['tmux', 'capture-pane', '-p', '-J', '-t', '%3'],
            ['tmux', 'capture-pane', '-p', '-e', '-t', '%3'],
            ['tmux', 'capture-pane', '-p', '-J', '-e', '-t', '%3', '-S', '-10'],
        ])
        with self.assertRaises(session_api.SessionError):
            session_api.capture('%3', lines=None, join=True, escapes=True, run=FakeRun(returncode=1))

    def test_idle_true_false_and_half_typed_after_empty_prompt(self):
        self.assertIs(session_api.idle('%3', run=FakeRun(stdout='done\n❯  \n')), True)
        self.assertIs(session_api.idle('%3', run=FakeRun(stdout='│ ❯ │\n')), True)
        self.assertIs(session_api.idle('%3', run=FakeRun(stdout='Do you want to proceed?\n❯\n')), False)
        self.assertIs(session_api.idle('%3', run=FakeRun(stdout='❯\ndone\n❯ half typed\n')), False)
        self.assertIs(session_api.idle('%3', run=FakeRun(stdout='❯\ndone\n❯half typed\n')), False)
        self.assertIs(session_api.idle('%3', run=FakeRun(stdout='done\n')), False)

    def test_raw_returns_returncode_stdout_stderr(self):
        run = FakeRun(stdout='out\n')
        run.result.stderr = 'warn\n'
        self.assertEqual(session_api.raw('list-panes', '-a', run=run), (0, 'out\n', 'warn\n'))
        self.assertEqual(session_api.raw('list-panes', run=run, timeout=3), (0, 'out\n', 'warn\n'))
        self.assertEqual(run.argv, [['tmux', 'list-panes', '-a'], ['tmux', 'list-panes']])
        self.assertEqual([kwargs['timeout'] for _, kwargs in run.calls], [20, 3])
        with mock.patch.object(session_api.subprocess, 'run', run):
            self.assertEqual(session_api.raw('kill-server'), (0, 'out\n', 'warn\n'))
        self.assertEqual(run.argv[-1], ['tmux', 'kill-server'])

    def test_raw_nonzero_does_not_raise(self):
        run = FakeRun(returncode=1)
        run.result.stderr = 'no such session\n'
        self.assertEqual(session_api.raw('has-session', run=run), (1, '', 'no such session\n'))

    def test_raw_oserror_returns_127(self):
        run = FakeRun(error=OSError('tmux unavailable'))
        self.assertEqual(session_api.raw('has-session', run=run), (127, '', 'tmux unavailable'))

    def test_raw_bytes_returns_bytes_stdout(self):
        run = FakeRun(stdout=b'out\xff\n', returncode=1)
        run.result.stderr = b'warn\xff\n'
        result = session_api.raw_bytes('capture-pane', '-p', run=run)
        self.assertIs(result, run.result)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b'out\xff\n', b'warn\xff\n'))
        # Exact kwargs: no text, encoding, errors or check, so the pipes stay bytes.
        pipe = session_api.subprocess.PIPE
        self.assertEqual(run.calls, [
            (['tmux', 'capture-pane', '-p'], dict(input=None, stdout=pipe, stderr=pipe, timeout=5)),
        ])

    def test_raw_bytes_passes_input_and_timeout(self):
        run = FakeRun(stdout=b'')
        session_api.raw_bytes('load-buffer', '-', input=b'text\xff', timeout=3, run=run)
        session_api.raw_bytes('load-buffer', '-', input=b'', timeout=None, run=run)
        self.assertEqual([(kwargs['input'], kwargs['timeout']) for _, kwargs in run.calls],
                         [(b'text\xff', 3), (b'', None)])

    def test_raw_bytes_uses_run_seam(self):
        default, seam = FakeRun(stdout=b'default'), FakeRun(stdout=b'seam')
        with mock.patch.object(session_api.subprocess, 'run', default):
            self.assertEqual(session_api.raw_bytes('list-panes', run=seam).stdout, b'seam')
            self.assertEqual(default.calls, [])
            self.assertEqual(session_api.raw_bytes('list-sessions').stdout, b'default')
        self.assertEqual(seam.argv, [['tmux', 'list-panes']])
        self.assertEqual(default.argv, [['tmux', 'list-sessions']])

    def test_raw_bytes_propagates_timeout(self):
        for error in (session_api.subprocess.TimeoutExpired(['tmux'], 5), FileNotFoundError('tmux')):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)) as caught:
                    session_api.raw_bytes('list-panes', run=FakeRun(error=error))
                self.assertIs(caught.exception, error)

    def test_control_attach_argv_and_pipes(self):
        with mock.patch.object(session_api.subprocess, 'Popen') as popen:
            self.assertIs(session_api.control_attach('$1'), popen.return_value)
        popen.assert_called_once_with(
            ['tmux', '-C', 'attach-session', '-t', '$1'], stdin=session_api.subprocess.PIPE,
            stdout=session_api.subprocess.PIPE, stderr=session_api.subprocess.DEVNULL)

    def test_has_tmux_true_when_which_finds_tmux(self):
        with mock.patch.object(session_api.shutil, 'which', return_value='/usr/bin/tmux') as which:
            self.assertIs(session_api.has_tmux(), True)
        which.assert_called_once_with('tmux')

    def test_has_tmux_false_when_which_returns_none(self):
        with mock.patch.object(session_api.shutil, 'which', return_value=None) as which:
            self.assertIs(session_api.has_tmux(), False)
        which.assert_called_once_with('tmux')


if __name__ == '__main__':
    unittest.main(verbosity=2)
