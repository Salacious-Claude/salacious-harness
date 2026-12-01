"""Permission transport tests, always using isolated private runtime directories."""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import perm_console as pc
import perm_popup_ask as popup


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'perm.sock')

    def backend(self, status='queued', decision='once', delay=0):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(self.path)
        server.listen(1)
        self.messages = []

        def serve():
            with server:
                conn, _ = server.accept()
                with conn, conn.makefile('rb') as stream:
                    self.messages.append(pc.read_line(stream))
                    conn.sendall(pc.pack(dict(status=status)))
                    if status == 'queued':
                        time.sleep(delay)
                        try:
                            conn.sendall(pc.pack(dict(decision=decision)))
                        except OSError:
                            pass
        worker = threading.Thread(target=serve)
        worker.start()
        self.addCleanup(worker.join)

    def ask(self, **kw):
        return pc.ask('Bash', 'ls', 'Bash(ls)', False, path=self.path,
                      project_root='/project/A', session_id='abc', **kw)

    def test_submit_decision(self):
        self.backend()
        self.assertEqual(self.ask(timeout=1), (True, 'once'))
        self.assertEqual(self.messages[0]['project_root'], '/project/A')
        self.assertEqual(self.messages[0]['session_id'], 'abc')
        self.assertEqual(self.messages[0]['op'], 'submit')

    def test_timeout(self):
        self.backend(delay=0.15)
        self.assertEqual(self.ask(timeout=0.05), (True, None))

    def test_invalid_forever(self):
        self.backend(decision='forever')
        self.assertEqual(self.ask(timeout=1), (True, None))

    def fallback(self, **kw):
        class Result:
            returncode = 0
            stdout = 'once'
        run = mock.Mock(return_value=Result())
        with mock.patch.object(popup, 'encode_payload', wraps=popup.encode_payload) as encode:
            answer = popup.ask('Bash', 'ls', 'ls', True, timeout=2,
                               console_path=self.path, run=run, which=lambda _: 'ps', **kw)
        self.assertEqual(answer, 'once')
        remaining = encode.call_args.args[-1]
        self.assertGreater(remaining, 0)
        self.assertLessEqual(remaining, 2)
        return run

    def test_no_backend_popup(self):
        self.fallback()

    def test_no_client_popup(self):
        self.backend(status='no_client')
        self.fallback()

    def test_bad_protocol_popup(self):
        self.backend(status='broken')
        self.fallback()

    def test_queued_timeout_never_popup(self):
        self.backend(decision='timeout')
        run = mock.Mock()
        self.assertIsNone(popup.ask('Bash', 'ls', 'ls', True, timeout=1,
                                   console_path=self.path, run=run))
        run.assert_not_called()

    def test_unsafe_directory(self):
        os.chmod(self.tmp.name, 0o755)
        with self.assertRaises(ValueError):
            pc.socket_path(self.path)
        os.chmod(self.tmp.name, 0o700)
        link = os.path.join(self.tmp.name, 'link')
        os.symlink(self.tmp.name, link)
        with self.assertRaises(ValueError):
            pc.socket_path(os.path.join(link, 'perm.sock'))

    def test_runtime_selection(self):
        with mock.patch.dict(os.environ, XDG_RUNTIME_DIR=self.tmp.name):
            path = pc.socket_path()
        self.assertEqual(path, os.path.join(self.tmp.name, 'harness-console', 'perm.sock'))
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)

    def test_oversized(self):
        with self.assertRaises(ValueError):
            pc.pack(dict(detail='x' * pc.MAX_PAYLOAD))
        import io
        with self.assertRaises(ValueError):
            pc.read_line(io.BytesIO(b'x' * (pc.MAX_PAYLOAD + 1)))


if __name__ == '__main__':
    unittest.main()
