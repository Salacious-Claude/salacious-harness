"""Private per-user permission transport. No decisions originate on this socket."""
import json
import os
import socket
import stat
import time

MAX_PAYLOAD = 65536


def private_dir(path, create=False):
    if create:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    info = os.lstat(path)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('unsafe permission runtime directory')
    return path


def socket_path(path=None):
    """Explicit paths are for isolated tests; production never uses project state."""
    if path is not None:
        private_dir(os.path.dirname(os.path.abspath(path)))
        return path
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    try:
        private_dir(runtime)
    except (OSError, ValueError, TypeError):
        directory = '/tmp/harness-console-%d' % os.getuid()
    else:
        directory = os.path.join(runtime, 'harness-console')
    return os.path.join(private_dir(directory, create=True), 'perm.sock')


def pack(message):
    data = json.dumps(message, ensure_ascii=False, allow_nan=False).encode('utf-8') + b'\n'
    if len(data) > MAX_PAYLOAD:
        raise ValueError('permission payload too large')
    return data


def read_line(stream):
    data = stream.readline(MAX_PAYLOAD + 1)
    if not data or len(data) > MAX_PAYLOAD or not data.endswith(b'\n'):
        raise ValueError('invalid permission frame')
    message = json.loads(data)
    if not isinstance(message, dict):
        raise ValueError('invalid permission message')
    return message


def ask(tool, detail, label, forever_ok, timeout, project_root='', session_id='', path=None):
    """Return (queued, answer). Once queued, failure/timeout never opens a popup."""
    queued = False
    deadline = time.monotonic() + timeout
    try:
        data = pack(dict(op='submit', tool=tool, detail=detail, label=label,
                         forever_ok=bool(forever_ok), project_root=project_root,
                         project_name=os.path.basename(project_root.rstrip('/')),
                         session_id=session_id, timeout=timeout))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(max(0.001, min(1, timeout)))
            conn.connect(socket_path(path))
            conn.sendall(data)
            with conn.makefile('rb') as stream:
                status = read_line(stream).get('status')
                if status != 'queued':
                    return False, None
                queued = True
                conn.settimeout(max(0.001, deadline - time.monotonic()))
                answer = read_line(stream).get('decision')
                if answer in ('once', 'deny') or (answer == 'forever' and forever_ok):
                    return True, answer
    except (OSError, ValueError, TypeError):
        pass
    return queued, None
