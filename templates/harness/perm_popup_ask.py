"""Ask the user for a permission decision through a Windows popup (WSL -> powershell.exe)."""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import math

import perm_console

PS1 = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'perm_popup.ps1')
DEFAULT_TIMEOUT = 540
ANSWERS = ('forever', 'once', 'deny')


def encode_payload(tool_name, detail, label, forever_ok, timeout):
    data = {
        'tool': tool_name,
        'detail': detail,
        'label': label,
        'forever_ok': bool(forever_ok),
        'timeout': int(timeout),
    }
    raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
    return base64.b64encode(raw).decode('ascii')


def ask(tool_name, detail, label, forever_ok, timeout=DEFAULT_TIMEOUT,
        run=subprocess.run, which=shutil.which, project_root=None, session_id='',
        console_path=None):
    started = time.monotonic()
    budget = timeout
    queued, answer = perm_console.ask(
        tool_name, detail, label, forever_ok, timeout,
        project_root=project_root or os.environ.get('CLAUDE_PROJECT_DIR', ''),
        session_id=session_id, path=console_path)
    if queued:
        return answer
    timeout = max(0, math.ceil(timeout - (time.monotonic() - started)))
    if timeout <= 0:
        return None
    try:
        if which('powershell.exe') is None:
            return None
        r = run(['wslpath', '-w', PS1], capture_output=True, text=True, timeout=10)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        win_path = r.stdout.strip()
        timeout = max(0, math.ceil(budget - (time.monotonic() - started)))
        if timeout <= 0:
            return None
        p = run(
            ['powershell.exe', '-NoProfile', '-NonInteractive',
             '-ExecutionPolicy', 'Bypass', '-STA',
             '-File', win_path,
             '-Payload', encode_payload(tool_name, detail, label, forever_ok, timeout)],
            capture_output=True, text=True, timeout=timeout + 30)
        if p.returncode != 0:
            return None
        answer = p.stdout.strip().lower()
        return answer if answer in ANSWERS else None
    except Exception:
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description='Show a permission popup and print the answer.')
    parser.add_argument('tool')
    parser.add_argument('detail')
    parser.add_argument('label')
    parser.add_argument('--no-forever', action='store_true')
    parser.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(argv)
    answer = ask(args.tool, args.detail, args.label, not args.no_forever,
                 timeout=args.timeout)
    print(answer if answer is not None else 'None')
    return 0


if __name__ == '__main__':
    sys.exit(main())
