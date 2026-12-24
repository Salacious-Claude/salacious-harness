#!/usr/bin/env python3
"""Tests for the Colab supervisor using a recording CLI on a temporary PATH."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import colab
import colab_job


@contextmanager
def project():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        executable = root / 'bin/colab'
        executable.parent.mkdir()
        executable.write_text(f'#!{sys.executable}\n' + '''\
import json
from pathlib import Path
import sys

args = sys.argv[1:]
with open('argv.jsonl', 'a') as calls:
    calls.write(json.dumps(args) + '\\n')
if Path('signed-out').exists():
    print('Not signed in to Colab', file=sys.stderr)
    sys.exit(2)
command = args[0]
if command == 'usage':
    print(Path('usage.txt').read_text(), end='')
elif command == 'exec' and Path('lost.txt').exists():
    # lost.txt: one line per exec, 'lost' = the client drops, else the reattach prints that job result
    lines = Path('lost.txt').read_text().splitlines()
    Path('lost.txt').write_text(''.join(line + '\\n' for line in lines[1:]))
    if lines and lines[0] == 'lost':
        print('RuntimeError: Connection was lost.', flush=True)
        sys.exit(1)
    if lines and lines[0] == 'timeout':
        print("ReadTimeout: HTTPSConnectionPool(host='x.colab.dev', port=443): Read timed out.", flush=True)
        sys.exit(1)
    if lines and lines[0] == 'odd':
        print('KeyError: odd', flush=True)
        sys.exit(1)
    if lines:
        print('HX-RC: ' + lines[0], flush=True)
    sys.exit(0)
elif command == 'drivemount' and Path('mount-fails.txt').exists() and Path('mount-fails.txt').read_text():
    # mount-fails.txt: one error line per drivemount call that fails; an empty file lets the next one succeed
    lines = Path('mount-fails.txt').read_text().splitlines()
    Path('mount-fails.txt').write_text(''.join(line + '\\n' for line in lines[1:]))
    print(lines[0], flush=True)
    sys.exit(1)
else:
    print(command + ' output', flush=True)
if command == 'drivemount' and Path('mount.txt').exists():
    print(Path('mount.txt').read_text(), flush=True)
    if Path('mount.txt').read_text() == 'read-stdin':
        print('stdin:' + repr(sys.stdin.readline()), flush=True)
if Path('failure.txt').exists() and Path('failure.txt').read_text() == command:
    sys.exit(1)
''', encoding='utf-8')
        executable.chmod(0o755)
        (root / 'usage.txt').write_text('Current balance: 200.00 compute units\nUsage rate: 0.00/hr\n')
        (root / 'job.py').write_text('print("job")\n')
        with patch.dict(os.environ, {'PATH': str(executable.parent)}):
            try:
                yield root
            finally:
                for argv in calls(root):
                    assert 'pay' not in argv and 'download' not in argv, argv


def calls(root):
    path = root / 'argv.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def running_job(root, *, now=None, pid=None, **options):
    now = time.time() if now is None else now
    job = colab.request('job.py', root=root, now=now, **options)
    job_id = job['id']
    colab.allow(job_id, root=root, now=now)
    with colab.edit_jobs(root, now=now) as ledger:
        row = ledger[job_id]
        consumed = colab.consume_approval(row, now=now)
        assert consumed
        row.update(status='running', started_at=now, supervisor_pid=os.getpid() if pid is None else pid)
    return job_id


class ColabJobTest(unittest.TestCase):
    def test_start_refused_without_approval_or_when_tripped_or_balance_under_floor(self):
        with project() as root:
            job_id = colab.request('job.py', root=root)['id']
            with self.assertRaises(colab.ColabError) as refused:
                colab_job.start(job_id, root=root)
            self.assertEqual(refused.exception.code, 3)

            colab.allow(job_id, root=root)
            colab.trip('test latch', root=root)
            with self.assertRaises(colab.ColabError) as refused:
                colab_job.start(job_id, root=root)
            self.assertEqual(refused.exception.code, 4)

            colab.resume(root)
            for sample in ('Current balance: 19.99 compute units\n', 'Current balance: unknown\n'):
                with self.subTest(sample=sample):
                    (root / 'usage.txt').write_text(sample)
                    with self.assertRaises(colab.ColabError) as refused:
                        colab_job.start(job_id, root=root)
                    self.assertEqual(refused.exception.code, 3)
                    self.assertIn('balance', str(refused.exception))
                    self.assertEqual(colab.jobs(root)[job_id]['status'], 'approved')

            (root / 'usage.txt').write_text('Current balance: 200.00 compute units\n')
            (root / 'job.py').write_text('print("changed")\n')
            with self.assertRaises(colab.ColabError) as refused:
                colab_job.start(job_id, root=root)
            self.assertEqual(refused.exception.code, 3)
            self.assertEqual(colab.jobs(root)[job_id]['status'], 'expired')

    def test_start_refused_while_another_job_runs(self):
        with project() as root:
            first = colab.request('job.py', root=root)['id']
            second = colab.request('job.py', root=root)['id']
            colab.allow(first, root=root)
            colab.allow(second, root=root)
            (root / 'usage.txt').write_text('Current balance: 20 compute units\nUsage rate: 0/hr\n')
            launch = Mock(return_value=SimpleNamespace(pid=os.getpid()))
            with patch.object(colab_job, 'subprocess', SimpleNamespace(Popen=launch, DEVNULL=subprocess.DEVNULL)):
                self.assertEqual(colab_job.start(first, root=root), 0)
                with self.assertRaises(colab.ColabError) as refused:
                    colab_job.start(second, root=root)
            self.assertEqual(refused.exception.code, 3)
            self.assertEqual(str(refused.exception), 'Another Colab job is running in this project')
            launch.assert_called_once_with(
                [sys.executable, str(Path(colab_job.__file__).resolve()), 'supervise', first],
                cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self.assertEqual(colab.jobs(root)[first]['status'], 'running')
            self.assertIsNone(colab.jobs(root)[first].get('approval'))
            self.assertEqual(colab.jobs(root)[second]['status'], 'approved')

    def test_supervise_runs_new_drivemount_exec_and_always_stops_vm(self):
        for failure in (None, 'new', 'drivemount', 'exec'):
            with self.subTest(failure=failure), project() as root:
                job_id = running_job(root, gpu='L4', cap_min=5, high_mem=True,
                                     env=['ARG=with space', 'OTHER=a=b'])
                session = ['-s', f'hx-{job_id}']
                commands = [
                    ['new', *session, '--gpu', 'L4', '--high-mem'],
                    ['drivemount', *session],
                    ['exec', *session, '-f', str(colab.state_dir(root) / job_id / colab_job.WRAPPER), '--timeout', '300',
                     '--env', 'ARG=with space', '--env', 'OTHER=a=b'],
                ]
                if failure:
                    (root / 'failure.txt').write_text(failure)
                    commands = commands[:1 + ['new', 'drivemount', 'exec'].index(failure)]
                self.assertEqual(colab_job.supervise(job_id, root=root), 1 if failure else 0)
                self.assertEqual(calls(root), commands + [['stop', *session]])
                self.assertEqual(colab.jobs(root)[job_id]['status'], 'failed' if failure else 'done')
                log = (colab.state_dir(root) / job_id / 'log.txt').read_text()
                self.assertIn(f'{failure or "exec"} output\n', log)

    def test_drivemount_failure_text_fails_job_before_exec(self):
        # DEMO 2026-12-03: colab drivemount exits 0 after "ValueError: mount failed"
        with project() as root:
            job_id = running_job(root)
            (root / 'mount.txt').write_text('ValueError: mount failed')
            self.assertEqual(colab_job.supervise(job_id, root=root), 1)
            self.assertEqual([argv[0] for argv in calls(root)], ['new', 'drivemount', 'stop'])
            self.assertEqual(colab.jobs(root)[job_id]['status'], 'failed')
            log = (colab.state_dir(root) / job_id / 'log.txt').read_text()
            self.assertIn('drive-ok', log)
            self.assertIn('Drive mount failed', log)
            self.assertFalse((colab.state_dir(root) / job_id / colab.DRIVE_FIFO).exists())

    def test_drive_ok_presses_enter_for_waiting_mount(self):
        import threading
        with project() as root:
            job_id = running_job(root)
            (root / 'mount.txt').write_text('read-stdin')
            fifo = colab.state_dir(root) / job_id / colab.DRIVE_FIFO

            def confirm():
                for _ in range(200):
                    if fifo.exists():
                        try:
                            colab.drive_ok(job_id, root=root)
                            return
                        except colab.ColabError:
                            pass
                    time.sleep(0.02)
            helper = threading.Thread(target=confirm)
            helper.start()
            self.assertEqual(colab_job.supervise(job_id, root=root), 0)
            helper.join()
            log = (colab.state_dir(root) / job_id / 'log.txt').read_text()
            self.assertIn("stdin:'\\n'", log)
            with self.assertRaises(colab.ColabError):
                colab.drive_ok(job_id, root=root)

    def test_drive_alert_only_when_mount_asks_for_sign_in(self):
        # DEMO 2026-12-03: owner chose "Smarter alert + docs"
        for text, alerted in (('Mounted at /content/drive', False),
                              ('Go to this URL: https://accounts.google.com/o/oauth2/auth?x', True)):
            with project() as root:
                job_id = running_job(root)
                (root / 'mount.txt').write_text(text)
                with patch('spend_guard.send_alert') as alert:
                    self.assertEqual(colab_job.supervise(job_id, root=root), 0)
                texts = [c.args[1] for c in alert.call_args_list]
                self.assertEqual(any('Drive sign-in' in t for t in texts), alerted, texts)
                log = (colab.state_dir(root) / job_id / 'log.txt').read_text()
                self.assertEqual('Drive asks for sign-in' in log, alerted, log)

    def test_no_drive_skips_drivemount(self):
        with project() as root:
            job_id = running_job(root, no_drive=True)
            self.assertEqual(colab_job.supervise(job_id, root=root), 0)
            self.assertEqual([argv[0] for argv in calls(root)], ['new', 'exec', 'stop'])

    def test_time_cap_stops_job_and_trips_latch(self):
        with project() as root:
            now = 1000
            job_id = running_job(root, cap_min=1, now=now)
            child = Mock()
            child.poll.return_value = None

            def run(argv, **kwargs):
                result = subprocess.run(argv, **kwargs)
                return child if argv[1] == 'exec' else result

            def wait(delay):
                nonlocal now
                now += delay

            with patch('spend_guard.send_alert', side_effect=RuntimeError('alert unavailable')) as alert:
                self.assertEqual(colab_job.supervise(job_id, root=root, run=run, clock=lambda: now, wait=wait), 1)
            child.terminate.assert_called_once_with()
            self.assertEqual(colab.jobs(root)[job_id]['status'], 'cap_stopped')
            self.assertTrue(colab.tripped(root))
            # the cap alert once, last (a Drive sign-in alert comes only when the mount asks for one)
            texts = [c.args[1] for c in alert.call_args_list]
            self.assertEqual(sum('reached its time cap' in t for t in texts), 1)
            self.assertIn('reached its time cap', texts[-1])
            self.assertEqual(calls(root)[-1], ['stop', '-s', f'hx-{job_id}'])

    def test_lost_exec_connection_reattaches_instead_of_stopping_vm(self):
        # bug 20261203-171107: 'RuntimeError: Connection was lost.' stopped the VM of a healthy job
        for script, status, code in ((['lost', 'lost', '0'], 'done', 0), (['lost', '1'], 'failed', 1),
                                     (['lost', ''], 'failed', 1)):
            with self.subTest(script=script), project() as root:
                job_id = running_job(root, no_drive=True)
                (root / 'lost.txt').write_text(''.join(line + '\n' for line in script))
                with patch.object(colab_job, 'REATTACH_PAUSE_S', 0):
                    self.assertEqual(colab_job.supervise(job_id, root=root), code)
                self.assertEqual(colab.jobs(root)[job_id]['status'], status)
                directory = colab.state_dir(root) / job_id
                reattach = ['exec', '-s', f'hx-{job_id}', '-f', str(directory / colab_job.REATTACH), '--timeout', '0']
                self.assertEqual(calls(root)[2:], [reattach] * (len(script) - 1) + [['stop', '-s', f'hx-{job_id}']])
                wrapper = (directory / colab_job.WRAPPER).read_text()
                self.assertIn("print(\"job\")", wrapper)
                namespace = {}
                exec(compile(wrapper, 'w', 'exec'), namespace)
                self.assertEqual(namespace['_hx_rc'], 0)

    def test_reattach_timeout_or_odd_failure_never_fails_a_live_job(self):
        # bug 20261211-153448: a ReadTimeout on reattach 'gave no job result' and failed a job still running
        for script, status in ((['lost', 'timeout', 'timeout', '0'], 'done'), (['lost', 'odd', 'timeout', 'odd', '0'], 'done'),
                               (['lost'] + ['odd'] * 3, 'failed')):
            with self.subTest(script=script), project() as root:
                job_id = running_job(root, no_drive=True)
                (root / 'lost.txt').write_text(''.join(line + '\n' for line in script))
                with patch.object(colab_job, 'REATTACH_MAX', 3), patch.object(colab_job, '_alert'):
                    colab_job.supervise(job_id, root=root, wait=lambda s: None)
                self.assertEqual(colab.jobs(root)[job_id]['status'], status)
                self.assertEqual(sum(c[0] == 'exec' for c in calls(root)), len(script))

    def test_drive_mount_timeout_is_retried_on_the_same_vm(self):
        # bug 20261207-071530: 'TimeoutError: Timeout waiting for reply' after drive-ok failed the job at once
        timeout = 'TimeoutError: Timeout waiting for reply'
        for fails, status in (([timeout, timeout], 'done'), ([timeout] * 3, 'failed'),
                              (['ValueError: mount failed'], 'failed')):
            with self.subTest(fails=fails), project() as root:
                job_id = running_job(root)
                (root / 'mount-fails.txt').write_text(''.join(line + '\n' for line in fails))
                with patch.object(colab_job, 'MOUNT_RETRY_PAUSE_S', 0):
                    colab_job.supervise(job_id, root=root)
                self.assertEqual(colab.jobs(root)[job_id]['status'], status)
                mounts = [c for c in calls(root) if c[0] == 'drivemount']
                self.assertEqual(len(mounts), min(len(fails) + 1, colab_job.MOUNT_TRIES)
                                 if fails[0] == timeout else 1)
                self.assertEqual(sum(c[0] == 'new' for c in calls(root)), 1)
                self.assertEqual(any(c[0] == 'exec' for c in calls(root)), status == 'done')

    def test_many_link_drops_never_end_a_healthy_job(self):
        # bug 20261207-063252: 10 drops over the whole job marked a healthy job failed and stopped its VM
        reattach = lambda job_id: ['exec', '-s', f'hx-{job_id}', '-f',
                                   str(colab.state_dir(root) / job_id / colab_job.REATTACH), '--timeout', '0']
        # a reattach that held the link resets the count: 12 drops, then the job result
        with project() as root:
            job_id = running_job(root, no_drive=True)
            (root / 'lost.txt').write_text('lost\n' * 13 + '0\n')
            with patch.object(colab_job, 'REATTACH_PAUSE_S', 0), patch.object(colab_job, 'REATTACH_HELD_S', 0), \
                    patch.object(colab_job, '_alert') as alert:
                self.assertEqual(colab_job.supervise(job_id, root=root), 0)
            self.assertEqual(colab.jobs(root)[job_id]['status'], 'done')
            self.assertEqual(calls(root)[2:], [reattach(job_id)] * 13 + [['stop', '-s', f'hx-{job_id}']])
            self.assertFalse(any('dropped' in c.args[1] for c in alert.call_args_list))
        # quick drops in a row: alert the owner once, keep retrying slowly, never mark it failed
        with project() as root:
            job_id = running_job(root, no_drive=True)
            (root / 'lost.txt').write_text('lost\n' * 6 + '0\n')
            pauses = []
            with patch.object(colab_job, 'REATTACH_MAX', 2), patch.object(colab_job, 'REATTACH_HELD_S', 10 ** 6), \
                    patch.object(colab_job, '_alert') as alert:
                self.assertEqual(colab_job.supervise(job_id, root=root, wait=pauses.append), 0)
            self.assertEqual(colab.jobs(root)[job_id]['status'], 'done')
            self.assertEqual(sum('dropped 2 times in a row' in c.args[1] for c in alert.call_args_list), 1)
            # drops 1-2 pause 30 s; from the second drop in a row on, retries wait the slow pause
            self.assertEqual(pauses.count(colab_job.REATTACH_PAUSE_S), 1)
            self.assertEqual(pauses.count(colab_job.REATTACH_SLOW_PAUSE_S), 4)

    def test_stop_and_sweep_clear_running_jobs_while_signed_out(self):
        with project() as root:
            manual = running_job(root)
            (root / 'signed-out').touch()
            self.assertEqual(colab_job.stop(manual, root=root), 0)
            self.assertEqual(colab.jobs(root)[manual]['status'], 'stopped')
            self.assertEqual(colab.jobs(root)[manual]['stop_reason'], 'stopped by ./hx colab stop')
            orphan = running_job(root, pid=0)
            with patch.object(colab, 'tripped', return_value=True):
                colab_job.sweep(root=root)
            self.assertEqual(colab.jobs(root)[orphan]['status'], 'stopped')
            self.assertEqual(colab.jobs(root)[orphan]['stop_reason'], 'the Colab guard is tripped')
            self.assertEqual(calls(root), [['stop', '-s', f'hx-{job_id}'] for job_id in (manual, orphan)])


if __name__ == '__main__':
    unittest.main()
