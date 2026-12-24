#!/usr/bin/env python3
"""Project-local Colab job state and owner approval gates."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid


DEFAULTS = {
    'colab_gpu': 'T4',
    'colab_cu_floor': 20,
    'colab_cu_month': 200,
    'colab_cap_min': 120,
    'colab_cap_max_min': 720,
    'colab_check_s': 60,
    'colab_approval_min': 30,
}
GPUS = ('T4', 'L4', 'G4', 'A100', 'H100')
NOT_SET_UP = 'Colab is not set up'
JOB_ID = re.compile(r'\bcj-[0-9a-f]{8}\b')
_BOUND = ('id', 'script', 'script_sha256', 'args', 'gpu', 'cap_min', 'env', 'out', 'high_mem', 'no_drive')


class ColabError(Exception):
    def __init__(self, message, code=3):
        super().__init__(message)
        self.code = code


def project_root(root=None):
    return Path(root).resolve() if root is not None else Path(__file__).resolve().parents[2]


def state_dir(root=None):
    return project_root(root) / '.claude/harness/state/colab'


def _read_json(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{path.name} must contain a JSON object')
    return data


def _atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def config(root=None):
    settings = _read_json(project_root(root) / '.claude/harness/config.json')
    return {key: settings.get(key, value) for key, value in DEFAULTS.items()}


def binary():
    exe = shutil.which('colab')
    return os.path.abspath(exe) if exe is not None else None


def available():
    """Whether the optional executable is currently on PATH."""
    return binary() is not None


_DECIMAL = r'([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[-+]?\.\d+)'
_BALANCE = re.compile(rf'^\s*(?:current\s+)?balance\s*:\s*{_DECIMAL}(?:\s+compute\s+units?)?\s*$', re.I | re.M)
_RATE = re.compile(rf'^\s*(?:usage\s+)?rate\s*:\s*{_DECIMAL}(?:\s+compute\s+units?)?(?:\s*/\s*h(?:r|our)?)?\s*$', re.I | re.M)
_SIGNED_OUT = re.compile(r'\b(?:not (?:logged|signed) in|(?:please|must) (?:log|sign) in)\b', re.I)


def _number(pattern, output):
    match = pattern.search(output)
    if match:
        value = float(match[1].replace(',', ''))
        if math.isfinite(value):
            return value
    return None


def usage(root=None, *, run=None, now=None, force=False):
    """Read a recent usage sample or invoke the CLI, with unknown readings as None."""
    exe = binary()
    result = {'available': exe is not None, 'signed_in': False, 'balance': None, 'rate': None}
    if exe is None:
        return result
    path = state_dir(root) / 'usage.json'
    now = time.time() if now is None else now
    if not force:
        try:
            cached = _read_json(path)
            if cached.get('binary') == exe and 0 <= now - cached['at'] <= config(root)['colab_check_s']:
                return {key: cached[key] for key in result}
        except (OSError, ValueError, KeyError, TypeError):
            pass
    runner = subprocess.run if run is None else run
    try:
        proc = runner([exe, 'usage'], capture_output=True, text=True,
                      stdin=subprocess.DEVNULL, cwd=project_root(root), timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass
    else:
        output = proc.stdout or ''
        if proc.returncode == 0 and not _SIGNED_OUT.search(output + '\n' + (proc.stderr or '')):
            result.update(signed_in=True, balance=_number(_BALANCE, output), rate=_number(_RATE, output))
    _atomic(path, {**result, 'at': now, 'binary': exe})
    return result


@contextmanager
def _lock(root):
    directory = state_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _expire(job, now):
    approval = job.get('approval')
    if job['status'] == 'approved' and approval and now >= approval['expires_at']:
        job.update(status='expired', approval=None)


def jobs(root=None, *, now=None):
    ledger = _read_json(state_dir(root) / 'jobs.json')
    now = time.time() if now is None else now
    for job in ledger.values():
        _expire(job, now)
    return ledger


@contextmanager
def edit_jobs(root=None, *, now=None):
    """Serialize ledger mutations, including the supervisor's check and claim."""
    with _lock(root):
        ledger = jobs(root, now=now)
        yield ledger
        _atomic(state_dir(root) / 'jobs.json', ledger)


def _script_hash(path):
    digest = hashlib.sha256()
    try:
        if not Path(path).is_file():
            return None
        with open(path, 'rb') as script:
            for chunk in iter(lambda: script.read(65536), b''):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _binding(job):
    fields = {key: job[key] for key in _BOUND}
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def request(script, *, gpu=None, cap_min=None, env=(), high_mem=False, no_drive=False, root=None, now=None):
    if tripped(root):
        raise ColabError('Colab is tripped', 4)
    settings = config(root)
    gpu = settings['colab_gpu'] if gpu is None else gpu
    if gpu not in GPUS:
        raise ColabError(f'Unknown Colab GPU {gpu}. Choose {", ".join(GPUS)}.')
    cap_min = settings['colab_cap_min'] if cap_min is None else cap_min
    cap_max = settings['colab_cap_max_min']
    if not 1 <= cap_min <= cap_max:
        raise ColabError(f'Colab cap must be between 1 and {cap_max} minutes')
    env = list(env)
    if any(not value.partition('=')[0] or '=' not in value or '\0' in value for value in env):
        raise ColabError('Colab environment values must use K=V')
    script = (project_root(root) / script).resolve()
    script_sha256 = _script_hash(script)
    if script_sha256 is None:
        raise ColabError(f'Cannot read Colab script {script}')
    with edit_jobs(root, now=now) as ledger:
        if tripped(root):
            raise ColabError('Colab is tripped', 4)
        while True:
            job_id = 'cj-' + uuid.uuid4().hex[:8]
            if job_id not in ledger:
                break
        question = f'Approve Colab job {job_id} on {gpu} for up to {cap_min} min?'
        job = {'id': job_id, 'status': 'requested', 'script': str(script), 'script_sha256': script_sha256,
               'args': [], 'gpu': gpu, 'cap_min': cap_min, 'env': env, 'high_mem': high_mem,
               'no_drive': no_drive, 'out': str(state_dir(root) / job_id / 'out'),
               'created_at': time.time() if now is None else now, 'question': question}
        ledger[job_id] = job
    return job


def _job(ledger, job_id):
    if job_id not in ledger:
        raise ColabError(f'Unknown Colab job {job_id}')
    return ledger[job_id]


def allow(job_id, *, root=None, now=None):
    now = time.time() if now is None else now
    with edit_jobs(root, now=now) as ledger:
        job = _job(ledger, job_id)
        if job['status'] != 'requested':
            raise ColabError(f'Colab job {job_id} is not requested')
        if _script_hash(job['script']) != job['script_sha256']:
            raise ColabError(f'Colab script changed for {job_id}')
        approval = {'binding': _binding(job), 'expires_at': now + 60 * config(root)['colab_approval_min']}
        job.update(status='approved', approval=approval)
    return job


def consume_approval(job, *, now=None):
    """Consume a valid approval in an edit_jobs transaction before marking the job running."""
    _expire(job, time.time() if now is None else now)
    if job['status'] != 'approved' or not job.get('approval'):
        return False
    approval = job.pop('approval')
    if approval['binding'] != _binding(job) or _script_hash(job['script']) != job['script_sha256']:
        job['status'] = 'expired'
        return False
    return True


def deny(job_id, *, root=None, now=None):
    with edit_jobs(root, now=now) as ledger:
        job = _job(ledger, job_id)
        if job['status'] not in ('requested', 'approved'):
            raise ColabError(f'Colab job {job_id} has no pending request')
        job.update(status='denied', approval=None)
    return job


def tripped(root=None):
    return (state_dir(root) / 'tripped.json').exists()


def trip(reason, *, root=None, now=None):
    with _lock(root):
        if not tripped(root):
            _atomic(state_dir(root) / 'tripped.json',
                    {'reason': reason, 'at': time.time() if now is None else now})


def resume(root=None):
    with _lock(root):
        (state_dir(root) / 'tripped.json').unlink(missing_ok=True)


def _tool(payload):
    return str(payload.get('tool_name', '')).split('__')[-1].lower()


def _input(payload):
    data = payload.get('tool_input')
    return data if isinstance(data, dict) else {}


_RUNS_CODE = re.compile(r'\b(?:sh|bash|zsh|dash|eval|exec|xargs|env|ssh|tmux|watch|sudo|timeout|'
                        r'python[\d.]*|node|perl|ruby|subprocess|system|popen)\b')
_HARNESS_BUG = re.compile(r'(?:^|[\s/;&|(])(?:hx|harness\.py)\s+harness-bug\b')
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_INVOCATION = re.compile(
    r'(?:^|[\s/;&|(`])(?:(?P<hx>(?:hx|hg|harness\.py)\s+colab)|'
    r'(?P<local>colab\.py)|colab)\s+(?P<verb>[\w-]+)')


def _shell_text(payload):
    data = _input(payload)
    command = str(data.get('command') or data.get('code') or '')
    command = re.sub(r'\\\n', '', command)
    return re.sub(r'\\(.)', r'\1', command)


def _unquote(command):
    return re.sub(r"['\"\[\],]", ' ', command)


def _quoted_argument(match):
    word = match[0]
    if word[0] == '"' and ('$(' in word or '`' in word):
        return word
    return ' ' if re.search(r'\s', word) else word[1:-1]


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)^\s*\2\s*$", re.S | re.M)


def _heredoc_data(match):
    # A quoted delimiter turns expansion off, so the body is data; an unquoted one still expands $( ) and `...`.
    if match[1] or ('$(' not in match[3] and '`' not in match[3]):
        return ' '
    return match[0]


def _inert_quote(match):
    word = match[0]
    if word[0] == '"' and ('$(' in word or '`' in word):
        return word
    return ' '


def owner_only_command(payload):
    if _tool(payload) not in ('bash', 'ctx_execute'):
        return False
    command = _shell_text(payload)
    # DEMO 2026-12-03: quoted --detail/--note text of ./hx harness-bug is data, even when it names colab verbs.
    # DEMO 20261205-070759: a backtick inside single quotes is data too; only $( or a backtick bash expands
    # (unquoted or in double quotes) still sends the command to the full check.
    bug_text = _QUOTED.sub(_inert_quote, command) if _tool(payload) == 'bash' else command
    if _tool(payload) == 'bash' and _HARNESS_BUG.search(command) and '$(' not in bug_text and '`' not in bug_text:
        command = bug_text
    elif _tool(payload) == 'bash':
        # DEMO 20261205-070759: a heredoc body is cut before the code check, so `colab exec` quoted in text
        # appended to a file no longer reads as a shell running code; `bash <<'EOF'` still keeps its body.
        data = _HEREDOC.sub(_heredoc_data, command)
        if not _RUNS_CODE.search(data):
            command = _QUOTED.sub(_quoted_argument, data)
    for match in _INVOCATION.finditer(_unquote(command)):
        verb = match['verb']
        if verb == 'pay':
            return True
        if match['hx'] or match['local']:
            if verb in ('allow', 'resume'):
                return True
        elif verb in ('run', 'new', 'exec', 'repl', 'ssh'):
            return True
    return False


def _colab_questions(questions):
    if isinstance(questions, list):
        for question in questions:
            if isinstance(question, dict) and question.get('header') == 'Colab':
                yield question.get('question')


def question_forged(payload):
    data = _input(payload)
    return (_tool(payload) == 'askuserquestion' and bool(data.get('answers')) and
            any(True for _ in _colab_questions(data.get('questions'))))


def approved_job(payload):
    """Return the job named in an answered Colab question, if the owner approved it."""
    if _tool(payload) != 'askuserquestion' or _input(payload).get('answers'):
        return None
    response = payload.get('tool_response')
    if not isinstance(response, dict) or not isinstance(response.get('answers'), dict):
        return None
    questions = _input(payload).get('questions', response.get('questions'))
    for question in _colab_questions(questions):
        if isinstance(question, str):
            answer = response['answers'].get(question)
            ids = set(JOB_ID.findall(question))
            if len(ids) == 1 and isinstance(answer, str) and answer.startswith('Approve'):
                return ids.pop()
    return None


_STATE_FILE = r'(?:jobs|tripped)\.json'
_STATE_PATH = rf'(?:[^\s<>;&|()]*?/)?state/colab/{_STATE_FILE}(?![\w.-])'
_MUTATION = re.compile(r'\b(?:rm|mv|cp|tee|touch|truncate|ln|dd|shred|unlink|remove|rename|replace|'
                       r'write_text|write_bytes)\b|\b(?:sed|perl|awk)\s+-\S*i')


def state_write_forged(payload):
    tool = _tool(payload)
    data = _input(payload)
    cwd = str(payload.get('cwd') or '')
    if tool in ('write', 'edit', 'multiedit', 'notebookedit'):
        path = str(data.get('file_path') or data.get('notebook_path') or '')
        path = os.path.normpath(os.path.join(cwd, path).replace('\\', '/'))
        return bool(re.search(rf'(?:^|/)state/colab/{_STATE_FILE}$', path))
    if tool not in ('bash', 'ctx_execute'):
        return False
    command = _unquote(_shell_text(payload))
    target = _STATE_PATH
    if re.search(r'(?:^|/)state/colab/?$', cwd) or re.search(r'\bcd\s+\S*state/colab(?:/|\W|$)', command):
        target = rf'(?:{_STATE_PATH}|(?<![\w.-]){_STATE_FILE}(?![\w.-]))'
    for segment in re.split(r'[;&|\n]', command):
        if not re.search(target, segment):
            continue
        if (_MUTATION.search(segment) or re.search(rf'>\s*{target}', segment) or
                re.search(rf'\bopen\s*\(.*{target}\s+(?:mode\s*=\s*)?'
                          r'(?:[wax][b+t]*|r[bt]?\+[bt]?)(?=\s|\))', segment)):
            return True
    return False


def status(root=None, *, run=None, force=False):
    sample = usage(root, run=run, force=force)
    if not sample['signed_in']:
        return {**sample, 'pct': None, 'tone': '', 'note': NOT_SET_UP, 'tripped': False, 'running': 0}
    settings = config(root)
    balance = sample['balance']
    latched = tripped(root)
    running = sum(job['status'] == 'running' for job in jobs(root).values())
    pct = None if balance is None else 100 * (1 - balance / settings['colab_cu_month'])
    tone = 'green'
    if latched or (balance is not None and balance < settings['colab_cu_floor']):
        tone = 'red'
    elif balance is not None and balance < 2 * settings['colab_cu_floor']:
        tone = 'amber'
    note = 'COLAB TRIPPED' if latched else 'Colab balance unknown' if balance is None else ''
    return {**sample, 'pct': pct, 'tone': tone, 'note': note, 'tripped': latched, 'running': running}


def _parser():
    parser = argparse.ArgumentParser(prog='hx colab')
    parser.add_argument('--json', action='store_true')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('status', 'usage', 'jobs', 'request', 'allow', 'deny', 'run', 'stop', 'resume', 'log', 'drive-ok'):
        command = commands.add_parser(name)
        command.add_argument('--json', action='store_true', default=argparse.SUPPRESS)
        if name in ('allow', 'deny', 'run', 'stop', 'log', 'drive-ok'):
            command.add_argument('job_id')
        if name == 'request':
            command.add_argument('script')
            command.add_argument('--gpu')
            command.add_argument('--cap-min', type=int)
            command.add_argument('--env', action='append', default=[])
            command.add_argument('--high-mem', action='store_true')
            command.add_argument('--no-drive', action='store_true')
    return parser


def _emit(args, data, message, code=0):
    print(json.dumps(data) if args.json else message)
    return code


def _usage_line(sample):
    balance, rate = sample['balance'], sample['rate']
    balance = 'unknown' if balance is None else f'{balance:g} compute units'
    rate = 'unknown' if rate is None else f'{rate:g}/hr'
    return f'Colab balance: {balance}, usage rate: {rate}'


DRIVE_FIFO = 'drive_enter'


def drive_ok(job_id, root=None):
    """Press Enter for the waiting Drive mount of a running job: the supervisor runs
    `colab drivemount` with stdin on a FIFO, so the mount waits until the owner has signed in on the Google page."""
    job = _job(jobs(root), job_id)
    if job['status'] != 'running':
        raise ColabError(f"Colab job {job['id']} is not running")
    path = state_dir(root) / job['id'] / DRIVE_FIFO
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except (FileNotFoundError, OSError):
        raise ColabError(f"Colab job {job['id']} is not waiting for a Drive sign-in")
    try:
        os.write(fd, b'\n')
    finally:
        os.close(fd)
    return job


def _dispatch(args, root, run):
    command = args.command
    if command == 'drive-ok':
        job = drive_ok(args.job_id, root=root)
        return _emit(args, {'id': job['id'], 'drive_ok': True}, f"Colab job {job['id']}: Drive sign-in confirmed")
    if command == 'status':
        sample = status(root, run=run, force=True)
    else:
        sample = usage(root, run=run, force=True)
    if not sample['signed_in']:
        return _emit(args, {**sample, 'note': NOT_SET_UP}, NOT_SET_UP, 2)
    if command == 'status':
        note = f", {sample['note']}" if sample['note'] else ''
        return _emit(args, sample, f"{_usage_line(sample)}, running: {sample['running']}{note}")
    if command == 'usage':
        return _emit(args, sample, _usage_line(sample))
    if command == 'jobs':
        rows = list(jobs(root).values())
        return _emit(args, {'jobs': rows}, '\n'.join(f"{job['id']} {job['status']}" for job in rows)
                     or 'No Colab jobs')
    if command == 'request':
        job = request(args.script, gpu=args.gpu, cap_min=args.cap_min, env=args.env,
                      high_mem=args.high_mem, no_drive=args.no_drive, root=root)
        return _emit(args, {**job, 'header': 'Colab'}, f"Colab: {job['question']}")
    if command in ('allow', 'deny'):
        change = allow if command == 'allow' else deny
        job = change(args.job_id, root=root)
        return _emit(args, job, f"Colab job {job['id']} {job['status']}")
    if command == 'resume':
        resume(root)
        return _emit(args, {'tripped': False}, 'Colab resumed')
    if command == 'log':
        job = _job(jobs(root), args.job_id)
        path = state_dir(root) / job['id'] / 'log.txt'
        try:
            log = path.read_text(encoding='utf-8', errors='replace')
        except FileNotFoundError:
            log = ''
        if args.json:
            return _emit(args, {'id': job['id'], 'log': log}, '')
        sys.stdout.write(log)
        return 0
    supervisor = importlib.import_module('colab_job')
    action = supervisor.start if command == 'run' else supervisor.stop
    options = {}
    if root is not None:
        options['root'] = root
    if run is not None:
        options['run'] = run
    return action(args.job_id, **options)


def main(argv=None, *, root=None, run=None):
    args = _parser().parse_args(argv)
    try:
        return _dispatch(args, root, run)
    except ColabError as exc:
        return _emit(args, {'error': str(exc)}, str(exc), exc.code)
    except (OSError, ValueError, ImportError) as exc:
        message = f'Colab: {exc}'
        return _emit(args, {'error': message}, message, 3)


if __name__ == '__main__':
    sys.exit(main())
