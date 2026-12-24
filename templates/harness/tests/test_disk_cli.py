#!/usr/bin/env python3
"""Tests for `./hx disk` (status, allow-copy, cap), the disk cap part of ./hx status and verify_disk_ledger.

Every test uses a temp dir and a fake runner: never ~/.claude/harness-disk, never sudo.

Run: python3 templates/harness/tests/test_disk_cli.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HARNESS)
import harness  # noqa: E402
import disk_guard  # noqa: E402
import disk_ledger  # noqa: E402
import disk_preflight  # noqa: E402

GIB = 1024 ** 3
FRSIZE = 4096
EXT4 = '1 0 8:0 / / rw - ext4 /dev/hx-test rw\n'
CFG = {'disk_warn_gib': 50, 'disk_trip_gib': 20, 'disk_host_mount': '/mnt/x'}
WSL = {'WSL_DISTRO_NAME': 'test'}


def _blocks(gib):
    return gib * GIB // FRSIZE


class _Disk:
    """Fake statvfs (free space by path) and fake runner (records argv, answers like sudo)."""

    def __init__(self):
        self.total, self.host_free = 1000, 200
        self.calls, self.returncode, self.stderr = [], 0, ''

    def statvfs(self, path):
        if str(path) == '/':
            return types.SimpleNamespace(f_frsize=FRSIZE, f_blocks=_blocks(self.total), f_bfree=_blocks(110),
                                         f_bavail=_blocks(100))
        return types.SimpleNamespace(f_frsize=FRSIZE, f_blocks=_blocks(2000), f_bfree=_blocks(self.host_free),
                                     f_bavail=_blocks(self.host_free))

    def run(self, argv, **kwargs):
        self.calls.append(list(argv))
        return types.SimpleNamespace(returncode=self.returncode, stdout='', stderr=self.stderr)


def _call(args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = harness.cmd_disk(args, **kwargs)
    return rc, out.getvalue(), err.getvalue()


class DiskCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='hx-test-disk-cli-')
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, 'harness-disk')
        self.state = os.path.join(tmp.name, 'state')
        self.disk = _Disk()
        self.kw = dict(directory=self.dir, statvfs=self.disk.statvfs, run=self.disk.run, env=WSL, cfg=CFG,
                       state_dir=self.state, mountinfo=EXT4)
        real = os.path.expanduser('~/.claude/harness-disk')
        self.real_before = os.path.exists(real) and sorted(os.listdir(real))
        self.addCleanup(lambda: self.assertEqual(os.path.exists(real) and sorted(os.listdir(real)),
                                                 self.real_before))

    def test_disk_status_lists_drives_claims_and_cap(self):
        ledger = disk_ledger.Ledger(self.dir, CFG, statvfs=self.disk.statvfs)
        bound = ledger.claim('/mnt/x', 40 * GIB, 'ProjA', 'rsync -a /data /home/u/data', via='wsl', pid=os.getpid())
        pending = ledger.claim('/mnt/x', 2 * GIB, 'ProjB', 'cp -r /a /mnt/x/a')
        self.assertFalse(bound.get('refused') or pending.get('refused'))

        rc, out, _ = _call([], **self.kw)
        self.assertEqual(rc, 0)
        self.assertIn('drive /: free 100.0 GiB, claimed 40.0 GiB, effective free 60.0 GiB', out)
        self.assertIn('drive /mnt/x: free 200.0 GiB, claimed 42.0 GiB, effective free 158.0 GiB', out)
        self.assertIn('claim %s: pid %d, 40.0 GiB, project ProjA, cmd rsync -a /data /home/u/data'
                      % (bound['id'], os.getpid()), out)
        self.assertIn('claim %s: pending, 2.0 GiB, project ProjB, cmd cp -r /a /mnt/x/a' % pending['id'], out)
        self.assertIn('disk cap: off\n', out)
        self.assertEqual(self.disk.calls, [])

        rc, out, _ = _call(['status', '--json'], **self.kw)
        data = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(data['drives'], [
            {'drive': '/', 'free': 100 * GIB, 'claimed': 40 * GIB, 'effective_free': 60 * GIB},
            {'drive': '/mnt/x', 'free': 200 * GIB, 'claimed': 42 * GIB, 'effective_free': 158 * GIB}])
        self.assertEqual([(c['id'], c['pid'], c['bytes'], c['project']) for c in data['claims']],
                         [(bound['id'], os.getpid(), 40 * GIB, 'ProjA'), (pending['id'], None, 2 * GIB, 'ProjB')])
        self.assertEqual(data['cap']['text'], 'off')

        # cap on: the reserve already matches the target (baseline 10 GiB), so nothing is rewritten
        self.assertEqual(_call(['cap', 'on'], **self.kw)[0], 0)
        self.assertIn('disk cap: applied 10.0 GiB reserve\n', _call(['status'], **self.kw)[1])
        self.assertEqual(self.disk.calls, [])
        # tune2fs takes at most half the blocks: partial, with numbers
        self.disk.total, self.disk.host_free = 150, 60
        out = _call(['status'], **self.kw)[1]
        self.assertIn('disk cap: partial: reserve %d blocks (75.0 GiB) of wanted' % _blocks(75), out)
        self.assertEqual(self.disk.calls, [['sudo', '-n', 'tune2fs', '-r', str(_blocks(75)), '/dev/hx-test']])
        # sudo failure: the reason is shown, and it is not retried at the next event
        self.disk.returncode, self.disk.stderr = 1, 'sudo: a password is required\n'
        out = _call(['status'], **self.kw)[1]
        self.assertIn('disk cap: failed: sudo: a password is required (sudo not retried for ', out)
        self.assertEqual(len(self.disk.calls), 2)
        _call(['status'], **self.kw)
        self.assertEqual(len(self.disk.calls), 2)
        # / is not ext4: unavailable with the reason
        out = _call(['status'], **dict(self.kw, mountinfo='1 0 8:0 / / rw - btrfs /dev/hx-test rw\n'))[1]
        self.assertIn('disk cap: unavailable: / is not an ext4 mount\n', out)

        rc, _, err = _call(['bogus'], **self.kw)
        self.assertEqual((rc, err.strip()), (2, harness.DISK_USAGE))

    def test_allow_copy_writes_expiring_marker(self):
        marker = os.path.join(self.state, 'disk_allow_copy.json')
        rc, out, _ = _call(['allow-copy'], clock=lambda: 1000.0, **self.kw)
        self.assertEqual(rc, 0)
        self.assertIn('within 10 min', out)
        with open(marker) as f:
            self.assertEqual(json.load(f), {'created_at': 1000.0, 'minutes': 10, 'until': 1600.0})
        rc, out, _ = _call(['allow-copy', '--min', '25'], clock=lambda: 2000.0, **self.kw)
        with open(marker) as f:
            self.assertEqual((rc, json.load(f)['until']), (0, 2000.0 + 25 * 60))
        rc, out, _ = _call(['allow-copy', '--min', '999'], clock=lambda: 3000.0, **self.kw)   # max 60
        with open(marker) as f:
            self.assertEqual((rc, json.load(f)['until']), (0, 3000.0 + 60 * 60))
        self.assertIn('within 60 min', out)
        # single use, and only before it expires
        self.assertTrue(disk_preflight.consume(self.state, now=3000.0 + 59 * 60))
        self.assertFalse(os.path.exists(marker))
        _call(['allow-copy'], clock=lambda: 1000.0, **self.kw)
        self.assertFalse(disk_preflight.consume(self.state, now=1601.0))
        for bad in (['allow-copy', '--min', 'x'], ['allow-copy', '--min', '0'], ['allow-copy', '--min']):
            self.assertEqual(_call(bad, **self.kw)[0], 2, bad)
        self.assertFalse(os.path.exists(marker))
        self.assertFalse(os.path.exists(self.dir))      # the marker is project state, not machine state

    def test_cap_on_writes_machine_config_only(self):
        rc, out, _ = _call(['cap', 'on'], **self.kw)
        self.assertEqual(rc, 0)
        self.assertIn('disk cap: on', out)
        with open(os.path.join(self.dir, 'config.json')) as f:
            self.assertEqual(json.load(f), {'disk_cap': True})
        self.assertEqual(sorted(os.listdir(self.dir)), ['.lock', 'config.json'])   # no cap.json, no claims
        self.assertFalse(os.path.exists(self.state))                               # no project state written
        self.assertEqual(self.disk.calls, [])                                      # no sudo, no tune2fs
        self.assertEqual(CFG, {'disk_warn_gib': 50, 'disk_trip_gib': 20, 'disk_host_mount': '/mnt/x'})
        rc, out, _ = _call(['cap', 'off'], **self.kw)
        self.assertEqual((rc, out.strip()), (0, 'disk cap: off'))
        with open(os.path.join(self.dir, 'config.json')) as f:
            self.assertEqual(json.load(f), {'disk_cap': False})
        self.assertEqual(self.disk.calls, [])
        for bad in (['cap'], ['cap', 'maybe'], ['cap', 'on', 'x']):
            self.assertEqual(_call(bad, **self.kw)[0], 2, bad)

    def test_status_prints_disk_cap_line(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, 'claims.json'), 'w') as f:
            json.dump({'claims': [{'id': 'a', 'drive': '/mnt/x', 'bytes': 3 * GIB},
                                  {'id': 'b', 'drive': '/mnt/x', 'bytes': 2 * GIB}]}, f)
        result = dict(status='ok', free_root=100.0, free_host=200.0, host_mount='/mnt/x', reason=None)
        done = types.SimpleNamespace(returncode=0, stdout='', stderr='')
        out = io.StringIO()
        with mock.patch.dict(os.environ, {'HARNESS_DISK_DIR': self.dir}), \
                mock.patch.object(harness.subprocess, 'run', return_value=done) as run, \
                mock.patch.object(harness, 'cmd_mode'), mock.patch.object(harness, 'cmd_spend'), \
                mock.patch.object(harness, '_gpu_status', side_effect=RuntimeError('no gpu')), \
                mock.patch.object(harness.shutil, 'which', return_value=None), \
                mock.patch.object(harness, 'config', return_value={'codex': {'enabled': False}}), \
                mock.patch.object(disk_guard, 'check', return_value=result), \
                mock.patch.dict(sys.modules, {'providers': types.SimpleNamespace(line=lambda: 'none')}), \
                contextlib.redirect_stdout(out):
            rc = harness.cmd_status()
        self.assertEqual(rc, 0)
        lines = [ln for ln in out.getvalue().splitlines() if ln.startswith('disk: ')]
        self.assertEqual(lines, ['disk: DISK OK: / free 100.0 GiB, /mnt/x free 200.0 GiB, '
                                 'disk cap: off, claims: 2 (5.0 GiB)'])
        self.assertFalse(any('sudo' in str(call) or 'tune2fs' in str(call) for call in run.call_args_list))
        with open(os.path.join(self.dir, 'config.json'), 'w') as f:
            json.dump({'disk_cap': True}, f)
        with open(os.path.join(self.dir, 'cap.json'), 'w') as f:
            json.dump({'status': 'applied', 'applied': True, 'reserved_blocks': _blocks(12)}, f)
        os.unlink(os.path.join(self.dir, 'claims.json'))
        fake = lambda path: types.SimpleNamespace(f_frsize=FRSIZE)
        self.assertEqual(harness._disk_status_summary(self.dir, statvfs=fake),
                         'disk cap: applied 12.0 GiB reserve, claims: none')

    def test_verify_disk_ledger_passes_without_sudo(self):
        seen = []
        checker = types.SimpleNamespace(ok=lambda cond, msg: seen.append((bool(cond), msg)))
        boom = AssertionError('verify_disk_ledger must not touch the real dir or run a command')
        with mock.patch.object(harness.subprocess, 'run', side_effect=boom), \
                mock.patch.object(harness.subprocess, 'Popen', side_effect=boom), \
                mock.patch.object(disk_ledger, 'disk_dir', side_effect=boom):
            harness.verify_disk_ledger(checker)
        self.assertEqual([msg for good, msg in seen if not good], [])
        text = ' | '.join(msg for _, msg in seen)
        for part in ('is granted', 'is refused', 'dead pid is reaped', 'reserve target', 'partial',
                     'fake runner gets sudo -n tune2fs', 'sudo failure'):
            self.assertIn(part, text)
        self.assertGreaterEqual(len(seen), 10)


if __name__ == '__main__':
    unittest.main()
