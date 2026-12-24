#!/usr/bin/env python3
"""Tests for hx console view / shot helpers (input-free console view driver).

Run: python3 templates/harness/tests/test_console_view.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zlib
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HARNESS)
import harness  # noqa: E402


def _chunk(kind, body):
    return (len(body).to_bytes(4, 'big') + kind + body
            + (zlib.crc32(kind + body) & 0xffffffff).to_bytes(4, 'big'))


def _png(width, height, pixel):
    """RGB 8-bit PNG; pixel(x, y) returns an (r, g, b) tuple."""
    raw = b''.join(b'\x00' + b''.join(bytes(pixel(x, y)) for x in range(width)) for y in range(height))
    ihdr = width.to_bytes(4, 'big') + height.to_bytes(4, 'big') + bytes([8, 2, 0, 0, 0])
    return (b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', ihdr) + _chunk(b'IDAT', zlib.compress(raw))
            + _chunk(b'IEND', b''))


def _write(directory, name, data):
    path = os.path.join(directory, name)
    with open(path, 'wb') as fh:
        fh.write(data)
    return path


class ConsoleViewTests(unittest.TestCase):
    def test_console_view_write_writes_stamp(self):
        with tempfile.TemporaryDirectory() as state_dir:
            payload = harness.console_view_write(state_dir, 'route')
            with open(os.path.join(state_dir, 'console_view')) as fh:
                stamp = json.load(fh)
            self.assertEqual(stamp['view'], 'route')
            self.assertIsInstance(stamp['n'], int)
            self.assertEqual(stamp, payload)
            harness.console_view_write(state_dir, 'night')
            with open(os.path.join(state_dir, 'console_view')) as fh:
                second = json.load(fh)
            self.assertEqual(second['view'], 'night')
            self.assertGreaterEqual(second['n'], stamp['n'])
            self.assertEqual(os.listdir(state_dir), ['console_view'])

    def test_console_view_write_rejects_unknown_view(self):
        with tempfile.TemporaryDirectory() as state_dir:
            with self.assertRaises(ValueError):
                harness.console_view_write(state_dir, 'desktop')
            self.assertFalse(os.path.exists(os.path.join(state_dir, 'console_view')))

    def test_console_shot_validate_accepts_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, 'ok.png', _png(32, 24, lambda x, y: (x * 8, y * 8, 40)))
            ok, message = harness.console_shot_validate(path)
            self.assertTrue(ok, message)
            self.assertIn('32x24', message)

    def test_console_shot_validate_rejects_non_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = {
                'missing': os.path.join(tmp, 'missing.png'),
                'empty': _write(tmp, 'empty.png', b''),
                'text': _write(tmp, 'text.png', b'not a png at all'),
                'blank': _write(tmp, 'blank.png', _png(32, 32, lambda x, y: (0, 0, 0))),
                'tiny': _write(tmp, 'tiny.png', _png(16, 40, lambda x, y: (x * 9, y, 0))),
            }
            for name, path in cases.items():
                ok, message = harness.console_shot_validate(path)
                self.assertFalse(ok, name)
                self.assertTrue(message, name)
            self.assertIn('blank', harness.console_shot_validate(cases['blank'])[1])
            self.assertIn('too small', harness.console_shot_validate(cases['tiny'])[1])

    def test_cmd_console_dispatches_view_before_argparse(self):
        with tempfile.TemporaryDirectory() as here:
            out = io.StringIO()
            with mock.patch.object(harness, 'HERE', here), \
                    mock.patch('argparse.ArgumentParser', side_effect=AssertionError('argparse used')), \
                    mock.patch.object(harness, 'config', side_effect=AssertionError('config read')), \
                    contextlib.redirect_stdout(out):
                rc = harness.cmd_console(['view', 'ops'])
                bad = harness.cmd_console(['view', 'desktop'])
            self.assertEqual(rc, 0)
            self.assertEqual(bad, 2)
            with open(os.path.join(here, 'state', 'console_view')) as fh:
                self.assertEqual(json.load(fh)['view'], 'ops')


if __name__ == '__main__':
    unittest.main()
