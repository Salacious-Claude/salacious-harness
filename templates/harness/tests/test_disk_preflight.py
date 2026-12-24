#!/usr/bin/env python3
"""Exercise the bulk-write pre-flight with a fake mount table, statvfs, du runner and stat, and a
real ledger in a temporary directory. Never touches ~/.claude/harness-disk and runs no subprocess."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

HARNESS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARNESS))
import disk_ledger  # noqa: E402
import disk_preflight  # noqa: E402

GIB = disk_preflight.GIB
HOST = '/mnt/e'
ENV = {'WSL_DISTRO_NAME': 'Ubuntu', 'HOME': '/home/u'}
MOUNTS = [('/', 'ext4'), ('/mnt/e', '9p'), ('/mnt/d', '9p'), ('/dev/shm', 'tmpfs'), ('/net', 'nfs4')]
CONFIG = {'disk_warn_gib': 50, 'disk_trip_gib': 20}
RSYNC = 'rsync -a /data/src /home/u/dst'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class Runner:
    """Fake subprocess.run for du: one line per path, each of self.size bytes."""

    def __init__(self, size=0):
        self.size, self.calls, self.fail, self.code = size, [], False, 0

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.fail:
            raise subprocess.TimeoutExpired(argv, kwargs.get('timeout'))
        paths = argv[argv.index('--') + 1:]
        return SimpleNamespace(returncode=self.code, stdout=''.join(f'{self.size}\t{p}\n' for p in paths))


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='disk-preflight-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state'
        self.free = {HOST: 103 * GIB, '/mnt/d': 55 * GIB, '/': 467 * GIB}
        self.run = Runner()
        self.mount_reads = 0
        self.ledgers = 0

    def statvfs(self, path):
        blocks = self.free[path] // 4096
        return SimpleNamespace(f_bavail=blocks, f_bfree=blocks, f_frsize=4096)

    def mounts(self):
        self.mount_reads += 1
        return list(MOUNTS)

    @staticmethod
    def stat(path):
        return SimpleNamespace(st_dev=2 if path.startswith('/mnt/') else 1)

    def ledger(self):
        self.ledgers += 1
        return disk_ledger.Ledger(self.root / f'harness-disk-{self.ledgers}', CONFIG, statvfs=self.statvfs,
                                  cmdlines=dict, clock=lambda: 1_000_000.0)

    def assess(self, command, cwd='/home/u', env=ENV):
        return disk_preflight.assess(command, cwd, env, CONFIG, self.statvfs, self.run, HOST,
                                     mounts=self.mounts, stat=self.stat)

    def check(self, command, ledger, env=ENV, **extra):
        return disk_preflight.check(command, '/home/u', env, CONFIG, self.statvfs, self.run, HOST, ledger,
                                    str(self.state), project='/p', session_id='s1', mounts=self.mounts,
                                    stat=self.stat, **extra)

    def test_rsync_into_wsl_refused_with_numbers_against_host_drive_and_claims(self):
        ledger = self.ledger()
        other = ledger.claim(HOST, 10 * GIB, '/other', 'rsync -a a /mnt/e/b', via='ntfs', session_id='s0')
        self.assertEqual(other['bytes'], 10 * GIB)
        self.run.size = 60 * GIB
        deny, claim = self.check(RSYNC, ledger, tool_use_id='t1')
        self.assertIsNone(claim)
        for part in ('rsync of 60.0 GiB', 'to /home/u/dst', 'Drive /mnt/e', 'free 103.0 GiB',
                     'other live claims 10.0 GiB', 'warn level 50.0 GiB', 'free after 33.0 GiB',
                     'free 17.0 GiB on /mnt/e', 'another drive', '`! ./hx disk allow-copy`'):
            self.assertIn(part, deny)
        self.assertNotIn('HX_COPY_GIB', deny)
        self.assertEqual(ledger.claimed(HOST), 10 * GIB)

        self.run.size = 30 * GIB
        deny, claim = self.check(RSYNC, ledger, tool_use_id='t2')
        self.assertIsNone(deny)
        self.assertEqual((claim['drive'], claim['via'], claim['bytes'], claim['forced'], claim['tool_use_id']),
                         (HOST, 'wsl', 30 * GIB, False, 't2'))
        self.assertEqual(claim['needle'], ['rsync', '/home/u/dst'])
        self.assertEqual(claim['cmd_sha'], disk_ledger.cmd_sha(RSYNC))
        self.assertEqual(ledger.claimed(HOST), 40 * GIB)

        self.run.size = 3 * GIB
        commands = {
            'rsync -a --exclude .git /data/src /home/u/dst': 'rsync',
            'cp -a /data/src /home/u/dst': 'cp -r',
            'cp -R /data/src /home/u/dst': 'cp -r',
            'mv /mnt/e/big /home/u/dst': 'mv',
            'tar xzf /data/a.tgz -C /home/u/dst': 'tar x',
            'unzip /data/a.zip -d /home/u/dst': 'unzip',
            '7z x /data/a.7z -o/home/u/dst': '7z x',
            'dd if=/dev/zero of=/home/u/dst bs=1M count=2048': 'dd',
            'wget -O /home/u/dst https://example.org/y': 'wget',
            'curl -L -o /home/u/dst https://example.org/y': 'curl',
            'hf download org/model --local-dir /home/u/dst': 'hf download',
            'huggingface-cli download org/model --local-dir /home/u/dst': 'hf download',
            'bash -c "rsync -a /data/src /home/u/dst"': 'rsync',
            'nohup nice -n 10 env FOO=1 rsync -a /data/src /home/u/dst': 'rsync',
            'cd /x && time rsync -a /data/src /home/u/dst': 'rsync',
        }
        unknown = ('wget', 'curl', 'hf download')
        for command, kind in commands.items():
            with self.subTest(command=command):
                found = self.assess(command)
                self.assertEqual((found['kind'], found['destination'], found['drive'], found['via']),
                                 (kind, '/home/u/dst', HOST, 'wsl'))
                self.assertFalse(found['wrapped'])
                size = None if kind in unknown else 2 * GIB if kind == 'dd' else 3 * GIB
                self.assertEqual(found['size'], size)

        with self.subTest('mv on one filesystem is a rename'):
            self.run.calls.clear()
            self.assertIsNone(self.assess('mv /home/u/a /home/u/b'))
            self.assertEqual(self.run.calls, [])
        for command in ('ls -la /home', 'git status', 'python3 train.py --out /home/u/dst'):
            with self.subTest('non-bulk costs no parse and no subprocess', command=command):
                self.run.calls.clear()
                self.mount_reads = 0
                self.assertIsNone(self.assess(command))
                self.assertEqual(self.check(command, ledger), (None, None))
                self.assertEqual((self.run.calls, self.mount_reads), ([], 0))
        for command in ('cp a.txt /home/u/b.txt', 'tar czf /home/u/out.tgz /data/src', 'curl https://example.org/y'):
            with self.subTest('not a bulk write', command=command):
                self.run.calls.clear()
                self.assertIsNone(self.assess(command))
                self.assertEqual(self.run.calls, [])

    def test_wrapped_cpu_run_script_file_is_read(self):
        work = self.root / 'work'
        work.mkdir()
        (work / 'job.sh').write_text('#!/bin/bash\n# copy the set\nset -e\n' + RSYNC + '\n')
        self.run.size = 7 * GIB
        found = self.assess('./hx cpu run bash job.sh', cwd=str(work))
        self.assertEqual((found['kind'], found['destination'], found['drive'], found['via'], found['size']),
                         ('rsync', '/home/u/dst', HOST, 'wsl', 7 * GIB))
        self.assertTrue(found['wrapped'])
        self.assertEqual(found['inner_sha'], sha('bash job.sh'))
        self.assertEqual(found['inner_sha'], disk_ledger.cmd_sha('bash job.sh'))
        argv, kwargs = self.run.calls[0]
        self.assertEqual(argv, ['du', '-s', '--apparent-size', '-B1', '--', '/data/src'])
        self.assertEqual(kwargs['timeout'], 10)

        with self.subTest('the wrapper argv gives the same inner_sha'):
            own = self.assess(['bash', 'job.sh'], cwd=str(work))
            self.assertEqual((own['kind'], own['inner_sha'], own['wrapped']), ('rsync', sha('bash job.sh'), False))
        with self.subTest('gpu run options and a script named directly'):
            gpu = self.assess('HX_COPY_GIB=9 ./hx gpu run --vram 8 -- ./job.sh', cwd=str(work))
            self.assertEqual((gpu['kind'], gpu['wrapped'], gpu['inner_sha'], gpu['size']),
                             ('rsync', True, sha('./job.sh'), 7 * GIB))
        with self.subTest('a script over 64 KB is not read'):
            (work / 'big.sh').write_text(RSYNC + '\n' + '#' * (64 * 1024))
            self.run.calls.clear()
            self.assertIsNone(self.assess('./hx cpu run bash big.sh', cwd=str(work)))
            self.assertEqual(self.run.calls, [])

    def test_script_variables_are_expanded_in_the_destination(self):
        work = self.root / 'work'
        work.mkdir()
        (work / 'mirror.sh').write_text('#!/bin/bash\nROOT="/home/u/build"\nMIRROR="${ROOT}/Game"\n'
                                        'NAMED="${UNSET:-fallback}"\nrsync -r /data/src "${MIRROR}/a.uproject"\n')
        self.run.size = 3 * GIB
        found = self.assess('bash mirror.sh', cwd=str(work))
        self.assertEqual(found['destination'], '/home/u/build/Game/a.uproject')
        with self.subTest('an unknown name stays as written and a default is used'):
            scan = disk_preflight._Scan(str(work), ENV, os.stat)
            self.assertEqual(scan.expand('$NOPE/${NOPE2:-d}/x'), '$NOPE/d/x')

    def test_script_dir_assignments_resolve_statically(self):
        work = self.root / 'work'
        (work / 'tools').mkdir(parents=True)
        (work / 'tools' / 'b.sh').write_text(
            '#!/bin/bash\nSCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            'REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"\nM="/home/u/m"\n'
            'rsync -r "${REPO_ROOT}/a.txt" "${M}/a.txt"\n')
        self.run.size = 11 * 1024 * 1024
        found = self.assess('bash tools/b.sh', cwd=str(work))
        self.assertEqual(found['size'], 11 * 1024 * 1024)
        self.assertEqual(self.run.calls[-1][0][-1], str(work.resolve() / 'a.txt'))
        with self.subTest('a cd to something unknown stays unresolved'):
            scan = disk_preflight._Scan(str(work), ENV, os.stat)
            self.assertIsNone(scan.static_dir('$(cd "$(mktemp -d)" && pwd)'))

    def test_ntfs_destination_checked_against_its_own_drive(self):
        self.free[HOST] = 400 * GIB
        ledger = self.ledger()
        command = 'cp -r /data/src /mnt/d/dst'
        self.run.size = 10 * GIB
        found = self.assess(command)
        self.assertEqual((found['kind'], found['destination'], found['drive'], found['via']),
                         ('cp -r', '/mnt/d/dst', '/mnt/d', 'ntfs'))
        deny, claim = self.check(command, ledger)
        self.assertIsNone(claim)
        for part in ('cp -r of 10.0 GiB', 'Drive /mnt/d', 'free 55.0 GiB', 'other live claims 0.0 GiB',
                     'free after 45.0 GiB', 'free 5.0 GiB on /mnt/d'):
            self.assertIn(part, deny)
        self.assertNotIn('/mnt/e', deny)

        self.run.size = 4 * GIB
        deny, claim = self.check(command, ledger)
        self.assertIsNone(deny)
        self.assertEqual((claim['drive'], claim['via'], claim['bytes']), ('/mnt/d', 'ntfs', 4 * GIB))
        self.assertEqual((ledger.claimed('/mnt/d'), ledger.claimed(HOST)), (4 * GIB, 0))

        self.run.size = 900 * GIB
        for command in ('rsync -a /data/src /dev/shm/dst', 'cp -r /data/src /net/share/dst'):
            with self.subTest('tmpfs and network mounts are not checked', command=command):
                self.run.calls.clear()
                self.assertIsNone(self.assess(command))
                self.assertEqual(self.check(command, ledger), (None, None))
                self.assertEqual(self.run.calls, [])

    def test_unknown_size_download_needs_150_gib_free_or_hx_copy_gib(self):
        wget = 'wget -P /home/u/models https://example.org/big.bin'
        found = self.assess(wget)
        self.assertEqual((found['kind'], found['size'], found['drive'], found['via']), ('wget', None, HOST, 'wsl'))

        self.free[HOST] = 160 * GIB
        deny, claim = self.check(wget, self.ledger())
        self.assertIsNone(deny)
        self.assertEqual((claim['bytes'], claim['drive'], claim['forced']), (20 * GIB, HOST, False))
        self.assertEqual(self.run.calls, [])

        self.free[HOST] = 149 * GIB
        deny, claim = self.check(wget, self.ledger())
        self.assertIsNone(claim)
        for part in ('wget of unknown size', 'Drive /mnt/e', 'free 149.0 GiB', 'needs 150.0 GiB free',
                     'free 1.0 GiB on /mnt/e', 'another drive', 'HX_COPY_GIB=<n>', '`! ./hx disk allow-copy`'):
            self.assertIn(part, deny)

        with self.subTest('HX_COPY_GIB as an env prefix is a size that goes through the grant rule'):
            self.assertEqual(self.assess('HX_COPY_GIB=30 ' + wget)['size'], 30 * GIB)
            deny, claim = self.check('HX_COPY_GIB=30 ' + wget, self.ledger())
            self.assertIsNone(deny)
            self.assertEqual(claim['bytes'], 30 * GIB)
        with self.subTest('HX_COPY_GIB from the environment'):
            deny, claim = self.check(wget, self.ledger(), env=dict(ENV, HX_COPY_GIB='30'))
            self.assertIsNone(deny)
            self.assertEqual(claim['bytes'], 30 * GIB)
        with self.subTest('a declared size that does not fit is refused, not an escape'):
            deny, claim = self.check('HX_COPY_GIB=120 ' + wget, self.ledger())
            self.assertIsNone(claim)
            self.assertIn('wget of 120.0 GiB', deny)
            self.assertIn('free 21.0 GiB on /mnt/e', deny)
        for name, setup in (('du timed out', lambda: setattr(self.run, 'fail', True)),
                            ('du failed', lambda: setattr(self.run, 'code', 1))):
            with self.subTest(name):
                self.run.fail, self.run.code, self.run.size = False, 0, 5 * GIB
                setup()
                self.assertIsNone(self.assess(RSYNC)['size'])
                self.free[HOST] = 149 * GIB
                deny, claim = self.check(RSYNC, self.ledger())
                self.assertIsNone(claim)
                self.assertIn('rsync of unknown size', deny)
                self.free[HOST] = 160 * GIB
                deny, claim = self.check(RSYNC, self.ledger())
                self.assertIsNone(deny)
                self.assertEqual(claim['bytes'], 20 * GIB)

    def test_owner_allow_copy_marker_passes_once_and_model_invocation_is_detected(self):
        marker = self.state / 'disk_allow_copy.json'
        self.free[HOST] = 60 * GIB
        ledger = self.ledger()
        self.run.size = 30 * GIB
        deny, claim = self.check(RSYNC, ledger, now=1000.0)
        self.assertIn('rsync of 30.0 GiB', deny)

        self.assertEqual(disk_preflight.allow_copy(str(self.state), 999, now=1000.0)['minutes'], 60)
        record = disk_preflight.allow_copy(str(self.state), 10, now=1000.0)
        self.assertEqual((record['minutes'], record['until']), (10, 1600.0))
        self.assertTrue(marker.exists())

        self.run.size = 2 * GIB  # passes by itself: the marker is not used up
        deny, small = self.check(RSYNC, ledger, now=1010.0)
        self.assertIsNone(deny)
        self.assertFalse(small['forced'])
        self.assertTrue(marker.exists())

        self.run.size = 30 * GIB
        deny, claim = self.check(RSYNC, ledger, now=1060.0)
        self.assertIsNone(deny)
        self.assertEqual((claim['forced'], claim['bytes'], claim['drive']), (True, 30 * GIB, HOST))
        self.assertFalse(marker.exists())
        deny, claim = self.check(RSYNC, ledger, now=1070.0)
        self.assertIsNone(claim)
        self.assertIn('allow-copy', deny)

        with self.subTest('an expired marker lets nothing through'):
            disk_preflight.allow_copy(str(self.state), 10, now=1000.0)
            deny, claim = self.check(RSYNC, ledger, now=1601.0)
            self.assertIsNone(claim)
            self.assertIsNotNone(deny)
        with self.subTest('consume is single-use'):
            disk_preflight.allow_copy(str(self.state), None, now=1000.0)
            self.assertTrue(disk_preflight.consume(str(self.state), now=1001.0))
            self.assertFalse(disk_preflight.consume(str(self.state), now=1002.0))
        with self.subTest('an unknown size below the floor passes once with the marker'):
            wget = 'wget -P /home/u/models https://example.org/big.bin'
            disk_preflight.allow_copy(str(self.state), 10, now=1000.0)
            deny, claim = self.check(wget, self.ledger(), now=1001.0)
            self.assertIsNone(deny)
            self.assertEqual((claim['forced'], claim['bytes']), (True, 20 * GIB))
            self.assertFalse(marker.exists())

        def bash(command):
            return {'tool_name': 'Bash', 'tool_input': {'command': command}, 'cwd': '/p'}

        def write(tool, path):
            return {'tool_name': tool, 'tool_input': {'file_path': path}, 'cwd': '/p'}

        owner = {
            './hx disk allow-copy': True,
            './hx disk allow-copy --min 30': True,
            'cd /p && ./hx disk cap on': True,
            'python3 .claude/harness/harness.py disk cap off': True,
            'bash -c "./hx disk allow-copy"': True,
            './hx disk': False,
            './hx disk cap': False,
            'git commit -m "document ./hx disk allow-copy"': False,
        }
        for command, expected in owner.items():
            with self.subTest(owner_command=command):
                self.assertIs(disk_preflight.owner_command(bash(command)), expected)
        self.assertIs(disk_preflight.owner_command(write('Write', '/p/hx disk allow-copy')), False)

        forged = [
            (write('Write', '.claude/harness/state/disk_allow_copy.json'), True),
            (write('Edit', '/home/u/.claude/harness-disk/config.json'), True),
            (write('Write', '/p/notes.md'), False),
            (bash('echo {} > .claude/harness/state/disk_allow_copy.json'), True),
            (bash('rm -rf ~/.claude/harness-disk'), True),
            (bash("python3 -c \"open('/home/u/.claude/harness-disk/config.json', 'w').write('{}')\""), True),
            (bash('cat ~/.claude/harness-disk/disk.log'), False),
            (bash('ls -l .claude/harness/state/disk_allow_copy.json'), False),
            (bash('rm -rf build'), False),
        ]
        for payload, expected in forged:
            with self.subTest(state_write_forged=payload['tool_input']):
                self.assertIs(disk_preflight.state_write_forged(payload), expected)


if __name__ == '__main__':
    unittest.main()
