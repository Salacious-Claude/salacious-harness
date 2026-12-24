"""Standalone tests for repairing transcripts before resuming a session."""

from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from transcript_repair import needs_continue, repair


class TranscriptRepairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.path = self.base / 'session.jsonl'
        self.backup_dir = self.base / 'state' / 'transcript_backups'

    def test_repair_drops_nul_tail_and_keeps_backup(self):
        kept = b'{"type":"user"}\r\n{"type":"assistant"}\n'
        original = kept + b' \0\t\0\r\n\0\0'
        self.path.write_bytes(original)

        with patch('transcript_repair.time.time', return_value=1234567890):
            self.assertEqual(repair(self.path, self.backup_dir), 2)
        self.assertEqual(self.path.read_bytes(), kept)
        self.assertEqual(
            (self.backup_dir / 'session.jsonl.1234567890.bak').read_bytes(), original)

    def test_repair_leaves_healthy_file_untouched(self):
        original = b' {"type":"user"}  \n{"type":"assistant"}'
        self.path.write_bytes(original)
        os.utime(self.path, (1234567890, 1234567890))
        before = self.path.stat()

        self.assertEqual(repair(self.path, self.backup_dir), 0)
        self.assertEqual(self.path.read_bytes(), original)
        after = self.path.stat()
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertFalse(self.backup_dir.exists())

    def test_repair_keeps_unparseable_content_line(self):
        kept = b'{"type":"user"}\n{"content":"partial\0\n'
        self.path.write_bytes(kept + b'\0\0\n')
        diagnostics = StringIO()

        with redirect_stderr(diagnostics):
            self.assertEqual(repair(self.path, self.backup_dir), 1)
        self.assertEqual(self.path.read_bytes(), kept)
        self.assertIn(f'{self.path}:2: keeping unparseable transcript line', diagnostics.getvalue())

    def test_needs_continue_after_compact_summary(self):
        self.path.write_bytes(
            b'{"type":"assistant"}\n'
            b'{"type":"user","isCompactSummary":true}\n'
            b'{"type":"assistant","isSidechain":true}\n'
            b'{"type":"progress"}\n\0')

        self.assertIs(needs_continue(self.path), True)

    def test_needs_continue_false_after_assistant_reply(self):
        self.path.write_bytes(b'{"type":"user"}\n')
        self.assertIs(needs_continue(self.path), True)
        with self.path.open('ab') as transcript:
            transcript.write(
                b'{"type":"assistant"}\n'
                b'{"type":"user","isSidechain":true}\n'
                b'{"type":"system"}\n')

        self.assertIs(needs_continue(self.path), False)

    def test_needs_continue_false_after_local_command(self):
        # A parked session ends on /clear: caveat, command line, stdout. No turn is pending.
        self.path.write_bytes(
            b'{"type":"user","message":{"content":"go"}}\n'
            b'{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}\n'
            b'{"type":"user","isMeta":true,"message":{"content":"<local-command-caveat>x</local-command-caveat>"}}\n'
            b'{"type":"user","message":{"content":"<command-name>/clear</command-name>\\n'
            b'  <command-message>clear</command-message>"}}\n'
            b'{"type":"user","message":{"content":"<local-command-stdout></local-command-stdout>"}}\n')
        self.assertIs(needs_continue(self.path), False)

    def test_needs_continue_true_after_prompt_command_or_real_prompt(self):
        # A skill command (no caveat) waits for the model; so does a real prompt after a local command.
        self.path.write_bytes(
            b'{"type":"assistant","message":{"content":[]}}\n'
            b'{"type":"user","message":{"content":"<command-message>checkpoint</command-message>'
            b'<command-name>/checkpoint</command-name>"}}\n'
            b'{"type":"user","isMeta":true,"message":{"content":[{"type":"text","text":"skill body"}]}}\n')
        self.assertIs(needs_continue(self.path), True)
        self.path.write_bytes(
            b'{"type":"assistant","message":{"content":[]}}\n'
            b'{"type":"user","isMeta":true,"message":{"content":"<local-command-caveat>x</local-command-caveat>"}}\n'
            b'{"type":"user","message":{"content":"<command-name>/clear</command-name>"}}\n'
            b'{"type":"user","message":{"content":"fix the bug"}}\n')
        self.assertIs(needs_continue(self.path), True)


if __name__ == '__main__':
    unittest.main()
