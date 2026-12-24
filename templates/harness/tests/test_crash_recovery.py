"""Standalone crash recovery tests with temporary project state."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crash_recovery import boot_id, detect, lost_work, mark_interrupted, note, stored


class CrashRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.state = self.base / 'state'
        self.runs = self.state / 'route' / 'runs'
        env = patch.dict('os.environ', {'HARNESS_STATE_DIR': str(self.state)})
        env.start()
        self.addCleanup(env.stop)

    def write_run(self, run_id, report):
        path = self.runs / run_id / 'report.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(report), encoding='utf-8')
        return path

    def read_json(self, path):
        return json.loads(path.read_text(encoding='utf-8'))

    def test_same_boot_id_reports_nothing(self):
        kernel = self.base / 'boot_id'
        self.assertEqual(boot_id(kernel), '')
        self.assertIsNone(detect(self.state, boot_id(kernel), 'busy', {}, now=5))
        self.assertFalse(self.state.exists())
        kernel.write_text('boot-a\n', encoding='utf-8')
        self.assertEqual(boot_id(kernel), 'boot-a')
        source = dict(status='running', partial=True, request='unfinished work')
        path = self.write_run('active-run', source)
        tasks = {'task-a': {'state': 'RUNNING'}}
        self.assertIsNone(detect(self.state, boot_id(kernel), 'busy', tasks, now=10))
        self.assertIsNone(detect(self.state, boot_id(kernel), 'busy 12\n', tasks, now=15))
        self.assertEqual(self.read_json(self.state / 'boot.json'), {'boot_id': 'boot-a', 'seen_at': 10})
        self.assertEqual(self.read_json(path), source)
        self.assertIsNone(stored(self.state))

    def test_boot_change_with_nothing_live_is_silent(self):
        decoy = self.base / 'unused'
        self.assertIsNone(detect(decoy, 'boot-a', 'idle', {}, now=10))
        self.assertIsNone(detect(decoy, 'boot-b', 'idle 15\n', {'task-a': {'state': 'READY'}}, now=20))
        self.assertEqual(self.read_json(self.state / 'boot.json'), {'boot_id': 'boot-b', 'seen_at': 20})
        self.assertFalse((self.state / 'crash_report.json').exists())
        self.assertIsNone(stored(decoy))
        self.assertFalse(decoy.exists())

    def test_boot_change_marks_running_route_run_interrupted(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        running = dict(status='running', partial=True, request='run the check', slices=[{'id': 's1'}])
        paused = dict(status='paused', partial=True, request='finish the pause')
        path = self.write_run('run-a', running)
        paused_path = self.write_run('run-b', paused)
        final = dict(status='running', partial=False, request='completed report')
        final_path = self.write_run('run-c', final)
        broken_path = self.write_run('run-d', {})
        broken_path.write_text('{', encoding='utf-8')
        patch_path = path.with_name('final.patch')
        patch_path.write_text('keep this work', encoding='utf-8')

        report = detect(self.state, 'boot-b', 'idle', {}, now=20)
        self.assertEqual(report['route_runs'], [{'id': 'run-a', 'request': 'run the check'},
                                               {'id': 'run-b', 'request': 'finish the pause'}])
        self.assertEqual(report['turn_busy'], False)
        self.assertEqual(self.read_json(path), dict(running, status='interrupted', was_status='running',
                                                   interrupted_at=20))
        self.assertEqual(self.read_json(paused_path), dict(paused, status='interrupted', was_status='paused',
                                                          interrupted_at=20))
        self.assertEqual(self.read_json(final_path), final)
        self.assertEqual(broken_path.read_text(encoding='utf-8'), '{')
        self.assertEqual(patch_path.read_text(encoding='utf-8'), 'keep this work')

        direct_path = self.write_run('run-e', running)
        self.assertEqual(mark_interrupted(self.runs, now=25), [{'id': 'run-e', 'request': 'run the check'}])
        self.assertEqual(self.read_json(direct_path), dict(running, status='interrupted', was_status='running',
                                                          interrupted_at=25))

    def test_note_lists_runs_codex_tasks_and_checkpoint(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        request = '  ' + 'x' * 78
        self.write_run('route-a', dict(status='running', partial=True, request=request + 'more'))
        tasks = {'codex-a': {'id': 'codex-a', 'state': 'RUNNING'},
                 'codex-b': {'id': 'codex-b', 'state': 'READY'}}

        report = detect(self.state, 'boot-b', 'busy 18\n', tasks, now=20,
                        background_tasks=['shell-a', 'shell-b'])
        self.assertEqual(note(report, '## CP504 Recovery'), '\n'.join([
            'CRASH RECOVERED', 'Turn was busy: yes', 'Interrupted route run route-a: ' + request,
            'Codex tasks: codex-a', 'Background shell tasks killed: shell-a, shell-b',
            'Last checkpoint: ## CP504 Recovery',
            'A lost local GPU job is relaunched only with ./hx gpu run -- <cmd>; nothing reruns by itself.',
        ]))
        self.assertEqual(tasks, {'codex-a': {'id': 'codex-a', 'state': 'RUNNING'},
                                 'codex-b': {'id': 'codex-b', 'state': 'READY'}})

    def test_report_given_once_per_boot(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        report = detect(self.state, 'boot-b', 'busy', {}, now=20)
        self.assertEqual(report['turn_busy'], True)
        self.assertIsNone(detect(self.state, 'boot-b', 'busy', {}, now=21))
        self.assertEqual(stored(self.state), report)
        self.assertEqual(self.read_json(self.state / 'crash_report.json'), report)

        tasks = {'codex-a': {'state': 'RUNNING'}}
        next_report = detect(self.state, 'boot-c', 'idle', tasks, now=30)
        self.assertEqual(next_report['codex_tasks'], ['codex-a'])
        self.assertIsNone(detect(self.state, 'boot-c', 'idle', tasks, now=31))
        self.assertEqual(stored(self.state), next_report)

        self.assertIsNone(detect(self.state, 'boot-d', 'idle', {}, now=40))
        self.assertIsNone(stored(self.state))
        self.assertFalse((self.state / 'crash_report.json').exists())

    def test_idle_turn_with_background_shells_is_lost_work(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        report = detect(self.state, 'boot-b', 'idle 15\n', {}, now=20,
                        background_tasks=['shell-1'])
        self.assertIsNotNone(report)
        self.assertFalse(report['turn_busy'])
        self.assertEqual(report['background_tasks'], ['shell-1'])
        self.assertTrue(lost_work(report))
        self.assertFalse(lost_work(None))

    def test_old_route_run_is_stale_and_not_lost_work(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        bt = 100_000
        running = dict(status='running', partial=True, request='ancient run')
        path = self.write_run('old-run', running)
        old_mtime = bt - 13 * 3600
        os.utime(path, (old_mtime, old_mtime))

        report = detect(self.state, 'boot-b', 'idle', {}, now=bt + 10, boot_time=bt, recent_h=12)
        self.assertIsNotNone(report)
        self.assertEqual(report['route_runs'], [])
        self.assertEqual(report['stale_runs'], ['old-run'])
        self.assertFalse(lost_work(report))
        self.assertEqual(self.read_json(path), dict(running, status='interrupted',
                                                    was_status='running', interrupted_at=bt + 10))
        text = note(report, '')
        self.assertIn('Stale route runs marked interrupted: 1', text)
        self.assertNotIn('./hx gpu run', text)

    def test_recent_route_run_is_lost_work(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        bt = 100_000
        running = dict(status='running', partial=True, request='fresh run')
        path = self.write_run('recent-run', running)
        recent_mtime = bt - 2 * 3600
        os.utime(path, (recent_mtime, recent_mtime))

        report = detect(self.state, 'boot-b', 'idle', {}, now=bt + 10, boot_time=bt, recent_h=12)
        self.assertIsNotNone(report)
        self.assertEqual(report['route_runs'], [{'id': 'recent-run', 'request': 'fresh run'}])
        self.assertEqual(report['stale_runs'], [])
        self.assertTrue(lost_work(report))
        self.assertEqual(self.read_json(path), dict(running, status='interrupted',
                                                    was_status='running', interrupted_at=bt + 10))

    def test_note_says_gpu_job_only_via_hx_gpu_run(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        report = detect(self.state, 'boot-b', 'busy 18\n', {}, now=20)
        self.assertTrue(lost_work(report))
        text = note(report, '## CP1')
        self.assertIn(
            'A lost local GPU job is relaunched only with ./hx gpu run -- <cmd>; nothing reruns by itself.',
            text.splitlines(),
        )

    def test_codex_task_alone_is_lost_work(self):
        detect(self.state, 'boot-a', 'idle', {}, now=10)
        tasks = {'codex-1': {'state': 'RUNNING'}}
        report = detect(self.state, 'boot-b', 'idle', tasks, now=20)
        self.assertIsNotNone(report)
        self.assertFalse(report['turn_busy'])
        self.assertEqual(report['codex_tasks'], ['codex-1'])
        self.assertTrue(lost_work(report))


if __name__ == '__main__':
    unittest.main()
