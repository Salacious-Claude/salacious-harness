#!/usr/bin/env python3
"""Exercise the disk claims ledger in a temporary directory with injected statvfs, process table,
command lines and clock. Never touches ~/.claude/harness-disk."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

HARNESS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARNESS))
import disk_ledger  # noqa: E402
from gpu_lease import Process  # noqa: E402

GIB = disk_ledger.GIB
DRIVE = '/mnt/e'

CHILD = r'''
import sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
import disk_ledger
GIB = disk_ledger.GIB
stat = lambda path: SimpleNamespace(f_bavail=100 * GIB // 4096, f_bfree=100 * GIB // 4096, f_frsize=4096)
ledger = disk_ledger.Ledger(sys.argv[2], {'disk_warn_gib': 50}, statvfs=stat, cmdlines=dict)
sys.stdin.readline()
result = ledger.claim('/mnt/e', 30 * GIB, sys.argv[3], 'rsync -a src /mnt/e/dst', session_id=sys.argv[3])
print('refused' if result.get('refused') else 'granted')
'''


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='disk-ledger-test-')
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / 'harness-disk'
        self.clock = Clock()
        self.free = {DRIVE: 100 * GIB, '/': 400 * GIB}
        self.procs = {}
        self.cmds = {}
        self.scans = 0

    def statvfs(self, path):
        blocks = self.free[path] // 4096
        return SimpleNamespace(f_bavail=blocks, f_bfree=blocks, f_frsize=4096)

    def cmdlines(self):
        self.scans += 1
        return dict(self.cmds)

    def ledger(self, **config):
        return disk_ledger.Ledger(self.dir, {'disk_warn_gib': 50, **config}, statvfs=self.statvfs,
                                  process=self.procs.get, cmdlines=self.cmdlines, clock=self.clock)

    def log(self):
        return [json.loads(line) for line in (self.dir / 'disk.log').read_text().splitlines()]

    def test_disk_dir_resolution_order(self):
        with mock.patch.dict(os.environ, {'HARNESS_DISK_DIR': '/a', 'HARNESS_STATE_DIR': '/b',
                                          'HARNESS_CPU_DIR': '/c'}):
            self.assertEqual(disk_ledger.disk_dir(), '/a')
            del os.environ['HARNESS_DISK_DIR']
            self.assertEqual(disk_ledger.disk_dir(), '/b/harness-disk')
            del os.environ['HARNESS_STATE_DIR']
            self.assertEqual(disk_ledger.disk_dir(), '/c/harness-disk')
            del os.environ['HARNESS_CPU_DIR']
            self.assertEqual(disk_ledger.disk_dir(), os.path.expanduser('~/.claude/harness-disk'))

    def test_claim_refused_when_other_sessions_claims_leave_less_than_warn(self):
        ledger = self.ledger()
        first = ledger.claim(DRIVE, 30 * GIB, '/p1', 'rsync -a a /mnt/e/a', session_id='s1', tool_use_id='t1')
        self.assertEqual(first['bytes'], 30 * GIB)
        self.assertEqual(first['drive'], DRIVE)
        self.assertFalse(first.get('refused'))
        # 100 free - 30 claimed - 50 warn = 20 GiB of room: 21 is refused, 20 is granted.
        refusal = ledger.claim(DRIVE, 21 * GIB, '/p2', 'cp -r b /mnt/e/b', session_id='s2', tool_use_id='t2')
        self.assertTrue(refusal['refused'])
        self.assertEqual((refusal['free'], refusal['claimed'], refusal['warn'], refusal['size']),
                         (100 * GIB, 30 * GIB, 50 * GIB, 21 * GIB))
        self.assertEqual(ledger.claimed(DRIVE), 30 * GIB)
        second = ledger.claim(DRIVE, 20 * GIB, '/p2', 'cp -r b /mnt/e/b', session_id='s2', tool_use_id='t2')
        self.assertEqual(second['bytes'], 20 * GIB)
        self.assertEqual(ledger.claimed(DRIVE), 50 * GIB)
        # Under disk_bulk_min_gib: passes with no claim.
        self.assertIsNone(ledger.claim(DRIVE, GIB - 1, '/p3', 'cp -r c /mnt/e/c'))
        self.assertEqual(ledger.claimed(DRIVE), 50 * GIB)

    def test_wsl_claim_must_also_fit_ext4(self):
        self.free = {'/mnt/c': 500 * GIB, '/': 100 * GIB}
        ledger = self.ledger(disk_trip_gib=20)
        first = ledger.claim('/mnt/c', 50 * GIB, '/p1', 'cp -r a /home/a', via='wsl')
        self.assertEqual(first['via'], 'wsl')
        # ext4: 100 free - 50 wsl claims - 20 trip = 30 GiB of room.
        refusal = ledger.claim('/mnt/c', 31 * GIB, '/p2', 'cp -r b /home/b', via='wsl')
        self.assertTrue(refusal['refused'])
        self.assertEqual((refusal['ext4_free'], refusal['ext4_claimed'], refusal['trip']),
                         (100 * GIB, 50 * GIB, 20 * GIB))
        self.assertFalse(ledger.claim('/mnt/c', 31 * GIB, '/p2', 'cp -r b /mnt/c/b').get('refused'))
        self.assertEqual(ledger.claimed('/mnt/c', via='wsl'), 50 * GIB)
        self.assertEqual(ledger.claimed('/mnt/c', via='ntfs'), 31 * GIB)

    def test_dead_pid_claim_dropped_at_next_event(self):
        ledger = self.ledger()
        self.procs[4242] = Process(77, 4242, 'S')
        claim = ledger.claim(DRIVE, 40 * GIB, '/p1', 'rsync -a a /mnt/e/a', pid=4242)
        self.assertEqual((claim['pid'], claim['start_time'], claim['boot_id']), (4242, 77, ledger.boot_id))
        self.clock.now += 10_000  # a bound claim does not expire with time
        self.assertEqual(ledger.claimed(DRIVE), 40 * GIB)
        self.assertTrue(ledger.claim(DRIVE, 40 * GIB, '/p2', 'cp -r b /mnt/e/b')['refused'])
        del self.procs[4242]
        self.assertEqual(ledger.claimed(DRIVE), 0)
        self.assertEqual(json.loads((self.dir / 'claims.json').read_text())['claims'], [])
        drops = [entry for entry in self.log() if entry['event'] == 'drop']
        self.assertEqual([(entry['id'], entry['reason']) for entry in drops], [(claim['id'], 'process gone')])
        # A reused pid (other start_time) is not the claim's process either.
        self.procs[4242] = Process(78, 4242, 'S')
        again = ledger.claim(DRIVE, 40 * GIB, '/p1', 'rsync -a a /mnt/e/a', pid=4242)
        self.procs[4242] = Process(99, 4242, 'S')
        self.assertEqual(ledger.claimed(DRIVE), 0)
        self.assertFalse(ledger.release(again['id']))

    def test_pending_claim_expires_after_grace_unless_bound_to_matching_process(self):
        ledger = self.ledger(disk_claim_grace_s=120)
        self.assertEqual(ledger.claimed(DRIVE), 0)
        self.assertEqual(self.scans, 0)  # no pending claim: no /proc scan
        lost = ledger.claim(DRIVE, 10 * GIB, '/p1', 'rsync -a a /mnt/e/lost', needle=['rsync', '/mnt/e/lost'])
        kept = ledger.claim(DRIVE, 10 * GIB, '/p1', 'rsync -a a /mnt/e/kept', needle=['rsync', '/mnt/e/kept'])
        self.assertIsNone(lost['pid'])
        self.clock.now += 120
        self.assertEqual(ledger.claimed(DRIVE), 20 * GIB)  # still within the grace
        self.assertGreater(self.scans, 0)
        self.procs[500] = Process(5, 500, 'R')
        self.procs[501] = Process(6, 501, 'R')
        self.cmds = {500: 'rsync -a a /mnt/e/kept', 501: 'rsync -a a /mnt/e/other'}
        self.clock.now += 1
        self.assertEqual(ledger.claimed(DRIVE), 10 * GIB)
        claims = ledger.status()['claims']
        self.assertEqual([(c['id'], c['pid'], c['start_time'], c['state']) for c in claims],
                         [(kept['id'], 500, 5, 'bound')])
        events = [(entry['event'], entry['id']) for entry in self.log()]
        self.assertIn(('bind', kept['id']), events)
        self.assertIn(('drop', lost['id']), events)
        self.clock.now += 10_000
        self.assertEqual(ledger.claimed(DRIVE), 10 * GIB)  # bound: lives as long as the process
        del self.procs[500]
        self.assertEqual(ledger.claimed(DRIVE), 0)

    def test_release_tool_keeps_background_and_bound_claims(self):
        ledger = self.ledger()
        kwargs = dict(session_id='s1', needle=['rsync', '/mnt/e/a'])
        ledger.claim(DRIVE, 10 * GIB, '/p1', 'rsync -a a /mnt/e/a', tool_use_id='t1', cmd_sha='abc', **kwargs)
        self.assertEqual(ledger.release_tool('s1', 't1', 'abc', True), [])
        self.assertEqual(ledger.claimed(DRIVE), 10 * GIB)
        self.assertEqual(len(ledger.release_tool('s1', 't1', 'abc', False)), 1)
        self.assertEqual(ledger.claimed(DRIVE), 0)
        # Fallback session_id + cmd_sha when the tool_use_id is not known.
        ledger.claim(DRIVE, 10 * GIB, '/p1', 'rsync -a a /mnt/e/a', cmd_sha='abc', **kwargs)
        self.assertEqual(ledger.release_tool('s2', None, 'abc', False), [])
        self.assertEqual(len(ledger.release_tool('s1', None, 'abc', False)), 1)
        # A process that still runs the command (bound at this event) keeps the claim.
        ledger.claim(DRIVE, 10 * GIB, '/p1', 'rsync -a a /mnt/e/a', tool_use_id='t3', cmd_sha='abc', **kwargs)
        self.procs[600] = Process(9, 600, 'R')
        self.cmds = {600: 'rsync -a a /mnt/e/a'}
        self.assertEqual(ledger.release_tool('s1', 't3', 'abc', False), [])
        self.assertEqual(ledger.claimed(DRIVE), 10 * GIB)

    def test_job_start_takes_over_pending_claim_and_release_frees_it(self):
        ledger = self.ledger()
        argv = ['rsync', '-a', 'src dir', '/mnt/e/dst']
        inner = disk_ledger.cmd_sha('rsync -a \'src dir\' /mnt/e/dst')
        pending = ledger.claim(DRIVE, 30 * GIB, '/p1', './hx cpu run -- rsync -a "src dir" /mnt/e/dst',
                               inner_sha=inner, wrapped=True, session_id='s1', tool_use_id='t1')
        self.procs[700] = Process(11, 700, 'S')
        calls = []
        taken = ledger.job_start('/p1', argv, 700, lambda a: calls.append(a))
        self.assertEqual(calls, [])  # same inner_sha: no assess needed
        self.assertEqual((taken['id'], taken['pid'], taken['start_time']), (pending['id'], 700, 11))
        self.assertEqual(ledger.claimed(DRIVE), 30 * GIB)  # taken over, not claimed twice
        self.clock.now += 10_000
        self.assertEqual(ledger.release_tool('s1', 't1', None, False), [])  # bound to the live wrapper
        self.assertEqual(ledger.claimed(DRIVE), 30 * GIB)
        self.assertTrue(ledger.release(taken['id']))
        self.assertEqual(ledger.claimed(DRIVE), 0)
        self.assertFalse(ledger.release(taken['id']))

        # Other inner_sha: same drive, wrapped and bytes within 1 percent is taken over as well.
        other = ledger.claim(DRIVE, 100 * GIB // 4, '/p1', './hx cpu run -- bash copy.sh', inner_sha='zz',
                             wrapped=True)
        found = {'drive': DRIVE, 'bytes': int(100 * GIB // 4 * 1.009)}
        self.assertEqual(ledger.job_start('/p1', argv, 700, lambda a: found)['id'], other['id'])
        self.assertTrue(ledger.release(other['id']))

        # No pending claim: assess sizes the job and the wrapper claims with its own pid.
        self.assertIsNone(ledger.job_start('/p1', ['make'], 700, lambda a: None))
        own = ledger.job_start('/p1', argv, 700, lambda a: {'drive': DRIVE, 'bytes': 40 * GIB})
        self.assertEqual((own['pid'], own['wrapped'], own['inner_sha'], own['bytes']),
                         (700, True, inner, 40 * GIB))
        refusal = ledger.job_start('/p2', argv, 700, lambda a: {'drive': DRIVE, 'bytes': 40 * GIB})
        self.assertTrue(refusal['refused'])
        self.assertEqual(refusal['claimed'], 40 * GIB)
        self.assertTrue(ledger.release(own['id']))
        self.assertEqual(ledger.claimed(DRIVE), 0)

    def test_two_processes_claiming_at_once_never_overgrant(self):
        # 100 GiB free, warn 50: room for exactly one 30 GiB claim.
        children = [subprocess.Popen([sys.executable, '-c', CHILD, str(HARNESS), str(self.dir), f'/p{n}'],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                    for n in range(8)]
        for child in children:
            child.stdin.write('go\n')
            child.stdin.flush()
        results = [child.communicate(timeout=60)[0].strip() for child in children]
        self.assertEqual([child.returncode for child in children], [0] * 8)
        self.assertEqual(sorted(results), ['granted'] + ['refused'] * 7)
        claims = json.loads((self.dir / 'claims.json').read_text())['claims']
        self.assertEqual([claim['bytes'] for claim in claims], [30 * GIB])


if __name__ == '__main__':
    unittest.main()
