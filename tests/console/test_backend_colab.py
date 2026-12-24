import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock


TEMPLATES = Path(__file__).resolve().parents[2] / 'templates'
spec = importlib.util.spec_from_file_location('backend', TEMPLATES / 'console/backend.py')
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


class ColabTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / 'project'
        self.script = self.project / '.claude/harness/colab.py'
        self.script.parent.mkdir(parents=True)
        self.bin = Path(temp.name) / 'bin'
        self.bin.mkdir()
        resolver = mock.patch.object(b, 'session_project', return_value=self.project)
        self.resolve_project = resolver.start()
        self.addCleanup(resolver.stop)
        self.job = 'cj-0123abcd'
        self.message = dict(session='$7', job=self.job)

    def install_cli(self):
        shutil.copyfile(TEMPLATES / 'harness/colab.py', self.script)

    def test_limits_frame_has_colab_pct_tone_and_tripped(self):
        self.install_cli()
        binary = self.bin / 'colab'
        binary.write_text("#!/bin/sh\n[ \"$1\" = usage ] || exit 1\n"
                          "printf '%s\\n' 'Current balance: 30.00 compute units' 'Usage rate: 2.00/hr'\n")
        binary.chmod(0o755)
        service = b.Service.__new__(b.Service)
        with mock.patch.dict(os.environ, PATH=str(self.bin)), mock.patch.object(b, 'PROJECT', self.project), \
             mock.patch.multiple(b, claude_quota_refresh=mock.Mock(), gemini_plan_refresh=mock.Mock(),
                                 codex_limits=mock.Mock(return_value=None), claude_usage=mock.Mock(return_value=None),
                                 gemini_usage_reply=mock.Mock(return_value=None), gemini_plan_reply=mock.Mock(return_value=None)):
            expected = dict(available=True, signed_in=True, balance=30, rate=2, pct=85,
                            tone='amber', note='', tripped=False, running=0)
            self.assertEqual(service.reply_compute('limits', '$7')['colab'], expected)
            latch = self.script.parent / 'state/colab/tripped.json'
            latch.write_text('{"reason":"cap"}')
            expected.update(tone='red', note='COLAB TRIPPED', tripped=True)
            self.assertEqual(service.reply_compute('limits', '$7')['colab'], expected)

    def test_colab_reply_unavailable_when_cli_missing(self):
        kinds = ('colab', 'colabapprove', 'colabdeny', 'colabstop', 'colabresume')
        binary = self.bin / 'colab'
        binary.write_text('#!/bin/sh\nexit 0\n')
        binary.chmod(0o755)
        with mock.patch.dict(os.environ, PATH=str(self.bin)):
            for missing in ('colab.py', 'colab binary'):
                if missing == 'colab binary':
                    binary.unlink()
                    self.install_cli()
                with self.subTest(missing=missing):
                    self.assertEqual(b.colab_limits(project=self.project), {'available': False})
                    for kind in kinds:
                        self.assertEqual(b.feed_reply(kind, self.message), {'available': False}, kind)

    def test_colabapprove_calls_allow_with_job_id(self):
        self.script.touch()
        approved = dict(id=self.job, status='approved')
        process = subprocess.CompletedProcess([], 0, json.dumps(approved), '')
        with mock.patch.object(b.subprocess, 'run', return_value=process) as run:
            self.assertEqual(b.feed_reply('colabapprove', self.message), {'job': approved})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], [sys.executable, str(self.script), 'allow', self.job, '--json'])
        self.assertEqual(run.call_args.kwargs['cwd'], self.project)
        self.resolve_project.assert_called_once_with('$7', fallback=False)

    def test_colabstop_and_colabresume_call_cli(self):
        self.script.touch()
        cases = (('colabstop', ['stop', self.job], '', {'ok': True}),
                 ('colabresume', ['resume'], '{"tripped":false}', {'tripped': False}))
        for kind, args, stdout, reply in cases:
            with self.subTest(kind=kind):
                process = subprocess.CompletedProcess([], 0, stdout, '')
                with mock.patch.object(b.subprocess, 'run', return_value=process) as run:
                    self.assertEqual(b.feed_reply(kind, self.message), reply)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0], [sys.executable, str(self.script), *args, '--json'])
                self.assertEqual(run.call_args.kwargs['cwd'], self.project)

    def test_colab_feed_kinds_are_dispatched(self):
        service = b.Service.__new__(b.Service)
        service.generation = 1
        service.feed_lock = threading.Lock()
        service.feed_busy = set()
        service.dropped = {}
        service.out = b.queue.Queue()
        status = dict(available=True, signed_in=True, balance=200, rate=0, pct=0,
                      tone='green', note='', tripped=False, running=0)
        requested = dict(id=self.job, status='requested')
        approved = dict(id=self.job, status='approved')
        denied = dict(id=self.job, status='denied')
        replies = dict(status=status, jobs={'jobs': [requested]}, allow=approved,
                       deny=denied, stop={'ok': True}, resume={'tripped': False})
        cases = (('colab', [['status'], ['jobs']], dict(status, jobs=[requested])),
                 ('colabapprove', [['allow', self.job]], {'job': approved}),
                 ('colabdeny', [['deny', self.job]], {'job': denied}),
                 ('colabstop', [['stop', self.job]], {'ok': True}),
                 ('colabresume', [['resume']], {'tripped': False}))

        def cli(args, *, project):
            return 0, json.dumps(replies[args[0]])

        def worker(target, args, daemon):
            return mock.Mock(start=lambda: target(*args))

        with mock.patch.object(b, '_colab_cli', side_effect=cli) as run, \
             mock.patch.object(b.threading, 'Thread', side_effect=worker):
            for kind, commands, result in cases:
                with self.subTest(kind=kind):
                    run.reset_mock()
                    service.handle(dict(self.message, v=b.VERSION, id=1, generation=1, pane='%1', type=kind))
                    self.assertEqual(service.out.get_nowait(), dict(v=b.VERSION, id=1, generation=1,
                                     session=None, pane=None, type=kind, **result))
                    self.assertEqual(run.call_args_list, [mock.call(args, project=self.project) for args in commands])


if __name__ == '__main__':
    unittest.main()
