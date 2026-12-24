#!/usr/bin/env python3
"""The CPU pre-flight and overload event of the hook (ctx_guard.cpu_block, cpu_overload_note):
temp state and cpu dirs, fake overload result, no real renice."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

_STATE = tempfile.mkdtemp()
_CPU = tempfile.mkdtemp()
os.environ['HARNESS_STATE_DIR'] = _STATE   # never the live state
os.environ['HARNESS_CPU_DIR'] = _CPU       # never ~/.claude/harness-cpu
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cpu_lease  # noqa: E402
import cpu_preflight  # noqa: E402
import ctx_guard  # noqa: E402

UNWRAPPED = 'make --jobs 8'
WRAPPED = './hx cpu run --eta 5m -- make --jobs 4'
WRAPPED_OVER = './hx cpu run --eta 5m -- make --jobs 8'
CONFIG = {'cpu_max_jobs': 4}
CHANGED = [(4321, 'python3 busy.py --all', 187.5), (77, 'stress -c 4', 90.0)]
NOTE = 'CPU OVERLOAD: reniced 4321 python3 busy.py --all (187.5% CPU); 77 stress -c 4 (90.0% CPU)'


def bash(command, tool_name='Bash'):
    key = 'command' if tool_name == 'Bash' else 'code'
    return {'tool_name': tool_name, 'tool_input': {key: command}, 'cwd': '/work',
            'session_id': 's1', 'tool_use_id': 'tu1'}


class CpuHookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        self.cpu = Path(tmp.name) / 'harness-cpu'
        env = {k: v for k, v in os.environ.items() if k not in ('HX_CPU_SLOT', 'HX_GPU_LEASE')}
        env['HARNESS_CPU_DIR'] = str(self.cpu)
        for fixture in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.dict(ctx_guard.CONFIG, {'cpu_enforce': True, 'cpu_max_jobs': 4, 'disk_guard': False}),
            mock.patch.object(ctx_guard, 'STATE', self.state),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)
        ctx_guard.CONFIG.pop('cpu_heavy_patterns', None)

    def test_unwrapped_jobs_8_denied_with_the_reason(self):
        expected = cpu_preflight.heavy(UNWRAPPED, CONFIG, {})
        self.assertTrue(expected.startswith('parallel jobs --jobs 8 in `make --jobs 8`. '
                                            'Heavy CPU job outside the queue'), expected)
        self.assertEqual(ctx_guard.cpu_block(bash(UNWRAPPED)), expected)
        self.assertEqual(ctx_guard.cpu_block(bash(UNWRAPPED, 'mcp__plugin_context-mode_context-mode__ctx_execute')),
                         expected)
        # A tool that is neither Bash nor ctx_execute is not pre-flighted.
        read = {'tool_name': 'Read', 'tool_input': {'file_path': '/work/Makefile', 'command': UNWRAPPED}}
        self.assertEqual(ctx_guard.cpu_block(read), '')

    def test_wrapped_one_allowed_and_wrapped_over_limit_denied(self):
        self.assertEqual(ctx_guard.cpu_block(bash(WRAPPED)), '')
        self.assertEqual(ctx_guard.cpu_block(bash('ls -la')), '')
        expected = cpu_preflight.jobs_over(WRAPPED_OVER, CONFIG)
        self.assertIn('exceeds cpu_max_jobs: 8 > 4', expected)
        self.assertEqual(ctx_guard.cpu_block(bash(WRAPPED_OVER)), expected)

    def test_cpu_enforce_false_allows(self):
        with mock.patch.dict(ctx_guard.CONFIG, {'cpu_enforce': False}):
            self.assertEqual(ctx_guard.cpu_block(bash(UNWRAPPED)), '')
            self.assertEqual(ctx_guard.cpu_block(bash(WRAPPED_OVER)), '')
        # Default true: no key at all still enforces.
        ctx_guard.CONFIG.pop('cpu_enforce', None)
        self.assertNotEqual(ctx_guard.cpu_block(bash(UNWRAPPED)), '')
        # The machine-wide config wins over the project's.
        self.cpu.mkdir(parents=True)
        (self.cpu / 'config.json').write_text(json.dumps({'cpu_enforce': False}))
        with mock.patch.dict(ctx_guard.CONFIG, {'cpu_enforce': True}):
            self.assertEqual(ctx_guard.cpu_block(bash(UNWRAPPED)), '')

    def test_preflight_exception_fails_open(self):
        with mock.patch.object(cpu_preflight, 'heavy', side_effect=RuntimeError('boom')), \
                mock.patch.object(ctx_guard, 'clog') as clog:
            self.assertEqual(ctx_guard.cpu_block(bash(UNWRAPPED)), '')
        clog.assert_called_once()
        self.assertIn('boom', clog.call_args.args[0])
        with mock.patch.object(cpu_preflight, 'jobs_over', side_effect=ValueError('bad')), \
                mock.patch.object(ctx_guard, 'clog') as clog:
            self.assertEqual(ctx_guard.cpu_block(bash(WRAPPED_OVER)), '')
        clog.assert_called_once()
        with mock.patch.object(cpu_preflight, 'overload', side_effect=OSError('no ps')), \
                mock.patch.object(ctx_guard, 'clog') as clog:
            self.assertEqual(ctx_guard.cpu_overload_note(), '')
        clog.assert_called_once()

    def test_overload_note_added_and_logged(self):
        self.assertEqual(cpu_lease.cpu_dir(), str(self.cpu))
        with mock.patch.object(cpu_preflight, 'overload', return_value=[]) as overload:
            self.assertEqual(ctx_guard.cpu_overload_note(), '')
        self.assertFalse((self.cpu / 'overload.log').exists())
        args, kwargs = overload.call_args
        self.assertEqual(args[:4], (cpu_preflight.real_load, os.cpu_count, cpu_preflight.real_list_procs,
                                    cpu_preflight.real_renice))
        self.assertEqual(args[5], os.path.join(self.state, 'cpu_overload.json'))
        self.assertEqual(kwargs['ionice'], cpu_preflight.real_ionice)
        self.assertEqual(kwargs['self_pid'], os.getpid())
        with mock.patch.object(cpu_preflight, 'overload', return_value=list(CHANGED)):
            self.assertEqual(ctx_guard.cpu_overload_note(), NOTE)
        lines = (self.cpu / 'overload.log').read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith(NOTE), lines[0])

    def run_pre(self, payload):
        out = io.StringIO()
        quiet = SimpleNamespace(check=lambda *a, **k: ('', ''), owner_only_command=lambda p: False,
                                question_forged=lambda p: False, state_write_forged=lambda p: False)
        with mock.patch.object(sys, 'argv', ['ctx_guard.py', 'pre']), \
                mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                mock.patch.object(ctx_guard, 'mark_attention'), \
                mock.patch.object(ctx_guard, 'write_session_record'), \
                mock.patch.object(ctx_guard, 'parked_block', return_value=''), \
                mock.patch.object(ctx_guard, 'frozen_block', return_value=''), \
                mock.patch.dict(sys.modules, {'tool_rules': quiet, 'colab': quiet}), redirect_stdout(out):
            self.assertEqual(ctx_guard.main(), 0)
        return json.loads(out.getvalue())['hookSpecificOutput']

    def test_hook_entry_denies_and_carries_the_overload_note(self):
        with mock.patch.object(cpu_preflight, 'overload', return_value=list(CHANGED)) as overload:
            decision = self.run_pre(bash(UNWRAPPED))
        overload.assert_called_once()
        self.assertEqual(decision['hookEventName'], 'PreToolUse')
        self.assertEqual(decision['permissionDecision'], 'deny')
        self.assertEqual(decision['permissionDecisionReason'], cpu_preflight.heavy(UNWRAPPED, CONFIG, {}))
        self.assertEqual(decision['additionalContext'], NOTE)
        self.assertTrue((self.cpu / 'overload.log').read_text().strip().endswith(NOTE))
        # No overload: the deny has no additional context.
        with mock.patch.object(cpu_preflight, 'overload', return_value=[]):
            decision = self.run_pre(bash(WRAPPED_OVER))
        self.assertEqual(decision['permissionDecisionReason'], cpu_preflight.jobs_over(WRAPPED_OVER, CONFIG))
        self.assertNotIn('additionalContext', decision)


if __name__ == '__main__':
    unittest.main()
