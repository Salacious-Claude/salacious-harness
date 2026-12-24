#!/usr/bin/env python3
"""Exercise ./hx Colab dispatch in a temporary installed project."""

from contextlib import contextmanager
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time


HARNESS = Path(__file__).resolve().parents[1]
STATE = Path('.claude/harness/state/colab')


@contextmanager
def _project(*, binary=True):
    with tempfile.TemporaryDirectory(prefix='test-hx-colab-') as tmp:
        root = Path(tmp)
        installed = root / '.claude/harness'
        (root / STATE).mkdir(parents=True)
        for name in ('harness', 'colab', 'colab_job', 'ctx_guard', 'disk_guard', 'freeze',
                     'crash_recovery', 'providers', 'spend_guard', 'mempalace_lease'):
            shutil.copyfile(HARNESS / f'{name}.py', installed / f'{name}.py')
        (installed / 'config.json').write_text(json.dumps({
            'codex': {'enabled': False}, 'disk_guard': False,
            'spend': {'enabled': False, 'gemini_plan_cache': False},
        }))
        (root / 'job.py').write_text('print("done")\n')
        hx = root / 'hx'
        hx.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} .claude/harness/harness.py "$@"\n')
        hx.chmod(0o755)
        (root / 'bin').mkdir()
        if binary:
            exe = root / 'bin/colab'
            exe.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> colab-calls\n'
                           'case "$1" in\n'
                           "  usage) printf '%s\\n' 'Current balance: 125.5 compute units' 'Usage rate: 2.5/hr' ;;\n"
                           '  stop) exit 0 ;;\n'
                           '  *) exit 1 ;;\nesac\n')
            exe.chmod(0o755)
        yield root


def _hx(root, *argv):
    env = {'PATH': str(root / 'bin'), 'CLAUDE_CONFIG_DIR': str(root / 'claude-config'),
           'HARNESS_FREEZE_FILE': str(root / 'freeze.json'),
           'HARNESS_PROVIDERS_FILE': str(root / 'providers.json'),
           'HARNESS_FIRECRAWL_LOG': str(root / 'no-firecrawl.jsonl')}   # not the real ~/.claude search log
    return subprocess.run(['./hx', *argv], cwd=root, env=env, capture_output=True, text=True, timeout=30)


def _requested_job(root):
    result = _hx(root, 'colab', 'request', 'job.py', '--json')
    assert result.returncode == 0, result
    return json.loads(result.stdout)['id']


def test_hx_colab_status_without_binary_exits_2_one_line():
    with _project(binary=False) as root:
        result = _hx(root, 'colab', 'status')
        assert (result.returncode, result.stdout, result.stderr) == (2, 'Colab is not set up\n', '')
        status = _hx(root, 'status')
        assert status.returncode == 0, status
        assert not any(line.startswith('colab:') for line in status.stdout.splitlines())


def test_hx_colab_request_prints_job_id_and_colab_question():
    with _project() as root:
        result = _hx(root, 'colab', 'request', 'job.py')
        assert (result.returncode, result.stderr) == (0, ''), result
        match = re.fullmatch(r'Colab: Approve Colab job (cj-[0-9a-f]{8}) on T4 for up to 120 min\?\n', result.stdout)
        assert match, result.stdout
        jobs = json.loads((root / STATE / 'jobs.json').read_text())
        assert jobs[match[1]]['status'] == 'requested'
        assert (root / 'colab-calls').read_text().splitlines() == ['usage']


def test_hx_colab_run_without_approval_exits_3():
    with _project() as root:
        job_id = _requested_job(root)
        result = _hx(root, 'colab', 'run', job_id)
        assert (result.returncode, result.stdout, result.stderr) == (
            3, f'Colab job {job_id} needs a live approval for the current script\n', '')


def test_hx_status_shows_colab_line_with_fake_binary():
    with _project() as root:
        job_id = 'cj-12345678'
        (root / STATE / 'jobs.json').write_text(json.dumps({job_id: {
            'status': 'running', 'started_at': time.time(), 'cap_min': 120, 'supervisor_pid': 0,
            'supervisor_restarts': 5,   # a dead supervisor is restarted up to colab_job.SUPERVISOR_RESTARTS times
        }}))
        result = _hx(root, 'status')
        assert result.returncode == 0, result
        lines = result.stdout.splitlines()
        colab_lines = [line for line in lines if line.startswith('colab:')]
        assert colab_lines == ['colab: balance 125.5 CU, rate 2.5 CU/hr, running 0, tripped no'], lines[-4:]
        (root / STATE / 'tripped.json').write_text('{"reason": "test"}')
        result = _hx(root, 'status')
        assert result.returncode == 0, result
        assert 'colab: balance 125.5 CU, rate 2.5 CU/hr, running 0, tripped yes' in result.stdout.splitlines()
        assert (root / 'colab-calls').read_text().splitlines() == [f'stop -s hx-{job_id}', 'usage']


def test_hx_colab_run_while_tripped_exits_4():
    with _project() as root:
        job_id = _requested_job(root)
        (root / STATE / 'tripped.json').write_text('{"reason": "test"}')
        result = _hx(root, 'colab', 'run', job_id)
        assert (result.returncode, result.stdout, result.stderr) == (4, 'Colab is tripped\n', '')


if __name__ == '__main__':
    for name, test in sorted(globals().items()):
        if name.startswith('test_'):
            test()
