#!/usr/bin/env python3
"""Regression tests for the Colab supervisor's CU floor watch and sweep."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import subprocess
import unittest
from unittest.mock import Mock, patch

from test_colab_job import calls, colab, colab_job, project, running_job


class ColabJobWatchTest(unittest.TestCase):
    def test_cu_floor_stops_job_before_balance_is_used_up(self):
        with project() as root:
            now = 1000
            job_id = running_job(root, now=now, cap_min=5, no_drive=True)
            # At 2 CU per poll, only the two-poll projection drops below 20 CU.
            (root / 'usage.txt').write_text('Current balance: 23 compute units\nUsage rate: 120/hr\n')
            child = Mock()
            child.poll.return_value = None

            def run(argv, **kwargs):
                result = subprocess.run(argv, **kwargs)
                return child if argv[1] == 'exec' else result

            def wait(delay):
                nonlocal now
                now += delay

            with patch('spend_guard.send_alert') as alert:
                self.assertEqual(
                    colab_job.supervise(job_id, root=root, run=run, clock=lambda: now, wait=wait), 1,
                )

            child.terminate.assert_called_once_with()
            job = colab.jobs(root)[job_id]
            self.assertEqual(job['status'], 'floor_stopped')
            self.assertEqual(job['finished_at'], 1060)
            self.assertTrue(colab.tripped(root))
            alert.assert_called_once()
            self.assertEqual(calls(root)[-2:], [['usage'], ['stop', '-s', f'hx-{job_id}']])

    def test_sweep_stops_running_job_with_dead_supervisor_and_is_silent_without_jobs(self):
        with project() as root:
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                colab_job.sweep(root=root)
            self.assertEqual(stdout.getvalue(), '')
            self.assertEqual(stderr.getvalue(), '')
            self.assertEqual(calls(root), [])

            now = 1000
            pid = 43210
            job_id = running_job(root, now=now, pid=pid)
            # DEMO 20261207-112905: a dead supervisor (machine restart) is restarted in reattach mode, never stopped
            launch = Mock(side_effect=lambda job, where, *extra: Mock(pid=50000 + len(launch.call_args_list)))
            with patch.object(colab_job.os, 'kill', side_effect=ProcessLookupError) as kill, \
                    patch.object(colab_job, '_alert') as alert:
                colab_job.sweep(root=root, clock=lambda: now, launch=launch)
            kill.assert_called_with(pid, 0)
            launch.assert_called_once_with(job_id, root, '--reattach')
            row = colab.jobs(root)[job_id]
            self.assertEqual((row['status'], row['supervisor_pid'], row['supervisor_restarts']), ('running', 50001, 1))
            self.assertEqual(calls(root), [])
            log = (colab.state_dir(root) / job_id / 'log.txt').read_text()
            self.assertIn('supervisor pid 43210 is gone', log)
            self.assertIn('restarted', alert.call_args.args[1])
            # one that keeps dying is stopped after SUPERVISOR_RESTARTS restarts, with the cause logged
            with patch.object(colab_job.os, 'kill', side_effect=ProcessLookupError), \
                    patch.object(colab_job, '_alert') as alert:
                for _ in range(colab_job.SUPERVISOR_RESTARTS):
                    colab_job.sweep(root=root, clock=lambda: now, launch=launch)
            self.assertEqual(launch.call_count, colab_job.SUPERVISOR_RESTARTS)
            row = colab.jobs(root)[job_id]
            self.assertEqual(row['status'], 'stopped')
            self.assertIn('supervisor died', row['stop_reason'])
            self.assertEqual(calls(root), [['stop', '-s', f'hx-{job_id}']])
            self.assertIn(f'Colab job {job_id} stopped: its supervisor died', 
                          (colab.state_dir(root) / job_id / 'log.txt').read_text())
            alert.assert_called()

    def test_restarted_supervisor_only_reattaches_to_the_running_job(self):
        with project() as root:
            job_id = running_job(root, no_drive=True)
            directory = colab.state_dir(root) / job_id
            directory.mkdir(parents=True, exist_ok=True)
            (directory / colab_job.REATTACH).write_text('print(1)\n')
            (root / 'lost.txt').write_text('0\n')
            self.assertEqual(colab_job.supervise(job_id, root=root, reattach=True), 0)
            self.assertEqual(colab.jobs(root)[job_id]['status'], 'done')
            self.assertEqual([argv[0] for argv in calls(root)], ['exec', 'stop'])
            self.assertIn(str(directory / colab_job.REATTACH), calls(root)[0])

if __name__ == '__main__':
    unittest.main()
