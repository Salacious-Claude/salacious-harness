"""Isolated planner launcher tests; never invokes Claude."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import planner_launch as launcher


class PlannerLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.out = self.root / 'plans'
        self.ident = 'a' * 32
        self.proposal = dict(id=self.ident, title='Fix', kind='bug', paths=['a.py'],
                             lines=[1], problem='bug', evidence='trace', suggestion='fix',
                             acceptance=['works'])
        self.plan = dict(invariants=[], non_goals=[], slices=[dict(
            id='S1', goal='fix', files_owned=['a.py'], acceptance=['works'])])
        self.runner = Mock(return_value=self.response())

    def response(self, result=None, **kwargs):
        envelope = dict(result=json.dumps(self.plan) if result is None else result,
                        is_error=False, total_cost_usd=0.12)
        envelope.update(kwargs)
        return subprocess.CompletedProcess([], 0, json.dumps(envelope), '')

    def run_plan(self, **kwargs):
        return launcher.launch(self.root, self.proposal, self.out, runner=self.runner, **kwargs)

    def test_command_and_stdin(self):
        argv, prompt = launcher.build_command(self.root, self.proposal)
        for flag, value in [('--agent', 'planner'), ('--output-format', 'json'),
                            ('--allowedTools', 'Read,Grep,Glob'), ('--permission-mode', 'default')]:
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertIn('--no-session-persistence', argv)
        self.assertNotIn('--fallback-model', argv)
        self.assertNotIn('--model', argv)
        self.assertNotIn(prompt, argv)
        self.run_plan(timeout=12)
        call = self.runner.call_args
        self.assertEqual(call.kwargs['input'], prompt)
        self.assertEqual(call.kwargs['cwd'], str(self.root))
        self.assertEqual(call.kwargs['timeout'], 12)
        self.assertNotIn('env', call.kwargs)
        # The console passes its worker env so a console-started backend finds ~/.local/bin/claude.
        self.run_plan(env={'PATH': '/home/x/.local/bin:/usr/bin'})
        self.assertEqual(self.runner.call_args.kwargs['env'], {'PATH': '/home/x/.local/bin:/usr/bin'})
        self.assertEqual(json.loads(prompt.split('\n', 1)[1])['paths'], ['a.py'])

    def test_config_command(self):
        config = self.root / '.claude/harness/config.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'claude_cmd': '"/a path/claude" --verbose'}))
        self.assertEqual(launcher.build_command(self.root, self.proposal)[0][:2],
                         ['/a path/claude', '--verbose'])

    def test_spend_refused(self):
        result = self.run_plan(spend_check=lambda: True)
        self.assertEqual(result['status'], 'refused')
        self.runner.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_guard_import_error(self):
        guard = self.root / '.claude/harness/spend_guard.py'
        guard.parent.mkdir(parents=True)
        guard.write_text('raise RuntimeError("broken guard")')
        result = self.run_plan()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure_kind'], 'harness_bug')
        self.runner.assert_not_called()

    def test_guard_interfaces(self):
        guard = self.root / '.claude/harness/spend_guard.py'
        guard.parent.mkdir(parents=True)
        for source in ['def tripped(): return True',
                       'def check(source):\n assert source == "planner"\n return {"status": "trip"}',
                       'def tripped(): raise RuntimeError("oops")']:
            with self.subTest(source=source):
                guard.write_text(source)
                result = self.run_plan()
                self.assertEqual(result['status'], 'failed' if 'raise RuntimeError' in source else 'refused')
                self.assertEqual(result['failure_kind'], 'harness_bug' if 'raise RuntimeError' in source else 'refused')
        self.runner.assert_not_called()

    def test_refusal_classification(self):
        result = self.run_plan(spend_check=lambda: True)
        self.assertEqual(result['failure_kind'], 'refused')
        self.assertIn('usage', result)
        self.runner.assert_not_called()

    def test_runner_spend_refusal_and_exit_seven(self):
        for code, expected in ((1, 'refused'), (7, 'harness_bug')):
            self.runner.return_value = subprocess.CompletedProcess([], code, json.dumps(
                dict(status='refused', failure_kind='refused')), '')
            result = self.run_plan()
            self.assertEqual(result['failure_kind'], expected)
            self.assertIn('usage', result)

    def test_bad_id(self):
        for ident in ['../x', 'A' * 32, 'a' * 31, None]:
            self.proposal['id'] = ident
            self.assertEqual(self.run_plan()['status'], 'failed')
        self.runner.assert_not_called()

    def test_good_result(self):
        def run(*args, **kwargs):
            self.assertEqual(launcher.status(self.out, self.ident)['status'], 'running')
            return self.response()
        self.runner.side_effect = run
        result = self.run_plan()
        self.assertEqual(result['status'], 'done')
        self.assertNotIn('failure_kind', result)
        saved = json.loads(Path(result['plan_path']).read_text())
        self.assertEqual(saved['plan'], self.plan)
        self.assertEqual(saved['api_price_estimate_usd'], 0.12)
        self.assertNotIn('cost_usd', saved)
        self.assertEqual(saved['proposal_id'], self.ident)
        self.assertIn('finished', saved)
        self.assertFalse((self.out / (self.ident + '.running')).exists())
        self.assertEqual(launcher.status(self.out, self.ident)['status'], 'done')

    def test_usage_success_and_failure(self):
        metadata = dict(input_tokens=10, output_tokens=20, cache_read_input_tokens=30,
                        cache_creation_input_tokens=40)
        expected = dict(input=10, output=20, cache_read=30, cache_write=40, partial=False)
        for result_text, is_error, code in [(None, False, 0), ('invalid', False, 0),
                                            ('error', True, 0), ('error', False, 2)]:
            response = self.response(result_text, usage=metadata, is_error=is_error)
            response.returncode = code
            self.runner.return_value = response
            result = self.run_plan()
            self.assertEqual(result['usage'], expected)
            path = self.out / (self.ident + ('.json' if result['status'] == 'done' else '.error.json'))
            self.assertEqual(json.loads(path.read_text())['usage'], expected)
        self.runner.return_value = subprocess.CompletedProcess([], 1, '', '')
        self.assertEqual(self.run_plan()['usage'], dict(input=0, output=0, cache_read=0, cache_write=0, partial=True))
        self.runner.return_value = self.response(usage={'input_tokens': 7})
        self.assertEqual(self.run_plan()['usage'], dict(input=7, output=0, cache_read=0, cache_write=0, partial=True))

    def test_fenced_json(self):
        self.runner.return_value = self.response('```json\n' + json.dumps(self.plan) + '\n```')
        self.assertEqual(self.run_plan()['status'], 'done')

    def test_failures(self):
        bad_slice = dict(self.plan, slices=[{}])
        too_many = dict(self.plan, slices=self.plan['slices'] * 9)
        cases = [self.response('x' * 5000, is_error=True),
                 subprocess.CompletedProcess([], 2, '', 'bad' * 3000),
                 subprocess.TimeoutExpired('claude', 1), FileNotFoundError('runner missing'),
                 self.response('invalid JSON'), self.response(proposal_id='b' * 32),
                 self.response(result=''),
                 self.response('{}'), self.response(json.dumps(bad_slice)),
                 self.response(json.dumps(too_many)),
                 subprocess.CompletedProcess([], 0, 'invalid envelope', '')]
        for response in cases:
            with self.subTest(response=type(response).__name__):
                self.runner.side_effect = response if isinstance(response, Exception) else None
                self.runner.return_value = response
                result = self.run_plan()
                self.assertEqual(result['status'], 'failed')
                self.assertEqual(result['failure_kind'], 'harness_bug')
                self.assertLessEqual(len(result['error']), 2000)
                saved = json.loads((self.out / (self.ident + '.error.json')).read_text())
                self.assertEqual(saved, result)
                self.assertFalse((self.out / (self.ident + '.running')).exists())
                self.assertEqual(launcher.status(self.out, self.ident)['status'], 'failed')

    def test_missing_or_malformed_saved_plan(self):
        real_write = launcher._write
        for content in (None, 'invalid json'):
            def write(path, value):
                if path.name == self.ident + '.json':
                    if content is not None:
                        path.write_text(content)
                else:
                    real_write(path, value)
            with patch.object(launcher, '_write', side_effect=write):
                result = self.run_plan()
            self.assertEqual(result['failure_kind'], 'harness_bug')
            self.assertIn('usage', result)

    def test_stale_marker(self):
        self.assertEqual(launcher.status(self.out, self.ident)['status'], 'none')
        self.out.mkdir()
        (self.out / (self.ident + '.running')).write_text(json.dumps({'pid': 123456789}))
        with patch.object(launcher.os, 'kill', side_effect=ProcessLookupError):
            self.assertEqual(launcher.status(self.out, self.ident)['status'], 'interrupted')

    def test_prompt_limit(self):
        self.proposal['problem'] = '\u00e9' * 32768
        result = self.run_plan()
        self.assertEqual(result['status'], 'failed')
        self.assertIn('32 KB', result['error'])
        self.runner.assert_not_called()

    def test_bugfix_prompt_byte_identical(self):
        expected = (
            f'Plan this approved code proposal for {self.root.name}. Answer with the planner JSON only.\n'
            '{"title": "Fix", "kind": "bug", "paths": ["a.py"], "lines": [1], '
            '"problem": "bug", "evidence": "trace", "suggestion": "fix", "acceptance": ["works"]}'
        )
        _, prompt = launcher.build_command(self.root, self.proposal)
        self.assertEqual(prompt, expected)
        _, bugfix_prompt = launcher.build_command(self.root, dict(self.proposal, mode='bugfix'))
        self.assertEqual(bugfix_prompt, expected)

    def test_consolidate_prompt_and_contract(self):
        proposal = dict(
            id=self.ident,
            mode='consolidate',
            title='Deduplicate setup notes',
            kind='duplicate',
            paths=['docs/guide.md', 'docs/overview.md'],
            lines='10-25',
            problem='Duplicate setup section across two docs',
            evidence='Same instructions appear in both files',
            suggestion='Keep setup in docs/overview.md and link from docs/guide.md',
            acceptance='Only one copy remains',
            refs=[
                {'path': 'docs/guide.md', 'lines': '10-25', 'sha1': '1' * 40},
                {'path': 'docs/overview.md', 'lines': '30-45', 'sha1': '2' * 40},
            ],
            check={'id': 'exact_dupe', 'result': 'matched'},
            removes=[{'path': 'docs/guide.md', 'lines': '10-25', 'sha1': '1' * 40}],
            preserved_at=[{'path': 'docs/overview.md', 'lines': '30-45'}],
        )
        argv, prompt = launcher.build_command(self.root, proposal)
        self.assertIn('--no-session-persistence', argv)
        self.assertIsInstance(launcher.CONSOLIDATE_CONTRACT, str)
        self.assertIn(launcher.CONSOLIDATE_CONTRACT, prompt)
        self.assertIn('python3 .claude/harness/console/doc_dupes.py --loss-check '
                      '--base <rev> --proposal <queue-detail json>', prompt)
        self.assertIn('cited doc files', prompt.lower())
        self.assertIn('excluded', prompt.lower())
        self.assertIn('owner-terms', prompt.lower())
        payload = json.loads(prompt.rsplit('\n', 1)[1])
        self.assertEqual(payload['mode'], 'consolidate')
        self.assertEqual(payload['refs'], proposal['refs'])
        self.assertEqual(payload['check'], proposal['check'])
        self.assertEqual(payload['removes'], proposal['removes'])
        self.assertEqual(payload['preserved_at'], proposal['preserved_at'])
        self.assertNotIn('owner_terms', payload)
        for token in ('docs/guide.md', '10-25', '1' * 40, 'docs/overview.md', '30-45', '2' * 40):
            self.assertIn(token, prompt)
        _, owner_prompt = launcher.build_command(self.root, dict(proposal, owner_terms=True))
        self.assertIs(json.loads(owner_prompt.rsplit('\n', 1)[1])['owner_terms'], True)
        launcher.launch(self.root, proposal, self.out, runner=self.runner)
        self.assertEqual(self.runner.call_args.kwargs['input'], prompt)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PlannerLaunchTests)
    result = unittest.TextTestRunner().run(suite)
    failed = len(result.failures) + len(result.errors)
    print(f'{result.testsRun - failed} passed, {failed} failed')
    sys.exit(not result.wasSuccessful())
