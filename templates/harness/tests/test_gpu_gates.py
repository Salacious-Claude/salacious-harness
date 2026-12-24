"""Exercise the route run and Codex add GPU checks at their entry points."""
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import codex_delegate  # noqa: E402
import disk_guard  # noqa: E402
import freeze  # noqa: E402
import route_run  # noqa: E402
import tool_rules  # noqa: E402


class GpuGateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.start_patch(patch.dict(os.environ, {'HX_GPU_LEASE': ''}))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def route_args(self, cmd):
        self.start_patch(patch.object(freeze, 'guard'))
        self.start_patch(patch.object(disk_guard, 'guard'))
        self.start_patch(patch.object(route_run, 'HERE', str(self.root)))
        (self.root / 'train.py').write_text('import torch\ntorch.zeros(1).cuda()\n')
        return ['run', 'task', '--root', str(self.root), '--test', cmd]

    def test_route_run_refuses_gpu_test_command(self):
        argv = self.route_args('python3 train.py')
        # 1.0.371 (bug 20261210-111434): the refusal exits 2 with a route-specific hint on stdout and stderr
        out, err = StringIO(), StringIO()
        with (patch.object(route_run, '_real_runtime', side_effect=AssertionError('route runtime started')) as runtime,
              redirect_stdout(out), redirect_stderr(err)):
            self.assertEqual(route_run.main(argv), 2)
        for text in (out.getvalue(), err.getvalue()):
            self.assertIn('REFUSED, no run started', text)
            self.assertIn('./hx gpu run -- <cmd>', text)
            self.assertIn('python3 train.py', text)
        runtime.assert_not_called()

    def test_route_run_allows_wrapped_gpu_test_command(self):
        cmd = './hx gpu run -- python3 train.py'
        argv = self.route_args(cmd)
        out = {'status': 'done'}
        with (patch.object(tool_rules, 'gpu_launch', wraps=tool_rules.gpu_launch) as launch,
              patch.object(route_run, '_real_runtime') as runtime,
              patch.object(route_run, 'drive', return_value=out) as drive,
              patch.object(route_run, '_summary', return_value=''), redirect_stdout(StringIO())):
            self.assertEqual(route_run.main(argv), 0)
        launch.assert_called_once_with(cmd, str(self.root), {})
        drive.assert_called_once_with(runtime.return_value, 'task', test_cmd=cmd, apply=False, preset=None)

    def codex_args(self, body):
        self.start_patch(patch.multiple(codex_delegate, STATE=self.root / 'state', ROOT=self.root, CONFIG={}))
        task_file = self.root / 'task.md'
        task_file.write_text(body)
        return Namespace(task_file=task_file, mode='review', title='Task', prio=3, files=None,
                         accept=None, scope='M', milestone=None, write=False, rust=False,
                         add_dir=None, web=False, model=None, run=False)

    def test_codex_add_prepends_gpu_rule_line(self):
        body = 'Run `ollama run llama3.2` and record the output.\n'
        args = self.codex_args(body)
        with redirect_stdout(StringIO()):
            self.assertEqual(codex_delegate.cmd_add(args), 0)
        stored = codex_delegate.STATE / 'jobs/cx-001/task.md'
        self.assertEqual(stored.read_text(), 'Local GPU commands go through ./hx gpu run -- <cmd>.\n' + body)

    def test_codex_add_leaves_plain_task_unchanged(self):
        body = 'Read the README.\n\n'
        args = self.codex_args(body)
        with (patch.object(tool_rules, 'gpu_launch', wraps=tool_rules.gpu_launch) as launch,
              redirect_stdout(StringIO())):
            self.assertEqual(codex_delegate.cmd_add(args), 0)
        launch.assert_called_once_with(body, self.root, {})
        stored = codex_delegate.STATE / 'jobs/cx-001/task.md'
        self.assertEqual(stored.read_text(), body)


if __name__ == '__main__':
    unittest.main()
