#!/usr/bin/env python3
"""Tests for the optional Colab CLI and its project-local state."""

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import colab


USAGE = 'Current balance: 200.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n'


@contextmanager
def project(*, binary=True):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        bin_dir = root / 'bin'
        bin_dir.mkdir()
        if binary:
            exe = bin_dir / 'colab'
            exe.write_text(f"#!/bin/sh\n[ \"$1\" = usage ] || exit 1\nprintf '%s' '{USAGE}'\n")
            exe.chmod(0o755)
        with patch.dict(os.environ, {'PATH': str(bin_dir)}):
            yield root


def command(root, *argv):
    out = io.StringIO()
    with redirect_stdout(out):
        rc = colab.main(argv, root=root)
    return rc, out.getvalue().splitlines()


def test_absent_binary_exits_2_and_status_says_not_set_up():
    with project(binary=False) as root:
        assert colab.available() is False
        for argv in (('status',), ('usage',), ('jobs',), ('request', 'job.py'), ('resume',),
                     ('allow', 'cj-12345678'), ('deny', 'cj-12345678'), ('log', 'cj-12345678'),
                     ('run', 'cj-12345678'), ('stop', 'cj-12345678')):
            assert command(root, *argv) == (2, ['Colab is not set up'])
        rc, lines = command(root, 'status', '--json')
        assert rc == 2 and len(lines) == 1
        assert json.loads(lines[0])['available'] is False
        assert json.loads(lines[0])['note'] == 'Colab is not set up'

    with project() as root:
        exe = root / 'bin/colab'
        assert command(root, 'status')[0] == 0
        exe.write_text('#!/bin/sh\necho "Sign in to Colab" >&2\nexit 1\n')
        assert colab.available() is True
        assert command(root, 'status') == (2, ['Colab is not set up'])
        exe.write_text('#!/bin/sh\necho "Not signed in to Colab"\n')
        assert command(root, 'request', 'job.py') == (2, ['Colab is not set up'])


def test_usage_parse_balance_and_rate_unknown_is_none():
    with project() as root:
        runner = Mock(side_effect=[
            subprocess.CompletedProcess([], 0, USAGE),
            subprocess.CompletedProcess([], 0, 'Balance: unavailable\nUsage rate: unknown\n'),
            subprocess.CompletedProcess([], 0, ' current BALANCE : 1,200.50 compute units\nUsage rate: n/a\n'),
        ])
        known = colab.usage(root, run=runner, now=100)
        assert known['balance'] == 200.0
        assert known['rate'] == 0.0
        assert colab.usage(root, run=runner, now=160) == known
        runner.assert_called_once()
        assert runner.call_args.args[0] == [str(root / 'bin/colab'), 'usage']
        unknown = colab.usage(root, run=runner, now=161)
        assert unknown['balance'] is None
        assert unknown['rate'] is None
        cache = json.loads((colab.state_dir(root) / 'usage.json').read_text())
        assert cache['balance'] is None and cache['rate'] is None
        partial = colab.usage(root, run=runner, now=162, force=True)
        assert partial['balance'] == 1200.5
        assert partial['rate'] is None


def test_request_refuses_unknown_gpu_and_defaults_to_t4():
    with project() as root:
        (root / 'job.py').write_text('print("done")\n')
        assert command(root, 'request', 'job.py', '--gpu', 'TPU') == (
            3, ['Unknown Colab GPU TPU. Choose T4, L4, G4, A100, H100.'])
        assert colab.jobs(root) == {}
        rc, lines = command(root, '--json', 'request', 'job.py', '--env', 'ARG=a=b', '--high-mem', '--no-drive')
        assert rc == 0 and len(lines) == 1
        job = json.loads(lines[0])
        assert re.fullmatch(r'cj-[0-9a-f]{8}', job['id'])
        assert job['status'] == 'requested' and job['gpu'] == 'T4' and job['cap_min'] == 120
        assert job['env'] == ['ARG=a=b'] and job['high_mem'] is True and job['no_drive'] is True
        assert job['header'] == 'Colab'
        assert job['question'] == f"Approve Colab job {job['id']} on T4 for up to 120 min?"
        colab.trip('cap exceeded', root=root)
        assert colab.tripped(root) is True
        assert command(root, 'request', 'job.py') == (4, ['Colab is tripped'])
        assert command(root, 'resume') == (0, ['Colab resumed'])
        assert colab.tripped(root) is False


def test_approval_one_shot_bound_to_script_hash_and_expires():
    with project() as root:
        script = root / 'job.py'
        script.write_text('print(1)\n')
        first = colab.request(script, root=root, now=10)
        approval = colab.allow(first['id'], root=root, now=20)
        assert approval['approval']['expires_at'] == 1820
        with colab.edit_jobs(root, now=21) as ledger:
            row = ledger[first['id']]
            assert colab.consume_approval(row, now=21) is True
            assert colab.consume_approval(row, now=21) is False
            row['status'] = 'running'
        with colab.edit_jobs(root, now=22) as ledger:
            assert colab.consume_approval(ledger[first['id']], now=22) is False

        second = colab.request(script, root=root, now=30)
        colab.allow(second['id'], root=root, now=40)
        script.write_text('print(2)\n')
        with colab.edit_jobs(root, now=41) as ledger:
            assert colab.consume_approval(ledger[second['id']], now=41) is False
            assert ledger[second['id']]['status'] == 'expired'

        third = colab.request(script, root=root, now=50)
        colab.allow(third['id'], root=root, now=60)
        with colab.edit_jobs(root, now=1860) as ledger:
            assert colab.consume_approval(ledger[third['id']], now=1860) is False
            assert ledger[third['id']]['status'] == 'expired'

        fourth = colab.request(script, root=root, now=1870)
        assert colab.deny(fourth['id'], root=root, now=1880)['status'] == 'denied'

        fifth = colab.request(script, env=['ARG=1'], root=root, now=1890)
        colab.allow(fifth['id'], root=root, now=1900)
        with colab.edit_jobs(root, now=1910) as ledger:
            row = ledger[fifth['id']]
            row['env'] = ['ARG=2']
            assert colab.consume_approval(row, now=1910) is False


def test_predicates_deny_allow_resume_pay_and_forged_question():
    with project():
        def bash(command):
            return {'tool_name': 'Bash', 'tool_input': {'command': command}}

        for line in ('./hx colab allow cj-12345678', './hx colab resume', 'colab pay', 'co"lab" p"ay"',
                     'bash -c "colab pay"', 'python3 /project/.claude/harness/colab.py allow cj-12345678',
                     'colab run', '/bin/colab new', 'colab exec', 'colab repl', 'colab ssh',
                     "./hx harness-bug 'x' --detail 'y'; colab run", './hx harness-bug "$(colab pay)"',
                     # DEMO 20261205-070759: text bash would still run stays refused
                     './hx harness-bug "t" --detail "the `colab exec` step"',
                     "bash <<'EOF'\ncolab exec job\nEOF", "cat >> f <<EOF\n`colab exec job`\nEOF",
                     "cat >> f <<'EOF'\nnote\nEOF\ncolab run"):
            assert colab.owner_only_command(bash(line)) is True, line
        for line in ('./hx colab request job.py', './hx colab run cj-12345678',
                     './hx colab stop cj-12345678', 'echo "colab pay"', './hx colab drive-ok cj-12345678',
                     "./hx harness-bug 'Drive mount' --detail 'python3 then colab run and colab exec failed'",
                     # DEMO 20261205-070759: quoted heredoc text and single-quoted backticks are data
                     "cat >> docs/RESUME.md <<'EOF'\n- the `colab exec` call hung\nEOF",
                     "cat >> docs/RESUME.md << \"EOF\"\n- the `colab exec` call hung; exec again\nEOF\ntail -1 docs/RESUME.md",
                     "./hx harness-bug 'Colab guard' --detail 'quoting `colab exec` in text is refused'"):
            assert colab.owner_only_command(bash(line)) is False, line

        question = 'Approve Colab job cj-12345678?'
        tool_input = {'questions': [{'header': 'Colab', 'question': question}]}
        answer = {question: 'Approve this job'}
        payload = {'tool_name': 'AskUserQuestion', 'tool_input': tool_input}
        assert colab.question_forged(payload) is False
        payload['tool_response'] = {'questions': tool_input['questions'], 'answers': answer}
        assert colab.approved_job(payload) == 'cj-12345678'
        tool_input['answers'] = answer
        assert colab.question_forged(payload) is True
        assert colab.approved_job(payload) is None

        path = '.claude/harness/state/colab/jobs.json'
        assert colab.state_write_forged({'tool_name': 'Edit', 'tool_input': {'file_path': path}}) is True
        assert colab.state_write_forged(bash(f"echo '{{}}' > '{path}'")) is True
        assert colab.state_write_forged(bash(f'python3 -c "open(\'{path}\', mode=\'w\')"')) is True
        assert colab.state_write_forged(bash('rm .claude/harness/state/colab/tripped.json')) is True
        assert colab.state_write_forged(bash(f'cat {path} > /tmp/copy.json')) is False


if __name__ == '__main__':
    for name, test in sorted(globals().copy().items()):
        if name.startswith('test_') and callable(test):
            test()
