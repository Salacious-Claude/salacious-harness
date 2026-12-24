#!/usr/bin/env python3
"""Run with python3 templates/harness/tests/test_ticket_cli.py."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ticket_cli  # noqa: E402
import tickets  # noqa: E402


@contextlib.contextmanager
def _sandbox():
    previous_cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as store, tempfile.TemporaryDirectory() as work:
        with mock.patch.dict(os.environ):
            os.environ['HX_TICKETS_DIR'] = store
            os.environ.pop('HX_PROJECT_DIR', None)
            for key in tuple(os.environ):
                if key.startswith('GIT_'):
                    del os.environ[key]
            os.environ['GIT_CEILING_DIRECTORIES'] = str(Path(work).resolve().parent)
            os.chdir(work)
            try:
                yield Path(work)
            finally:
                os.chdir(previous_cwd)


def _run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = ticket_cli.main(list(argv))
    return code, out.getvalue()


def _jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_add_list_show_close_roundtrip():
    with _sandbox():
        code, output = _run('add', '--kind', 'task', 'Update notes', '--detail', 'Review draft')
        assert (code, output) == (0, 'T-0001\n')
        ticket_id = 'T-0001'

        code, output = _run('list')
        assert code == 0
        header, row = output.splitlines()
        assert header.split() == ['id', 'kind', 'status', 'project', 'age', 'title']
        assert row.split()[:3] == [ticket_id, 'task', 'open']
        assert row.endswith('Update notes')

        code, output = _run('show', ticket_id)
        assert code == 0
        assert f'id: {ticket_id}' in output and 'Review draft' in output
        assert 'Timeline:' in output and 'filed' in output.split('Timeline:', 1)[1]

        code, output = _run('close', ticket_id, '--note', 'Draft reviewed')
        assert (code, output) == (0, f'{ticket_id} closed\n')
        row = tickets.show_ticket(ticket_id)
        assert row['status'] == 'closed' and row['note'] == 'Draft reviewed'
        code, output = _run('show', ticket_id, '--json')
        assert code == 0
        assert json.loads(output) == row
        assert [entry['type'] for entry in row['timeline']] == ['filed', 'closed']


def test_list_json_fields_and_filters():
    with _sandbox():
        alpha_task = tickets.new_ticket('task', 'Review', '', 'alpha')
        alpha_bug = tickets.new_ticket('bug', 'Repair', '', 'alpha')
        beta_task = tickets.new_ticket('task', 'Document', '', 'beta')
        assert tickets.set_status(alpha_bug, 'fixed')

        code, output = _run('list', '--json')
        assert code == 0
        rows = json.loads(output)
        assert [row['id'] for row in rows] == [alpha_task, alpha_bug, beta_task]
        assert all(set(row) == {'id', 'title', 'kind', 'status', 'project', 'age', 'legacy_id'}
                   for row in rows)

        for filters, expected in (
            (('--kind', 'task'), [alpha_task, beta_task]),
            (('--status', 'fixed'), [alpha_bug]),
            (('--project', 'alpha'), [alpha_task, alpha_bug]),
            (('--kind', 'task', '--status', 'open', '--project', 'beta'), [beta_task]),
        ):
            code, output = _run('list', '--json', *filters)
            assert code == 0
            assert [row['id'] for row in json.loads(output)] == expected


def test_export_writes_supervisor_chain_and_router_decisions():
    with _sandbox() as work:
        first = tickets.new_ticket('task', 'Review output', 'Compare both reports', 'alpha')
        second = tickets.new_ticket('bug', 'Repair import', '', 'beta')
        assert tickets.event('decision', ticket=first, data={'text': 'Use both reports'})
        assert tickets.set_status(first, 'working')
        assert tickets.set_status(first, 'closed', note='Reports agree')

        picks = [
            {'phase': 'pick', 'run_id': 'a', 'inputs': {'size': 4}, 'pick': 'opus', 'reason': 'A'},
            {'phase': 'pick', 'run_id': 'b', 'inputs': {'size': 2}, 'pick': 'sonnet', 'reason': 'B'},
            {'run_id': 'c', 'inputs': {'size': 1}, 'pick': 'haiku', 'reason': 'C'},
        ]
        for data in picks:
            assert tickets.event('route_decision', data=data)
        accepted = {'verdict': 'accept'}
        rejected = {'verdict': 'reject'}
        assert tickets.event('route_decision', data={
            'phase': 'outcome', 'run_id': 'b', 'outcome': rejected,
        })
        assert tickets.event('route_decision', data={
            'phase': 'outcome', 'run_id': 'a', 'outcome': accepted,
        })

        out = work / 'export'
        code, output = _run('export', '--jsonl', '--out', str(out))
        assert code == 0, output
        decisions = _jsonl(out / 'router.jsonl')
        assert len(decisions) == 3
        assert [row['run_id'] for row in decisions] == ['a', 'b', 'c']
        assert decisions[0]['outcome'] == accepted
        assert decisions[1]['outcome'] == rejected
        assert decisions[2]['outcome'] is None
        for row, pick in zip(decisions, picks):
            assert all(row[key] == pick[key] for key in ('inputs', 'pick', 'reason'))

        chains = _jsonl(out / 'supervisor.jsonl')
        assert len(chains) == 2
        assert [row['ticket'] for row in chains] == [first, second]
        assert chains[0]['request']['title'] == 'Review output'
        assert chains[0]['request']['detail'] == 'Compare both reports'
        assert [event['type'] for event in chains[0]['actions']] == ['decision', 'status', 'closed']
        assert chains[0]['result']['status'] == 'closed'
        assert chains[0]['result']['note'] == 'Reports agree'
        assert chains[1]['request']['title'] == 'Repair import'
        assert chains[1]['actions'] == []
        assert chains[1]['result']['status'] == 'open'


def test_log_commit_emits_commit_event_and_exits_zero_outside_git():
    with _sandbox() as work:
        assert ticket_cli.main(['log-commit']) == 0
        assert tickets.read_events() == []

        with mock.patch.object(ticket_cli.subprocess, 'run', side_effect=FileNotFoundError):
            assert ticket_cli.main(['log-commit']) == 0
        assert tickets.read_events() == []

        ticket_id = tickets.new_ticket('task', 'Record a change', '', 'alpha')
        current = work / '.claude/harness/state/tickets/current'
        tickets.set_current_ticket(current, ticket_id)
        sha = 'a' * 40
        outputs = {
            'rev-parse': (sha + '\n').encode(),
            'show': b'Record change\n\nKeep the full message.\n',
            'diff-tree': b'notes.txt\0name with spaces.txt\0',
        }

        def git_result(command, **kwargs):
            assert command[0] == 'git' and kwargs['check']
            return subprocess.CompletedProcess(command, 0, stdout=outputs[command[1]])

        with mock.patch.object(ticket_cli.subprocess, 'run', side_effect=git_result):
            assert ticket_cli.main(['log-commit']) == 0
        commits = [entry for entry in tickets.read_events() if entry['type'] == 'commit']
        assert len(commits) == 1
        assert commits[0]['ticket'] == ticket_id
        assert commits[0]['data'] == {
            'sha': sha,
            'files': ['notes.txt', 'name with spaces.txt'],
            'message': 'Record change\n\nKeep the full message.\n',
        }


def test_use_sets_current_ticket():
    with _sandbox() as work, tempfile.TemporaryDirectory() as project:
        os.environ['HX_PROJECT_DIR'] = project
        ticket_id = tickets.new_ticket('request', 'Select a ticket', '', 'alpha')
        assert ticket_cli.main(['use', ticket_id]) == 0
        current = Path(project) / '.claude/harness/state/tickets/current'
        assert tickets.get_current_ticket(current) == ticket_id
        assert not (work / '.claude/harness/state/tickets/current').exists()


TESTS = [
    test_add_list_show_close_roundtrip,
    test_list_json_fields_and_filters,
    test_export_writes_supervisor_chain_and_router_decisions,
    test_log_commit_emits_commit_event_and_exits_zero_outside_git,
    test_use_sets_current_ticket,
]


if __name__ == '__main__':
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print('PASS', fn.__name__)
        except Exception as exc:
            failed += 1
            print('FAIL', fn.__name__, type(exc).__name__, exc)
    print('%d/%d passed' % (len(TESTS) - failed, len(TESTS)))
    sys.exit(1 if failed else 0)
