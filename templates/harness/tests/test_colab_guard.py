#!/usr/bin/env python3
"""Exercise Colab through the context guard's hook entry points."""

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import colab
import colab_job
import ctx_guard
import spend_guard


@contextmanager
def project():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        state = root / '.claude/harness/state'
        state.mkdir(parents=True)
        (state / 'transcript.jsonl').touch()
        binary = root / 'colab'
        binary.write_text('#!/bin/sh\n[ "$1" = usage ] || exit 1\nprintf "Balance: 200\\nRate: 0\\n"\n')
        binary.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH': directory, 'HARNESS_STATE_DIR': str(state),
                                          'TMUX': '', 'TMUX_PANE': '', 'HARNESS_INBOX_ROOT': directory,
                                          'HARNESS_CODEX_STATE': str(state), 'HARNESS_MODE_STATE': str(state / 'mode.json')}), \
                mock.patch.multiple(ctx_guard, ROOT=directory, STATE=str(state), CONFIG={},
                                    COMPACT_REQ=str(state / 'compact'), NOTES_SAID=str(state / 'notes_said'),
                                    GAVE_UP=str(state / 'gave_up'), SCREEN_WARN=str(state / 'screen_warn'),
                                    RESUME=str(root / 'RESUME.md'), PARKED=str(state / 'parked'),
                                    mark_attention=mock.Mock(), write_session_record=mock.Mock(),
                                    set_turn=mock.Mock(), start_continue=mock.Mock(), start_screen_check=mock.Mock(),
                                    effort_from_prompt=mock.Mock(), rename_note=mock.Mock(return_value=''),
                                    wait_note=mock.Mock(return_value=''),
                                    recover_crash=mock.Mock(return_value=None), last_cp=mock.Mock(return_value=('', '')),
                                    disk_note=mock.Mock(return_value=''), pending_note=mock.Mock(return_value=''),
                                    parked_block=mock.Mock(return_value=''), frozen_block=mock.Mock(return_value='')), \
                mock.patch.multiple(spend_guard, _guard=mock.Mock(), start_watcher=mock.Mock(),
                                    tripped=mock.Mock(return_value=False), gate_event=mock.Mock(return_value=''),
                                    check=mock.Mock(return_value={'status': 'ok', 'reason': ''})), \
                mock.patch.object(tempfile, 'gettempdir', return_value=directory):
            yield root


def hook(mode, **payload):
    output = io.StringIO()
    payload['transcript_path'] = os.path.join(ctx_guard.STATE, 'transcript.jsonl')
    with mock.patch.object(sys, 'argv', ['ctx_guard.py', mode]), \
            mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), redirect_stdout(output):
        assert ctx_guard.main() == 0
    return json.loads(output.getvalue()) if output.getvalue() else None


def pre_bash(command):
    return hook('pre', tool_name='Bash', tool_input={'command': command})


def assert_colab_denied(result, reason):
    assert result == {'hookSpecificOutput': {
        'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
        'permissionDecisionReason': reason +
        ' The owner can run ! ./hx colab allow JOB_ID or ! ./hx colab resume.'}}, result


def test_pre_denies_model_colab_allow_resume_and_pay():
    with project():
        for command in ('./hx colab allow cj-12345678', './hx colab resume', 'colab pay'):
            assert_colab_denied(pre_bash(command), 'Use ./hx colab for compute. Never run colab pay.')


def test_pre_denies_bare_colab_run_but_allows_hx_colab_request():
    with project():
        for verb in ('run', 'new', 'exec', 'repl', 'ssh'):
            assert_colab_denied(pre_bash(f'colab {verb}'), 'Use ./hx colab for compute. Never run colab pay.')
        assert pre_bash('./hx colab request job.py') is None


def test_pre_denies_prefilled_colab_question():
    question = 'Approve Colab job cj-12345678?'
    data = {'questions': [{'header': 'Colab', 'question': question}]}
    with project():
        assert_colab_denied(hook('pre', tool_name='AskUserQuestion',
                                 tool_input=dict(data, answers={question: 'Approve'})),
                            'Send the Colab question to the owner without answers.')
        assert hook('pre', tool_name='AskUserQuestion', tool_input=data) is None


def test_pre_denies_colab_state_writes():
    with project():
        reason = 'The harness manages Colab approval and latch files.'
        for name in ('jobs.json', 'tripped.json'):
            path = f'.claude/harness/state/colab/{name}'
            for tool in ('Write', 'Edit'):
                assert_colab_denied(hook('pre', tool_name=tool, tool_input={'file_path': path}), reason)
            assert_colab_denied(pre_bash(f'echo "{{}}" > {path}'), reason)
            assert pre_bash(f'cat {path}') is None


def test_owner_click_on_colab_question_approves_only_the_named_job():
    with project() as root:
        (root / 'job.py').write_text('print("done")\n')
        target, other = (colab.request('job.py', root=root) for _ in range(2))
        questions = [{'header': 'Colab', 'question': job['question']} for job in (other, target)]
        answers = {target['question']: 'Approve job', other['question']: 'Decline'}
        payload = {'tool_name': 'AskUserQuestion', 'tool_response': {'questions': questions, 'answers': answers}}
        hook('tool', tool_input={'questions': questions, 'answers': answers}, **payload)
        assert colab.jobs(root)[target['id']]['status'] == 'requested'
        hook('tool', tool_input={'questions': questions}, **payload)
        jobs = colab.jobs(root)
        assert jobs[target['id']]['status'] == 'approved'
        assert jobs[other['id']]['status'] == 'requested'


def test_guard_still_runs_when_colab_module_is_missing():
    with project():
        assert_colab_denied(pre_bash('./hx colab resume'), 'Use ./hx colab for compute. Never run colab pay.')
        with mock.patch.dict(sys.modules, {'colab': None, 'colab_job': None}):
            assert pre_bash('./hx spend resume') == {'hookSpecificOutput': {
                'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason':
                'Only the owner releases spend: stop and wait; the owner types ! ./hx spend resume'}}
            assert hook('start') is None
            spend_guard.check.assert_called_with('claude:start')
        with mock.patch.object(colab, 'owner_only_command', side_effect=RuntimeError('broken Colab predicate')):
            assert pre_bash('pwd') is None
            spend_guard.check.assert_called_with('claude:pre')


def test_start_and_stop_sweep_and_report_the_colab_latch():
    with project() as root, mock.patch.object(colab_job, 'sweep', wraps=colab_job.sweep) as sweep:
        assert hook('start') is None
        sweep.assert_called_once_with(root=str(root))
        sweep.reset_mock()
        colab.trip('test latch', root=root)
        note = 'COLAB TRIPPED: Colab jobs are blocked. The owner can run ! ./hx colab resume.'
        assert hook('stop') == {'systemMessage': note}
        sweep.assert_called_once_with(root=str(root))
        assert hook('start') == {'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': note}}
        assert hook('prompt') == {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': note}}
        assert pre_bash('pwd') is None
        colab.resume(root)
        assert hook('prompt') is None


if __name__ == '__main__':
    for name, test in sorted(globals().copy().items()):
        if name.startswith('test_') and callable(test):
            test()
