#!/usr/bin/env python3
"""Disposable raw-terminal byte fixture. Only create/kill your own named session."""
import argparse
import base64
import importlib.util
import os
from pathlib import Path
import selectors
import shlex
import subprocess
import sys
import tempfile
import time
import tty

PAYLOAD = b'ASCII ' + 'λ世界'.encode() + b'\x1b[A\x1b[B\x1b[C\x1b[D\r\x03'


def log_path(name):
    import hashlib
    return Path(tempfile.gettempdir()) / ('hx-console-' + hashlib.sha256(name.encode()).hexdigest()[:20] + '.hex')


def backend_path():
    here = Path(__file__).resolve()
    for root in (here.parents[2] / 'templates', here.parents[2]):
        candidate = root / 'console' / 'backend.py'
        if candidate.is_file():
            return candidate
    raise RuntimeError('backend.py not found')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['create', 'drive', 'verify', 'serve'])
    parser.add_argument('--name', default='hx-console-m1')
    args = parser.parse_args()
    log = log_path(args.name)
    if args.action == 'serve':
        tty.setraw(sys.stdin.fileno())
        print('Console byte fixture ready\r', flush=True)
        with log.open('ab', buffering=0) as out:
            while True:
                data = os.read(sys.stdin.fileno(), 4096)
                if not data:
                    break
                out.write(data.hex().encode() + b'\n')
                os.write(sys.stdout.fileno(), data.hex().encode() + b'\r\n')
    elif args.action == 'create':
        if subprocess.run(['tmux', 'has-session', '-t', '='+args.name], stderr=subprocess.DEVNULL).returncode == 0:
            raise RuntimeError('session already exists; refusing to replace it')
        log.write_bytes(b'')
        command = shlex.join([sys.executable, str(Path(__file__).resolve()), 'serve', '--name', args.name])
        subprocess.run(['tmux', 'new-session', '-d', '-s', args.name, command], check=True)
        time.sleep(.3)
        print('fixture create: PASS ' + args.name)
    elif args.action == 'verify':
        data = bytes.fromhex(log.read_text())
        assert PAYLOAD in data, 'missing bytes: ' + data.hex()
        print('fixture verify: PASS ASCII Unicode arrows Enter Ctrl+C')
    else:
        path = backend_path()
        spec = importlib.util.spec_from_file_location('console_backend', path)
        backend = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(backend)
        child = subprocess.Popen([sys.executable, '-u', str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        def send(kind, session=None, pane=None, **fields):
            child.stdin.write(backend.encode(dict(v=1, id=kind, generation=1, type=kind,
                                                   session=session, pane=pane, **fields)))
            child.stdin.flush()
        def receive(kind):
            deadline = time.monotonic() + 10
            # Unbuffered fd avoids buffered-read/select interactions.
            while time.monotonic() < deadline:
                with selectors.DefaultSelector() as sel:
                    sel.register(child.stdout, selectors.EVENT_READ)
                    if not sel.select(max(0, deadline-time.monotonic())):
                        break
                m = backend.read_frame(child.stdout)
                if m is None:
                    raise RuntimeError('backend EOF')
                if m['type'] == 'error':
                    raise RuntimeError(m['message'])
                if m['type'] == kind:
                    return m
            raise RuntimeError('timeout waiting for ' + kind)
        # Disable Python buffering for reads used alongside select.
        child.stdout = os.fdopen(os.dup(child.stdout.fileno()), 'rb', buffering=0)
        try:
            send('hello')
            inv = receive('inventory')
            session = next(s['session'] for s in inv['sessions'] if s['name'] == args.name)
            send('open', session)
            snapshot = receive('snapshot')
            receive('ack')
            send('resize', session, snapshot['pane'], cols=100, rows=30)
            receive('ack')
            send('input', session, snapshot['pane'], data=base64.b64encode(PAYLOAD).decode())
            receive('ack')
            time.sleep(.2)
            print('fixture drive: PASS pipe handshake snapshot input acknowledgement')
        finally:
            child.stdin.close()
            child.wait(timeout=5)
        subprocess.run(['tmux', 'has-session', '-t', '='+args.name], check=True)
        print('fixture persistence: PASS session survived backend EOF')


if __name__ == '__main__':
    main()
