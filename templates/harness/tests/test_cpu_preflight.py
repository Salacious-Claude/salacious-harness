#!/usr/bin/env python3
"""Exercise cpu_preflight: heavy-command detection, jobs limit and the overload renice event."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cpu_preflight  # noqa: E402

SENTENCE = ('Heavy CPU job outside the queue (the CPU queue is enforced). '
            'Rerun it as ./hx cpu run --eta T -- <command> (or ./hx gpu run for a GPU job); '
            'keep --jobs at or under cpu_max_jobs (4).')
REFERENCE = 'python reference.py --multi --full --jobs 8'


def heavy(command, config=None, env=None):
    return cpu_preflight.heavy(command, config or {}, env={} if env is None else env)


class HeavyTest(unittest.TestCase):
    def test_reference_multi_full_jobs_is_heavy(self):
        reason = heavy(REFERENCE)
        self.assertIsNotNone(reason)
        self.assertIn('--jobs 8', reason)
        self.assertTrue(reason.endswith(SENTENCE), reason)

    def test_wrapped_is_not_heavy_but_jobs_over_reports(self):
        wrapped = './hx cpu run --eta 1h -- ' + REFERENCE
        self.assertIsNone(heavy(wrapped))
        reason = cpu_preflight.jobs_over(wrapped, {})
        self.assertIsNotNone(reason)
        self.assertIn('8 > 4', reason)
        self.assertIn('--jobs 8', reason)
        self.assertIsNotNone(cpu_preflight.jobs_over(REFERENCE, {}))
        self.assertIsNone(cpu_preflight.jobs_over('./hx cpu run --eta 1h -- make -j4', {}))
        self.assertIsNone(cpu_preflight.jobs_over(wrapped, {'cpu_max_jobs': 8}))
        self.assertIn('6 > 4', cpu_preflight.jobs_over('./hx cpu run -- pytest -n 6 tests/test_a.py', {}))
        self.assertIsNone(cpu_preflight.jobs_over('head -n 100 file.txt', {}))

    def test_cargo_build_release_is_heavy(self):
        reason = heavy('cargo build --release')
        self.assertIn('cargo build --release', reason)
        self.assertTrue(reason.endswith(SENTENCE))
        self.assertIsNone(heavy('cargo fmt'))

    def test_python_code_is_checked_by_what_it_runs(self):
        read = "for l in open(f):\n    if 'train_student' in l and 'short_seeded' in l:\n        pass\n"
        self.assertIsNone(cpu_preflight.heavy(cpu_preflight.commands(read, 'python'), env={}))
        for code in ("import subprocess\nsubprocess.run(['python', 'train_student.py'])",
                     "import os\nos.system('python train_student.py')",
                     "from subprocess import run as r\nr('make -j4', shell=True)",
                     "import subprocess\ncmd = 'python train_student.py'\nsubprocess.run(cmd, shell=True)"):
            self.assertIsNotNone(cpu_preflight.heavy(cpu_preflight.commands(code, 'python'), env={}), code)
        self.assertEqual(cpu_preflight.commands('make', 'shell'), 'make')

    def test_pytest_single_file_not_heavy_and_bare_pytest_heavy(self):
        self.assertIsNone(heavy('pytest tests/test_a.py'))
        self.assertIsNone(heavy('python -m pytest tests/test_a.py::test_one'))
        self.assertIsNotNone(heavy('pytest'))
        self.assertIsNotNone(heavy('python3 -m pytest tests/'))
        self.assertIn('xdist', heavy('pytest -n auto tests/test_a.py'))

    def test_light_commands_not_heavy(self):
        self.assertIsNone(heavy('git status'))
        self.assertIsNone(heavy('python3 templates/harness/tests/test_x.py'))
        self.assertIsNone(heavy('git commit -m "fix; make tests pass" 2>&1'))
        self.assertIsNone(heavy('python reference.py --quick'))
        self.assertIsNone(heavy('cat > notes.txt <<EOF\nmake all\nEOF'))

    def test_queue_segments_not_heavy(self):
        for command in ('./hx gpu run --eta 2h -- python train.py',
                        'python3 templates/harness/harness.py cpu run -- make -j2',
                        './hx verify', './hx route run plan.json'):
            self.assertIsNone(heavy(command), command)
        # Only the wrapped segment is exempt.
        self.assertIsNotNone(heavy('./hx cpu run --eta 1h -- make && make test'))

    def test_other_patterns(self):
        for command in ('make', 'ninja -C out', 'cmake --build build', 'msbuild app.sln',
                        'dotnet test', 'npm run build', 'pnpm run test', 'npm test',
                        'torchrun main.py', 'accelerate launch x.py', 'mpirun -np 4 ./a.out',
                        'godot --headless --export-release Linux out.bin',
                        'godot --headless -s tools/bake.gd', 'python train_model.py',
                        'python3 scripts/lora_train.py', './finetune.sh', 'tool -j', 'tool -j8',
                        'tool --jobs=2', 'cd build && FOO=1 sudo nice -n 5 timeout 60 make',
                        'echo hi; nohup setsid time make &', 'bash -c "cd x && make -j8"',
                        'cargo +nightly test --release'):
            self.assertIsNotNone(heavy(command), command)
        for command in ('tool -j 1', 'tool --jobs 1', 'npm run lint', 'godot --version',
                        'cargo build', 'echo make', 'ls training_data'):
            self.assertIsNone(heavy(command), command)

    def test_slot_env_is_never_heavy(self):
        for command in (REFERENCE, 'cargo build --release', 'pytest', 'make -j'):
            self.assertIsNone(heavy(command, env={'HX_CPU_SLOT': '1'}), command)
            self.assertIsNone(heavy(command, env={'HX_GPU_LEASE': 'abc'}), command)
        with mock.patch.dict(os.environ, {'HX_CPU_SLOT': '1'}):
            self.assertIsNone(cpu_preflight.heavy('pytest', {}))

    def test_config_patterns_add_to_defaults(self):
        self.assertIsNone(heavy('blender -b scene.blend'))
        config = {'cpu_heavy_patterns': [r'^blender\b', '(bad']}
        reason = heavy('blender -b scene.blend', config)
        self.assertIn(r'^blender\b', reason)
        self.assertTrue(reason.endswith(SENTENCE))
        self.assertIsNotNone(heavy('make', config))
        self.assertIsNone(heavy('git status', config))
        self.assertIn('cpu_max_jobs (2).', heavy('make', {'cpu_max_jobs': 2}))


def proc(pid, ppid, cmdline, cpu=0.0, nice=0, environ=b''):
    return {'pid': pid, 'ppid': ppid, 'cmdline': cmdline, 'cpu': cpu, 'nice': nice, 'environ': environ}


class OverloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cpu-preflight-test-')
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, 'state', 'cpu_overload.json')
        self.now = 1_000_000.0
        self.load = 16.0
        self.reniced = []
        self.ioniced = []
        self.listed = 0
        self.procs = [
            proc(1, 0, '/sbin/init'),
            proc(50, 1, 'claude', cpu=30.0),
            proc(60, 50, '/bin/bash -c make -j16'),
            proc(100, 60, 'make -j16', cpu=1.0),
            proc(101, 100, 'cc1 a.c', cpu=99.0),
            proc(102, 100, 'cc1 b.c', cpu=98.0, nice=10),
            proc(70, 50, '/bin/bash -c ./hx cpu run -- python train.py'),
            proc(200, 70, 'python3 templates/harness/harness.py cpu run -- python train.py', cpu=2.0),
            proc(201, 200, 'python train.py', cpu=400.0, environ=b'PATH=/bin\x00HX_CPU_SLOT=1\x00'),
            proc(202, 201, 'python worker', cpu=300.0),
            proc(300, 60, 'python gpu_job.py', cpu=350.0, environ={'HX_GPU_LEASE': 'x'}),
            proc(400, 1, 'python idle.py', cpu=5.0),
            proc(500, 1, 'ffmpeg -i a b', cpu=250.0, nice=15),
            proc(80, 50, 'python3 ctx_guard.py pre', cpu=60.0),
        ]

    def list_procs(self):
        self.listed += 1
        return list(self.procs)

    def run_overload(self, config=None):
        return cpu_preflight.overload(
            lambda: self.load, 16, self.list_procs, lambda pid, value: self.reniced.append((pid, value)),
            lambda: self.now, self.state, config or {}, ionice=self.ioniced.append, self_pid=80)

    def test_renices_only_unwrapped_trees(self):
        changed = self.run_overload()
        self.assertEqual(changed, [(100, 'make -j16', 198.0)])
        # 102 is already niced >= 10; the wrapped tree, the niced ffmpeg, hosts and self stay.
        self.assertEqual(sorted(self.reniced), [(100, 19), (101, 19)])
        self.assertEqual(sorted(self.ioniced), [100, 101])

    def test_below_ratio_does_nothing(self):
        self.load = 14.3
        self.assertEqual(self.run_overload(), [])
        self.assertEqual((self.reniced, self.listed), ([], 0))
        self.now += 31
        self.load = 14.4
        self.assertEqual(len(self.run_overload()), 1)

    def test_throttle(self):
        self.assertEqual(len(self.run_overload()), 1)
        self.reniced.clear()
        self.now += 29
        self.assertEqual(self.run_overload(), [])
        self.assertEqual((self.reniced, self.listed), ([], 1))
        self.now += 1
        self.assertEqual(len(self.run_overload()), 1)
        self.assertEqual(self.listed, 2)
        self.now += 5
        self.assertEqual(len(self.run_overload({'cpu_overload_every_s': 5})), 1)

    def test_never_signals_a_process(self):
        with mock.patch.object(os, 'kill') as kill, mock.patch.object(os, 'killpg') as killpg, \
                mock.patch.object(cpu_preflight.subprocess, 'run') as run:
            self.assertEqual(len(self.run_overload()), 1)
        kill.assert_not_called()
        killpg.assert_not_called()
        run.assert_not_called()
        self.assertTrue(all(value == 19 for _pid, value in self.reniced))
        source = Path(cpu_preflight.__file__).read_text(encoding='utf-8')
        for word in ('os.kill', 'import signal', 'SIGSTOP', 'SIGKILL', 'SIGTERM', 'send_signal', '.terminate('):
            self.assertNotIn(word, source)

    def test_renice_failure_is_not_reported(self):
        def refuse(pid, value):
            raise PermissionError(pid)
        changed = cpu_preflight.overload(lambda: (16.0, 1.0, 1.0), lambda: 16, self.list_procs, refuse,
                                         lambda: self.now, self.state, {})
        self.assertEqual(changed, [])


if __name__ == '__main__':
    unittest.main()
