#!/usr/bin/env python3
"""The disk safety block of the hook (ctx_guard.disk_block): temp state, fake statvfs, no sudo."""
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
os.environ['HARNESS_STATE_DIR'] = _STATE   # never the live state; disk_dir() = <this>/harness-disk
os.environ.pop('HARNESS_DISK_DIR', None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ctx_guard  # noqa: E402
import disk_cap  # noqa: E402
import disk_ledger  # noqa: E402
import disk_preflight  # noqa: E402

GIB = 1024 ** 3
OWNER_ONLY = 'Only the owner allows a copy or sets the cap: the owner types ! ./hx disk allow-copy'
COPY = 'cp -r /data/big /mnt/e/big'


def bash(command, tool_use_id='tu1', **extra):
    return {'tool_name': 'Bash', 'tool_input': dict({'command': command}, **extra), 'cwd': '/work',
            'session_id': 's1', 'tool_use_id': tool_use_id}


class DiskHookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / 'harness-disk'
        self.free_gib = 200
        found = dict(kind='cp -r', destination='/mnt/e/big', drive='/mnt/e', via='ntfs', size=10 * GIB,
                     bytes=10 * GIB, inner_sha='inner', wrapped=False, needle=['cp', '/mnt/e/big'],
                     declared=False)
        for fixture in (
            mock.patch.dict(ctx_guard.CONFIG, {'disk_guard': True}),
            mock.patch.object(ctx_guard, 'STATE', tmp.name),
            mock.patch.object(ctx_guard, '_disk_ledger', side_effect=self.ledger),
            mock.patch.object(disk_preflight, 'assess',
                              side_effect=lambda command, *a, **k: dict(found) if command == COPY else None),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def statvfs(self, path):
        return SimpleNamespace(f_bavail=self.free_gib * GIB // 4096, f_bfree=self.free_gib * GIB // 4096,
                               f_blocks=1000 * GIB // 4096, f_frsize=4096)

    def ledger(self):
        return disk_ledger.Ledger(self.dir, {'disk_host_mount': '/mnt/e'}, statvfs=self.statvfs, cmdlines=lambda: {})

    def claims(self):
        try:
            return json.loads((self.dir / 'claims.json').read_text()).get('claims', [])
        except OSError:
            return []

    def test_pre_denies_model_disk_allow_copy_and_cap_on(self):
        for command in ('./hx disk allow-copy', './hx disk allow-copy --min 30', './hx disk cap on',
                        'python3 .claude/harness/harness.py disk cap off'):
            self.assertEqual(ctx_guard.disk_block('pre', bash(command)), OWNER_ONLY, command)
        write = {'tool_name': 'Write', 'cwd': '/work', 'tool_input': {
            'file_path': '/work/.claude/harness/state/disk_allow_copy.json', 'content': '{}'}}
        self.assertEqual(ctx_guard.disk_block('pre', write), OWNER_ONLY)
        forged = bash('echo "{}" > ~/.claude/harness-disk/config.json')
        self.assertEqual(ctx_guard.disk_block('pre', forged), OWNER_ONLY)
        self.assertEqual(ctx_guard.disk_block('pre', bash('./hx disk')), '')
        with mock.patch.dict(ctx_guard.CONFIG, {'disk_guard': False}):
            self.assertEqual(ctx_guard.disk_block('pre', bash('./hx disk cap on')), '')
        # Through the hook entry point: the deny decision is printed before the spend block runs.
        out = io.StringIO()
        quiet = SimpleNamespace(check=lambda *a, **k: ('', ''), owner_only_command=lambda p: False,
                                question_forged=lambda p: False, state_write_forged=lambda p: False)
        with mock.patch.object(sys, 'argv', ['ctx_guard.py', 'pre']), \
                mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(bash('./hx disk allow-copy')))), \
                mock.patch.object(ctx_guard, 'mark_attention'), \
                mock.patch.object(ctx_guard, 'write_session_record'), \
                mock.patch.object(ctx_guard, 'parked_block', return_value=''), \
                mock.patch.object(ctx_guard, 'frozen_block', return_value=''), \
                mock.patch.dict(sys.modules, {'tool_rules': quiet, 'colab': quiet}), redirect_stdout(out):
            self.assertEqual(ctx_guard.main(), 0)
        decision = json.loads(out.getvalue())['hookSpecificOutput']
        self.assertEqual(decision['hookEventName'], 'PreToolUse')
        self.assertEqual(decision['permissionDecision'], 'deny')
        self.assertEqual(decision['permissionDecisionReason'], OWNER_ONLY)

    def test_pre_denies_bulk_copy_with_preflight_reason(self):
        self.free_gib = 55                      # 55 free - 50 warn = 5 GiB of room for a 10 GiB copy
        reason = ctx_guard.disk_block('pre', bash(COPY))
        self.assertTrue(reason.startswith('DISK PRE-FLIGHT: cp -r of 10.0 GiB to /mnt/e/big refused. '
                                          'Drive /mnt/e: free 55.0 GiB, other live claims 0.0 GiB, '
                                          'warn level 50.0 GiB, free after 45.0 GiB.'), reason)
        self.assertIn('the owner types `! ./hx disk allow-copy`', reason)
        self.assertEqual(self.claims(), [])
        with mock.patch.object(disk_preflight, 'check', return_value=('refused: numbers', None)) as check:
            self.assertEqual(ctx_guard.disk_block('pre', bash(COPY)), 'refused: numbers')
        self.assertEqual(check.call_args.args[0], COPY)
        self.assertEqual(check.call_args.args[1], '/work')
        self.assertEqual(check.call_args.args[6], '/mnt/e')
        self.assertEqual(check.call_args.kwargs['session_id'], 's1')
        self.assertEqual(check.call_args.kwargs['tool_use_id'], 'tu1')
        # A tool that is neither Bash nor ctx_execute is not pre-flighted.
        with mock.patch.object(disk_preflight, 'check', return_value=('refused', None)) as check:
            read = {'tool_name': 'Read', 'tool_input': {'file_path': '/work/a'}, 'cwd': '/work'}
            self.assertEqual(ctx_guard.disk_block('pre', read), '')
        check.assert_not_called()

    def test_pre_pass_writes_claim_and_post_tool_releases_it(self):
        self.assertEqual(ctx_guard.disk_block('pre', bash(COPY)), '')
        claims = self.claims()
        self.assertEqual(len(claims), 1)
        self.assertEqual((claims[0]['session_id'], claims[0]['tool_use_id']), ('s1', 'tu1'))
        self.assertEqual((claims[0]['drive'], claims[0]['bytes']), ('/mnt/e', 10 * GIB))
        self.assertEqual(ctx_guard.disk_block('tool', bash(COPY)), '')
        self.assertEqual(self.claims(), [])
        # run_in_background: the claim stays after PostToolUse.
        background = bash(COPY, tool_use_id='tu2', run_in_background=True)
        self.assertEqual(ctx_guard.disk_block('pre', background), '')
        ctx_guard.disk_block('tool', background)
        self.assertEqual([c['tool_use_id'] for c in self.claims()], ['tu2'])
        with mock.patch.dict(ctx_guard.CONFIG, {'disk_guard': False}):
            ctx_guard.disk_block('tool', bash(COPY, tool_use_id='tu2'))
        self.assertEqual([c['tool_use_id'] for c in self.claims()], ['tu2'])
        ctx_guard.disk_block('tool', bash(COPY, tool_use_id='tu2'))
        self.assertEqual(self.claims(), [])

    def test_start_runs_disk_event(self):
        with mock.patch.object(disk_cap, 'on_event', return_value={'status': 'off'}) as event:
            self.assertEqual(ctx_guard.disk_block('start', {'session_id': 's1'}), '')
        event.assert_called_once_with('start', ctx_guard.CONFIG, ctx_guard.ROOT)
        with mock.patch.object(disk_cap, 'on_event') as event, \
                mock.patch.dict(ctx_guard.CONFIG, {'disk_guard': False}):
            self.assertEqual(ctx_guard.disk_block('start', {}), '')
        event.assert_not_called()
        with mock.patch.object(disk_cap, 'on_event') as event:
            ctx_guard.disk_block('pre', bash('ls'))
            ctx_guard.disk_block('tool', bash('ls'))
        event.assert_not_called()

    def test_preflight_exception_fails_open(self):
        with mock.patch.object(disk_preflight, 'check', side_effect=RuntimeError('boom')), \
                mock.patch.object(ctx_guard, 'clog') as clog:
            self.assertEqual(ctx_guard.disk_block('pre', bash(COPY)), '')
        clog.assert_called_once()
        self.assertIn('boom', clog.call_args.args[0])
        with mock.patch.object(disk_preflight, 'owner_command', side_effect=ValueError('bad')), \
                mock.patch.object(ctx_guard, 'clog') as clog:
            self.assertEqual(ctx_guard.disk_block('pre', bash('./hx disk cap on')), '')
        clog.assert_called_once()
        with mock.patch.object(ctx_guard, '_disk_ledger', side_effect=OSError('no dir')), \
                mock.patch.object(ctx_guard, 'clog') as clog:
            self.assertEqual(ctx_guard.disk_block('tool', bash(COPY)), '')
        clog.assert_called_once()


if __name__ == '__main__':
    unittest.main()
