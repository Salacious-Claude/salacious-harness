"""Launch the read-only planner for an owner-approved code-scout proposal."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time


BASE_FIELDS = ('title', 'kind', 'paths', 'lines', 'problem', 'evidence', 'suggestion', 'acceptance')
CONSOLIDATE_FIELDS = ('mode', 'refs', 'check', 'removes', 'preserved_at')
CONSOLIDATE_CONTRACT = (
    'No-loss contract (mode=consolidate):\n'
    '- The plan may touch only the cited doc files in this proposal; never touch an excluded file '
    '(docs/inbox/**, RESUME.md, or append-only ## CP<n> logs) or an owner-terms file '
    '(docs/STANDING.md, CLAUDE.md, MEMORY.md, templates/CLAUDE.section.md, or agent/skill/command .md files).\n'
    '- Re-read every cited line range in refs before planning edits; do not drop facts or hard tokens '
    "from removes unless preserved in preserved_at/tracked docs or waived by the proposal's stale evidence.\n"
    '- Required acceptance check: '
    'python3 .claude/harness/console/doc_dupes.py --loss-check --base <rev> --proposal <queue-detail json>\n'
)


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("invalid proposal id")
    return value


def build_command(project_root, proposal):
    root = Path(project_root)
    config = root / '.claude/harness/config.json'
    base = shlex.split(json.loads(config.read_text()).get('claude_cmd', 'claude')) if config.exists() else ['claude']
    if not base:
        raise ValueError('empty claude_cmd')
    if any(arg.split('=')[0] in ('--model', '--fallback-model') for arg in base):
        raise ValueError('claude_cmd must not override the planner model')
    argv = base + ['-p', '--agent', 'planner', '--output-format', 'json',
                   '--allowedTools', 'Read,Grep,Glob', '--permission-mode', 'default',
                   '--no-session-persistence']
    if proposal.get('mode') == 'consolidate':
        prefix = (f'Plan this approved doc consolidation proposal for {root.name}. '
                  f'Answer with the planner JSON only.\n{CONSOLIDATE_CONTRACT}')
        fields = {key: proposal.get(key) for key in BASE_FIELDS + CONSOLIDATE_FIELDS}
        if 'owner_terms' in proposal:
            fields['owner_terms'] = proposal['owner_terms']
    else:
        prefix = f'Plan this approved code proposal for {root.name}. Answer with the planner JSON only.\n'
        fields = {key: proposal.get(key) for key in BASE_FIELDS}
    prompt = prefix + json.dumps(fields, ensure_ascii=False)
    if len(prompt.encode('utf-8')) > 32768:
        raise ValueError('proposal prompt exceeds 32 KB')
    return argv, prompt


def _spend_tripped(root):
    path = Path(root) / '.claude/harness/spend_guard.py'
    if not path.exists():
        return False
    spec = importlib.util.spec_from_file_location('_planner_spend_guard', path)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    if hasattr(guard, 'tripped') and guard.tripped():
        return True
    if hasattr(guard, 'check'):
        return guard.check('planner')['status'] == 'trip'
    if not hasattr(guard, 'tripped'):
        raise ValueError('spend guard has no supported check')
    return False


def _write(path, value):
    """Replace a JSON file without exposing partial content to status readers."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _plan(stdout):
    envelope = json.loads(stdout)
    if envelope.get('is_error'):
        raise ValueError(str(envelope.get('result', 'planner reported is_error')))
    result = envelope['result'].strip()
    if result.startswith('```'):
        result = re.sub(r'^```(?:json)?\s*\n?', '', result)
        result = re.sub(r'\s*```$', '', result)
    plan = json.loads(result)
    if not isinstance(plan, dict) or any(not isinstance(plan.get(k), list) for k in
                                          ('invariants', 'non_goals', 'slices')):
        raise ValueError('plan requires invariants, non_goals, and slices lists')
    if len(plan['slices']) > 8:
        raise ValueError('plan exceeds 8 slices')
    for part in plan['slices']:
        if not isinstance(part, dict) or not all(k in part for k in
                                                ('id', 'goal', 'files_owned', 'acceptance')):
            raise ValueError('slice requires id, goal, files_owned, and acceptance')
        if (not all(isinstance(part[k], str) and part[k] for k in ('id', 'goal'))
                or not all(isinstance(part[k], list) and all(isinstance(v, str) for v in part[k])
                           for k in ('files_owned', 'acceptance'))):
            raise ValueError('invalid slice field types')
    return plan, envelope.get('total_cost_usd')


def _usage(stdout=None):
    record = dict(input=0, output=0, cache_read=0, cache_write=0, partial=False)
    try:
        metadata = json.loads(stdout)['usage']
    except (ValueError, TypeError, KeyError):
        metadata = {}
    for source, key in (('input_tokens', 'input'), ('output_tokens', 'output'),
                        ('cache_read_input_tokens', 'cache_read'),
                        ('cache_creation_input_tokens', 'cache_write')):
        value = metadata.get(source) if isinstance(metadata, dict) else None
        if type(value) is int and value >= 0:
            record[key] = value
        else:
            record['partial'] = True
    return record


def launch(project_root, proposal, out_dir, timeout=1800, runner=subprocess.run, spend_check=None, env=None):
    """env: the console passes voice_env() so a console-started backend finds ~/.local/bin/claude
    (owner 2026-11-23: the planner failed with "No such file or directory: 'claude'")."""
    answer = {'status': 'failed', 'plan_path': None, 'error': None, 'usage': _usage()}
    try:
        ident = _id(proposal.get('id'))
    except Exception as exc:
        return dict(answer, failure_kind='harness_bug', error=str(exc)[:2000])
    try:
        trip = spend_check() if spend_check is not None else _spend_tripped(project_root)
        if trip:
            return dict(answer, status='refused', failure_kind='refused', error='planner spend guard tripped')
    except Exception as exc:
        return dict(answer, failure_kind='harness_bug', error='spend guard failed (' + type(exc).__name__ + ')')
    directory = Path(out_dir)
    marker = directory / (ident + '.running')
    destination = directory / (ident + '.json')
    failure = directory / (ident + '.error.json')
    try:
        directory.mkdir(parents=True, exist_ok=True)
        argv, prompt = build_command(project_root, proposal)
        _write(marker, {'pid': os.getpid(), 'started': time.time()})
        extra = {'env': env} if env is not None else {}
        completed = runner(argv, cwd=str(project_root), input=prompt, capture_output=True,
                           text=True, timeout=timeout, **extra)
        answer['usage'] = _usage(completed.stdout)
        try:
            refusal = json.loads(completed.stdout)
        except (ValueError, TypeError):
            refusal = {}
        if (completed.returncode != 7 and isinstance(refusal, dict)
                and refusal.get('failure_kind') == 'refused'
                and refusal.get('status') == 'refused'):
            return dict(answer, status='refused', failure_kind='refused', error='planner spend refused')
        if completed.returncode:
            raise ValueError(f'planner exited {completed.returncode}: {completed.stderr}')
        envelope = json.loads(completed.stdout)
        if 'proposal_id' in envelope and envelope['proposal_id'] != ident:
            raise ValueError('wrong proposal identity')
        plan, cost = _plan(completed.stdout)
        if 'proposal_id' in plan and plan['proposal_id'] != ident:
            raise ValueError('wrong proposal identity')
        # The CLI's total_cost_usd is what the run would cost at API prices; on a subscription login nothing
        # is billed per token (owner 2026-11-23: "cost" read as an API charge), so the key says estimate.
        _write(destination, {'plan': plan, 'api_price_estimate_usd': cost, 'finished': time.time(),
                             'proposal_id': ident, 'usage': answer['usage']})
        saved = json.loads(destination.read_text())
        if saved['proposal_id'] != ident or saved['plan'] != plan:
            raise ValueError('invalid saved plan artifact')
        failure.unlink(missing_ok=True)
        return dict(answer, status='done', plan_path=str(destination))
    except Exception as exc:
        if isinstance(exc, subprocess.TimeoutExpired):
            answer['usage'] = _usage(exc.stdout)
        answer['failure_kind'] = 'harness_bug'
        answer['error'] = (str(exc) or type(exc).__name__)[:2000]
        _write(failure, answer)
        return answer
    finally:
        marker.unlink(missing_ok=True)


def status(out_dir, id):
    ident = _id(id)
    directory = Path(out_dir)
    answer = {'status': 'none', 'plan_path': None, 'error': None}
    try:
        marker = directory / (ident + '.running')
        if marker.exists():
            pid = json.loads(marker.read_text())['pid']
            if not isinstance(pid, int) or pid <= 0:
                raise ValueError('invalid running pid')
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return dict(answer, status='interrupted')
            except PermissionError:
                pass
            return dict(answer, status='running')
        failure = directory / (ident + '.error.json')
        if failure.exists():
            return dict(answer, status='failed', error=json.loads(failure.read_text())['error'])
        plan = directory / (ident + '.json')
        if plan.exists():
            return dict(answer, status='done', plan_path=str(plan))
        return answer
    except Exception as exc:
        return dict(answer, status='interrupted', error=str(exc)[:2000])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--proposal', required=True)
    parser.add_argument('--out', required=True)
    args = parser.parse_args()
    print(json.dumps(launch(args.project, json.loads(Path(args.proposal).read_text()), args.out)))
