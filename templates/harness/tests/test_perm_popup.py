"""Tests for perm_popup.py. Run: python3 templates/harness/tests/test_perm_popup.py"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import perm_popup  # noqa: E402


def bash(cmd):
    return {'tool_name': 'Bash', 'tool_input': {'command': cmd}}


def edit(path, cwd='/repo', tool='Edit', key='file_path'):
    p = {'tool_name': tool, 'tool_input': {key: path}}
    if cwd is not None:
        p['cwd'] = cwd
    return p


class Recorder:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []
        self.kwargs = []

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        self.kwargs.append(kwargs)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class EligibleTests(unittest.TestCase):
    def test_false_cases(self):
        self.assertFalse(perm_popup.eligible({'tool_name': 'AskUserQuestion', 'tool_input': {}}))
        self.assertFalse(perm_popup.eligible({'tool_name': 'ExitPlanMode', 'tool_input': {}}))
        self.assertFalse(perm_popup.eligible('x'))
        self.assertFalse(perm_popup.eligible(None))
        self.assertFalse(perm_popup.eligible({'tool_input': {}}))
        self.assertFalse(perm_popup.eligible({'tool_name': '', 'tool_input': {}}))
        self.assertFalse(perm_popup.eligible({'tool_name': 5, 'tool_input': {}}))

    def test_fallback_header(self):
        p = {'tool_name': 'X', 'tool_input': {'questions': [{'a': {'header': ' Fallback '}}]}}
        self.assertFalse(perm_popup.eligible(p))
        p = {'tool_name': 'X', 'tool_input': {'header': 'fallBACK'}}
        self.assertFalse(perm_popup.eligible(p))
        p = {'tool_name': 'X', 'tool_input': {'header': 'other'}}
        self.assertTrue(perm_popup.eligible(p))

    def test_allow_fallback_text(self):
        self.assertFalse(perm_popup.eligible(bash('echo Allow-Fallback')))

    def test_true(self):
        self.assertTrue(perm_popup.eligible(bash('ls')))


class BashWidenTests(unittest.TestCase):
    def rule(self, cmd):
        return perm_popup.propose_rule(bash(cmd))

    def test_git_status(self):
        self.assertEqual(self.rule('git status'), ('Bash', 'git status *', True))

    def test_widen(self):
        self.assertEqual(self.rule('ls -la')[1], 'ls *')
        self.assertEqual(self.rule('FOO=1 npm test')[1], 'npm test *')
        self.assertEqual(self.rule('python3 templates/x.py')[1], 'python3 templates/x.py *')
        self.assertEqual(self.rule('  git status  ')[1], 'git status *')


class BashExactTests(unittest.TestCase):
    def assertExact(self, cmd):
        tool, rule, ok = perm_popup.propose_rule(bash(cmd))
        self.assertEqual((tool, rule), ('Bash', cmd.strip()))
        self.assertTrue(ok)

    def test_git_no_widen(self):
        self.assertExact('git push origin main')
        for sub in ('reset', 'clean', 'checkout', 'rebase', 'branch'):
            self.assertExact('git %s foo' % sub)

    def test_first_word(self):
        self.assertExact('rm -rf x')
        self.assertExact('sudo ls')

    def test_two_word_tool_without_subcommand(self):
        # 'git *' or 'python3 *' would allow anything: keep the exact command.
        self.assertExact('git --version')
        self.assertExact('git -C d push')
        self.assertExact("python3 -c 'print(1)'")
        self.assertExact('node -e 1')
        self.assertExact('make')

    def test_meta(self):
        self.assertExact('echo a\necho b')
        self.assertExact('echo $(date)')
        self.assertExact('ls > out')
        self.assertExact('cat a | rm b')            # one part that may not widen keeps the whole command exact
        self.assertExact('for f in a; do ls $f; done')
        self.assertExact('cat <(ls)')

    def test_compound_gets_one_rule_per_part(self):
        # 1.0.69: a forever rule for a piped command was its exact text, so it never matched again.
        r = lambda c: perm_popup.propose_rule(bash(c))
        self.assertEqual(r('cat a | grep b'), ('Bash', ['cat *', 'grep *'], True))
        self.assertEqual(r('ls; pwd'), ('Bash', ['ls *', 'pwd *'], True))
        self.assertEqual(r('cd ~/DemoGame && ./hx compact 2>&1 | tail -2'),
                         ('Bash', ['./hx compact *', 'tail *'], True))
        self.assertEqual(r('grep -E "a|b" f | tail -3'), ('Bash', ['grep *', 'tail *'], True))
        self.assertEqual(r('ls 2>/dev/null | wc -l'), ('Bash', ['ls *', 'wc *'], True))
        self.assertEqual(r('cat a | cat b')[1], 'cat *')
        self.assertFalse(r('cat .env | tail -1')[2])
        self.assertEqual(perm_popup.rule_label('Bash', ['cat *', 'grep *']), 'Bash(cat *) + Bash(grep *)')
        d = perm_popup.decision('forever', 'Bash', ['cat *', 'grep *'])
        rules = d['hookSpecificOutput']['decision']['updatedPermissions'][0]['rules']
        self.assertEqual(rules, [{'toolName': 'Bash', 'ruleContent': 'cat *'},
                                 {'toolName': 'Bash', 'ruleContent': 'grep *'}])

    def test_shlex_error(self):
        self.assertExact('echo "unbalanced')

    def test_only_assignments(self):
        self.assertExact('FOO=1')


class BashSecretTests(unittest.TestCase):
    def test_secrets(self):
        r = perm_popup.propose_rule(bash('cat .env'))
        self.assertEqual(r, ('Bash', 'cat *', False))
        r = perm_popup.propose_rule(bash('./hx spend resume'))
        self.assertEqual(r, ('Bash', './hx spend *', False))
        for cmd in ('echo API_KEY', 'cat id_rsa', 'cat credentials',
                    'cat antigravity-oauth-token'):
            self.assertFalse(perm_popup.propose_rule(bash(cmd))[2], cmd)

    def test_exact_secret_free_forever_ok(self):
        self.assertTrue(perm_popup.propose_rule(bash('rm -rf x'))[2])


class BashEmptyTests(unittest.TestCase):
    def test_empty_and_star(self):
        for cmd in ('', '   ', '*', ' * '):
            self.assertEqual(perm_popup.propose_rule(bash(cmd)), ('Bash', None, False))
        self.assertEqual(perm_popup.propose_rule(
            {'tool_name': 'Bash', 'tool_input': {}}), ('Bash', None, False))
        self.assertEqual(perm_popup.propose_rule(
            {'tool_name': 'Bash', 'tool_input': {'command': 5}}), ('Bash', None, False))


class FileToolTests(unittest.TestCase):
    def test_inside_cwd(self):
        self.assertEqual(perm_popup.propose_rule(edit('/repo/src/a.py')),
                         ('Edit', '//repo/src/**', True))

    def test_nested_inside_cwd(self):
        self.assertEqual(perm_popup.propose_rule(edit('/repo/src/x/a.py'))[1], '//repo/src/x/**')

    def test_directly_in_cwd(self):
        self.assertEqual(perm_popup.propose_rule(edit('/repo/a.py')), ('Edit', '//repo/**', True))

    def test_relative(self):
        self.assertEqual(perm_popup.propose_rule(edit('src/a.py'))[1], '//repo/src/**')

    def test_outside_cwd(self):
        self.assertEqual(perm_popup.propose_rule(edit('/other/dir/a.py')),
                         ('Edit', '//other/dir/**', True))
        self.assertEqual(perm_popup.propose_rule(edit('/repository/a.py'))[1],
                         '//repository/**')

    def test_no_cwd(self):
        self.assertEqual(perm_popup.propose_rule(edit('/other/dir/a.py', cwd=None))[1],
                         '//other/dir/**')

    def test_notebook(self):
        r = perm_popup.propose_rule(edit('/repo/nb/a.ipynb', tool='NotebookEdit',
                                         key='notebook_path'))
        self.assertEqual(r, ('NotebookEdit', '//repo/nb/**', True))

    def test_missing_path(self):
        for tool in ('Edit', 'Write', 'Read'):
            r = perm_popup.propose_rule({'tool_name': tool, 'tool_input': {}})
            self.assertEqual(r, (tool, None, False))
        r = perm_popup.propose_rule({'tool_name': 'Edit', 'tool_input': {'file_path': ''}})
        self.assertEqual(r, ('Edit', None, False))

    def test_forever_false(self):
        self.assertFalse(perm_popup.propose_rule(edit('/repo/.claude/harness/a.py'))[2])
        self.assertFalse(perm_popup.propose_rule(edit('/repo/.git/config'))[2])
        self.assertFalse(perm_popup.propose_rule(edit('/repo/.env'))[2])
        self.assertFalse(perm_popup.propose_rule(edit('/repo/api_token.txt'))[2])

    def test_claude_not_harness_ok(self):
        self.assertTrue(perm_popup.propose_rule(edit('/repo/.claude/other/a.py'))[2])


class WebFetchTests(unittest.TestCase):
    def test_host(self):
        p = {'tool_name': 'WebFetch', 'tool_input': {'url': 'https://example.com/a'}}
        self.assertEqual(perm_popup.propose_rule(p), ('WebFetch', 'domain:example.com', True))

    def test_no_host(self):
        for ti in ({'url': 'nothing'}, {}):
            p = {'tool_name': 'WebFetch', 'tool_input': ti}
            self.assertEqual(perm_popup.propose_rule(p), ('WebFetch', None, False))


class OtherToolTests(unittest.TestCase):
    def test_other(self):
        for t in ('mcp__srv__tool', 'WebSearch'):
            self.assertEqual(perm_popup.propose_rule({'tool_name': t, 'tool_input': {}}),
                             (t, None, True))


class LabelTests(unittest.TestCase):
    def test_label(self):
        self.assertEqual(perm_popup.rule_label('Bash', 'git status *'), 'Bash(git status *)')
        self.assertEqual(perm_popup.rule_label('WebSearch', None), 'WebSearch')


class DecisionTests(unittest.TestCase):
    def test_forever(self):
        self.assertEqual(perm_popup.decision('forever', 'Bash', 'ls *'), {
            'hookSpecificOutput': {
                'hookEventName': 'PermissionRequest',
                'decision': {
                    'behavior': 'allow',
                    'updatedPermissions': [{
                        'type': 'addRules',
                        'rules': [{'toolName': 'Bash', 'ruleContent': 'ls *'}],
                        'behavior': 'allow',
                        'destination': 'localSettings',
                    }],
                },
            },
        })

    def test_forever_no_rule_content(self):
        d = perm_popup.decision('forever', 'WebSearch', None)
        rules = d['hookSpecificOutput']['decision']['updatedPermissions'][0]['rules']
        self.assertEqual(rules, [{'toolName': 'WebSearch'}])
        self.assertNotIn('ruleContent', rules[0])

    def test_once(self):
        self.assertEqual(perm_popup.decision('once', 'Bash', 'ls *'), {
            'hookSpecificOutput': {'hookEventName': 'PermissionRequest',
                                   'decision': {'behavior': 'allow'}}})

    def test_deny(self):
        d = perm_popup.decision('deny', 'Bash', 'ls *')
        self.assertEqual(d['hookSpecificOutput']['decision'],
                         {'behavior': 'deny', 'message': perm_popup.DENY_MESSAGE})
        d = perm_popup.decision('deny', 'Bash', 'ls *', 'nope')
        self.assertEqual(d['hookSpecificOutput']['decision'],
                         {'behavior': 'deny', 'message': 'nope'})

    def test_none(self):
        for c in (None, 'timeout', 'closed'):
            self.assertIsNone(perm_popup.decision(c, 'Bash', 'ls *'))


class HandleTests(unittest.TestCase):
    def test_not_eligible(self):
        ask = Recorder('once')
        self.assertEqual(perm_popup.handle(
            {'tool_name': 'AskUserQuestion', 'tool_input': {}}, ask), '')
        self.assertEqual(ask.calls, [])

    def test_console_context(self):
        from unittest import mock
        ask = Recorder('once')
        payload = bash('ls')
        payload.update(session_id='session-A', cwd='/project/A')
        with mock.patch.dict(os.environ, {'CLAUDE_PROJECT_DIR': '/root/project'}):
            perm_popup.handle(payload, ask)
        self.assertEqual(ask.kwargs, [dict(project_root='/root/project', session_id='session-A')])

    def test_ask_args_and_cut(self):
        ask = Recorder('once')
        cmd = 'echo ' + 'a' * 500
        perm_popup.handle(bash(cmd), ask)
        self.assertEqual(len(ask.calls), 1)
        name, detail, label, ok = ask.calls[0]
        self.assertEqual(name, 'Bash')
        self.assertEqual(detail, cmd[:300])
        self.assertEqual(len(detail), 300)
        self.assertEqual(label, 'Bash(echo *)')
        self.assertTrue(ok)

    def test_detail_other_tools(self):
        ask = Recorder('once')
        perm_popup.handle(edit('/repo/a.py'), ask)
        self.assertEqual(ask.calls[0][1], '/repo/a.py')
        ask = Recorder('once')
        perm_popup.handle({'tool_name': 'WebFetch',
                           'tool_input': {'url': 'https://example.com/a'}}, ask)
        self.assertEqual(ask.calls[0][1], 'https://example.com/a')
        ask = Recorder('once')
        perm_popup.handle({'tool_name': 'WebSearch', 'tool_input': {'query': 'q'}}, ask)
        self.assertEqual(ask.calls[0][1], json.dumps({'query': 'q'}))
        self.assertEqual(ask.calls[0][2], 'WebSearch')

    def test_forever(self):
        out = json.loads(perm_popup.handle(bash('git status'), Recorder('forever')))
        perms = out['hookSpecificOutput']['decision']['updatedPermissions']
        self.assertEqual(perms[0]['destination'], 'localSettings')
        self.assertEqual(perms[0]['rules'], [{'toolName': 'Bash', 'ruleContent': 'git status *'}])

    def test_forever_downgraded(self):
        out = json.loads(perm_popup.handle(bash('cat .env'), Recorder('forever')))
        self.assertEqual(out['hookSpecificOutput']['decision'], {'behavior': 'allow'})

    def test_deny(self):
        out = json.loads(perm_popup.handle(bash('ls'), Recorder('deny')))
        dec = out['hookSpecificOutput']['decision']
        self.assertEqual(dec['behavior'], 'deny')
        self.assertEqual(dec['message'], perm_popup.DENY_MESSAGE)

    def test_ask_raises(self):
        self.assertEqual(perm_popup.handle(bash('ls'), Recorder(RuntimeError('x'))), '')

    def test_ask_none_or_timeout(self):
        self.assertEqual(perm_popup.handle(bash('ls'), Recorder(None)), '')
        self.assertEqual(perm_popup.handle(bash('ls'), Recorder('timeout')), '')

    def test_never_raises(self):
        self.assertEqual(perm_popup.handle(None, Recorder('once')), '')
        self.assertEqual(perm_popup.handle(bash('ls'), None), '')


if __name__ == '__main__':
    unittest.main()
