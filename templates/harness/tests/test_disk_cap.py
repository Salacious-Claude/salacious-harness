#!/usr/bin/env python3
"""Exercise the kernel cap in a temporary directory with a fake filesystem, a fake runner and an
injected clock. Never touches ~/.claude/harness-disk and never runs sudo or tune2fs."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

HARNESS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARNESS))
import disk_cap  # noqa: E402
import disk_ledger  # noqa: E402
from gpu_lease import Process  # noqa: E402

GIB = disk_cap.GIB
FRSIZE = 4096
BPG = GIB // FRSIZE  # blocks per GiB
HOST = '/mnt/e'
MOUNTINFO = (
    '75 1 0:30 / /proc rw,nosuid shared:5 - proc proc rw\n'
    '94 2 8:48 / / rw,relatime shared:1 - ext4 /dev/sdd rw,discard,errors=remount-ro\n'
    '96 94 0:40 / /mnt/e rw,noatime - 9p E:\\134 rw,dirsync\n'
)


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class CapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='disk-cap-test-')
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / 'harness-disk'
        self.dir.mkdir()
        self.clock = Clock()
        self.total, self.bfree, self.reserved = 1000 * BPG, 460 * BPG, 10 * BPG
        self.calls = []
        self.failure = None
        self.procs = {}
        self.ledger = disk_ledger.Ledger(self.dir, {'disk_warn_gib': 50}, statvfs=self.statvfs,
                                         process=self.procs.get, cmdlines=dict, clock=self.clock)

    def statvfs(self, path):
        if path == '/':
            return SimpleNamespace(f_blocks=self.total, f_bfree=self.bfree,
                                   f_bavail=self.bfree - self.reserved, f_frsize=FRSIZE)
        return SimpleNamespace(f_blocks=self.total, f_bfree=200 * BPG, f_bavail=200 * BPG, f_frsize=FRSIZE)

    def fake_run(self, argv, **kwargs):  # not 'run': that name is unittest.TestCase.run
        self.calls.append((list(argv), kwargs))
        if self.failure == 'timeout':
            raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))
        if self.failure:
            return SimpleNamespace(returncode=1, stdout='', stderr=self.failure)
        self.reserved = int(argv[4])
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    def enable(self):
        (self.dir / 'config.json').write_text(json.dumps({'disk_cap': True}))

    def apply(self, host_gib, config=None):
        return disk_cap.apply(self.ledger, config or {}, host_gib * GIB, self.statvfs, self.fake_run,
                              self.clock, host_mount=HOST, mountinfo=MOUNTINFO)

    def cap(self):
        return json.loads((self.dir / 'cap.json').read_text())

    def ntfs_claim(self, gib):
        self.procs[4242] = Process(77, 4242, 'S')
        with self.ledger.state() as state:
            state['claims'].append(dict(
                id='c1', drive=HOST, bytes=gib * GIB, project='p', cmd='rsync -a src /mnt/e/dst',
                created_at=self.clock(), boot_id=self.ledger.boot_id, pid=4242, start_time=77))

    def test_root_device_reads_ext4_source_of_root(self):
        self.assertEqual(disk_cap.root_device(MOUNTINFO), '/dev/sdd')
        self.assertIsNone(disk_cap.root_device(MOUNTINFO.replace('- ext4 /dev/sdd', '- btrfs /dev/sdd')))
        self.assertIsNone(disk_cap.root_device(''))

    def test_cap_off_by_default_runs_no_command(self):
        # No machine-wide config.json: off. A project config cannot enable it.
        result = self.apply(100, {'disk_cap': True})
        self.assertEqual(result['status'], 'off')
        self.assertEqual(self.calls, [])
        self.assertFalse((self.dir / 'cap.json').exists())
        event = disk_cap.on_event('start', {'disk_cap': True}, '/proj', ledger=self.ledger,
                                  host_mount=HOST, statvfs=self.statvfs, run=self.fake_run,
                                  clock=self.clock, mountinfo=MOUNTINFO)
        self.assertEqual(event['status'], 'off')
        self.assertEqual(self.calls, [])
        self.assertFalse(disk_cap.status(self.dir, self.clock)['enabled'])

    def test_target_reserve_leaves_host_free_minus_warn_minus_ntfs_claims(self):
        numbers = disk_cap.compute(self.bfree, self.total, FRSIZE, 100 * GIB, 10 * GIB, self.reserved,
                                   {'disk_warn_gib': 50})
        self.assertEqual(numbers['allowed'], (100 - 50 - 10) * BPG)
        self.assertEqual(numbers['usable'], 40 * BPG)
        self.assertEqual(numbers['target'], (460 - 40 + 2) * BPG)
        self.assertFalse(numbers['partial'])
        # A WSL-destination claim is not subtracted; the NTFS claim on the host drive is.
        self.ntfs_claim(10)
        with self.ledger.state() as state:
            state['claims'].append(dict(state['claims'][0], id='c2', via='wsl', pid=None, bytes=7 * GIB))
        self.enable()
        result = self.apply(100)
        self.assertEqual(result['status'], 'applied')
        self.assertEqual(result['allowed_blocks'], 40 * BPG)
        argv, kwargs = self.calls[0]
        self.assertEqual(argv, ['sudo', '-n', 'tune2fs', '-r', str(422 * BPG), '/dev/sdd'])
        self.assertEqual(kwargs['timeout'], 5)
        self.assertEqual(len(self.calls), 1)
        # f_bavail of / is now the allowed room less the hysteresis step.
        self.assertEqual(self.statvfs('/').f_bavail, (100 - 50 - 10 - 2) * BPG)
        cap = self.cap()
        self.assertEqual(cap['baseline_blocks'], 10 * BPG)
        self.assertEqual(cap['reserved_blocks'], 422 * BPG)
        self.assertTrue(cap['applied'])

    def test_reserve_never_below_baseline_and_clamped_to_half_with_partial_status(self):
        # Plenty of host room: the wanted reserve is below the baseline, so the baseline stays.
        low = disk_cap.compute(self.bfree, self.total, FRSIZE, 2000 * GIB, 0, self.reserved, {})
        self.assertLess(low['wanted'], self.reserved)
        self.assertEqual(low['target'], self.reserved)
        self.assertFalse(low['partial'])
        # Host under warn: usable falls back to disk_cap_min_avail_gib (5).
        floor = disk_cap.compute(self.bfree, self.total, FRSIZE, 30 * GIB, 0, self.reserved, {})
        self.assertEqual(floor['usable'], 5 * BPG)
        self.assertEqual(floor['target'], (460 - 5 + 2) * BPG)
        # More than half the blocks wanted: clamped, reported as partial with numbers.
        high = disk_cap.compute(900 * BPG, self.total, FRSIZE, 60 * GIB, 0, self.reserved, {})
        self.assertEqual(high['target'], self.total // 2)
        self.assertTrue(high['partial'])
        self.enable()
        self.assertEqual(self.apply(2000)['status'], 'applied')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.cap()['baseline_blocks'], 10 * BPG)
        self.bfree = 900 * BPG
        result = self.apply(60)
        self.assertTrue(result['status'].startswith('partial'), result['status'])
        self.assertIn(str(self.total // 2), result['status'])
        self.assertIn(str(high['wanted']), result['status'])
        self.assertEqual(self.calls[-1][0][4], str(self.total // 2))
        self.assertTrue(disk_cap.status(self.dir, self.clock)['status'].startswith('partial'))
        # cap off restores the baseline reserve.
        off = disk_cap.set_enabled(False, self.dir, self.statvfs, self.fake_run, self.clock)
        self.assertEqual(off['status'], 'off')
        self.assertEqual(self.calls[-1][0], ['sudo', '-n', 'tune2fs', '-r', str(10 * BPG), '/dev/sdd'])
        self.assertEqual(self.reserved, 10 * BPG)
        self.assertFalse((self.dir / 'cap.json').exists())

    def test_no_rewrite_inside_hysteresis_step(self):
        self.enable()
        self.assertTrue(self.apply(100)['rewritten'])
        self.assertEqual(len(self.calls), 1)
        for host in (101, 99, 100):  # target moves by under the 2 GiB step
            result = self.apply(host)
            self.assertFalse(result['rewritten'])
            self.assertEqual(result['status'], 'applied')
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.apply(98)['rewritten'])  # exactly one step: rewrite
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][0][4], str((460 - 48 + 2) * BPG))

    def test_sudo_failure_recorded_and_not_retried_before_backoff(self):
        self.enable()
        self.failure = 'sudo: a password is required\nsudo: second line\n'
        result = self.apply(100)
        self.assertEqual(result['status'], 'failed: sudo: a password is required')
        self.assertEqual(len(self.calls), 1)
        self.assertIs(self.calls[0][1]['stdin'], subprocess.DEVNULL)
        failure = self.cap()['failure']
        self.assertEqual(failure['error'], 'sudo: a password is required')
        self.assertEqual(failure['at'], self.clock.now)
        shown = disk_cap.status(self.dir, self.clock)
        self.assertEqual(shown['status'], 'failed: sudo: a password is required')
        self.assertEqual(shown['retry_in_s'], 600)
        self.clock.now += 599
        again = self.apply(100)
        self.assertEqual(again['status'], 'failed: sudo: a password is required')
        self.assertEqual(len(self.calls), 1)
        self.clock.now += 1
        self.failure = 'timeout'
        self.assertEqual(self.apply(100)['status'], 'failed: timeout after 5 s')
        self.assertEqual(len(self.calls), 2)
        self.clock.now += 600
        self.failure = None
        self.assertEqual(self.apply(100)['status'], 'applied')
        self.assertEqual(len(self.calls), 3)
        self.assertIsNone(self.cap()['failure'])

    def test_unavailable_without_ext4_root_or_host_mount(self):
        self.enable()
        result = disk_cap.apply(self.ledger, {}, None, self.statvfs, self.fake_run, self.clock,
                                mountinfo=MOUNTINFO)
        self.assertEqual(result['status'], 'unavailable: no host mount known')
        result = disk_cap.apply(self.ledger, {}, 100 * GIB, self.statvfs, self.fake_run, self.clock,
                                mountinfo='94 2 8:48 / / rw - xfs /dev/sdd rw\n')
        self.assertTrue(result['status'].startswith('unavailable: '))
        self.assertEqual(self.calls, [])

    def test_on_event_reaps_claims_applies_and_never_raises(self):
        self.ntfs_claim(10)
        del self.procs[4242]  # the claiming process is gone
        self.enable()
        result = disk_cap.on_event('check', {}, '/proj', ledger=self.ledger, host_mount=HOST,
                                   host_free=100 * GIB, statvfs=self.statvfs, run=self.fake_run,
                                   clock=self.clock, mountinfo=MOUNTINFO)
        self.assertEqual(result['status'], 'applied')
        self.assertEqual(result['ntfs_claim_bytes'], 0)
        self.assertEqual(self.calls[0][0][4], str((460 - 50 + 2) * BPG))

        def broken(path):
            raise OSError('statvfs broke')
        result = disk_cap.on_event('check', {}, '/proj', ledger=self.ledger, host_mount=HOST,
                                   host_free=100 * GIB, statvfs=broken, run=self.fake_run,
                                   clock=self.clock, mountinfo=MOUNTINFO)
        self.assertTrue(result['status'].startswith('error: OSError'))

    def test_set_enabled_on_writes_machine_config_only(self):
        result = disk_cap.set_enabled(True, self.dir, self.statvfs, self.fake_run, self.clock)
        self.assertEqual(result['status'], 'on')
        self.assertIs(json.loads((self.dir / 'config.json').read_text())['disk_cap'], True)
        self.assertEqual(self.calls, [])
        self.assertTrue(disk_cap.status(self.dir, self.clock)['enabled'])


if __name__ == '__main__':
    unittest.main()
