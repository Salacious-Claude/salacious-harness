#!/usr/bin/env python3
"""Update detector for the three AI CLIs the harness drives, without spending tokens (owner).

  tool_updates.py status [--refresh]   one line per tool: installed, latest or running, and what happens next
  tool_updates.py auto                 SessionStart, detached: check, then update Codex / Gemini when they are idle
  tool_updates.py apply [codex|gemini] update now (still refused while that CLI runs)
  tool_updates.py selftest             parser checks, no network and no live processes needed

Claude Code installs its own updates; the binary that runs stays the old one until a restart. The detector
compares the running binary (/proc/<claude pid>/exe) with `claude --version`, and when they differ the next
self-compaction restarts and resumes the session (ctx_guard.py stop hook -> send_compact -> send_restart).

Codex CLI and Gemini CLI are npm packages. Their installed version (package.json) is compared with
`npm view <package> version`, asked at most every `updates.check_hours` (6) hours and cached in
state/tool_updates.json. An update runs only while no process of that CLI runs (a /proc scan for its install
directory, never pgrep -f), with the version pinned, and is checked with `--version`; a failed check puts the
old version back. `updates.apply` false in config.json turns the automatic update off (status still reports).
Every step writes a line to state/compact.log.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ctx_guard as cg  # noqa: E402  (STATE, CONFIG, clog, claude_version)

CFG = cg.CONFIG.get('updates', {})
CACHE = os.path.join(cg.STATE, 'tool_updates.json')
# Machine-wide: every project's harness updates the same CLI installs.
LOCK = '/tmp/harness-tool-updates-%d.lock' % os.getuid()
VERSION_RE = re.compile(r'\d+\.\d+\.\d+(?:[-.][0-9A-Za-z.]+)?')


def codex_bin():
    return os.environ.get('HARNESS_CODEX_BIN') or next(
        (p for p in (os.path.join(cg.ROOT, '.tools/codex/node_modules/.bin/codex'),
                     os.path.expanduser('~/.local/share/claude-harness/codex/node_modules/.bin/codex'))
         if os.path.exists(p)), '')


def gemini_bin():
    import shutil
    p = shutil.which('gemini') or os.path.expanduser('~/.local/bin/gemini')
    return p if os.path.exists(p) else ''


TOOLS = {'codex': ('@openai/codex', codex_bin), 'gemini': ('@google/gemini-cli', gemini_bin)}


def version_of(text):
    m = VERSION_RE.search(text or '')
    return m.group(0) if m else ''


def newer(a, b):
    """True when version a is newer than b (numeric parts; a pre-release tail sorts before its release)."""
    def key(v):
        core, _, tail = v.partition('-')
        nums = [int(x) for x in core.split('.')[:3] if x.isdigit()]
        return nums + [0] * (3 - len(nums)), 0 if tail else 1
    try:
        return key(a) > key(b)
    except Exception:
        return False


def package_dir(binary, package):
    """The installed package directory: walk up from the binary's real path to the package.json named `package`."""
    d = os.path.dirname(os.path.realpath(binary))
    for _ in range(8):
        pj = os.path.join(d, 'package.json')
        try:
            if json.load(open(pj)).get('name') == package:
                return d
        except (OSError, ValueError):
            pass
        nd = os.path.dirname(d)
        if nd == d:
            break
        d = nd
    # A .bin symlink points into the package; failing that, look under the node_modules beside .bin.
    nm = os.path.dirname(os.path.dirname(os.path.abspath(binary)))
    cand = os.path.join(nm, *package.split('/'))
    return cand if os.path.isfile(os.path.join(cand, 'package.json')) else ''


def install_args(pkgdir, package):
    """npm arguments that install into the same place: a global install under <prefix>/lib/node_modules gets
    -g --prefix <prefix> (npm's own global prefix may differ, /usr/local here), a project install --prefix <dir>."""
    nm = pkgdir[:-len(package)].rstrip('/')
    if os.path.basename(nm) != 'node_modules':
        return None
    parent = os.path.dirname(nm)
    if os.path.basename(parent) == 'lib':
        return ['-g', '--prefix', os.path.dirname(parent)]
    return ['--prefix', parent]


def needles(binary, pkgdir, package):
    """Paths whose presence in a process's cmdline or exe means that CLI is running."""
    nm = pkgdir[:-len(package)].rstrip('/')
    out = {os.path.abspath(binary), os.path.realpath(binary), pkgdir + '/'}
    if not os.path.basename(os.path.dirname(nm)) == 'lib':
        out.add(nm + '/')     # a project install: its platform binary packages sit in the same node_modules
    return sorted(out)


def running_pids(marks):
    own = {os.getpid(), os.getppid()}
    hits = []
    for e in os.listdir('/proc'):
        if not e.isdigit() or int(e) in own:
            continue
        try:
            args = open('/proc/%s/cmdline' % e, 'rb').read().decode(errors='replace').split('\0')
        except OSError:
            continue
        try:
            args.append(os.path.realpath('/proc/%s/exe' % e))
        except OSError:
            pass
        if any(a == m.rstrip('/') or a.startswith(m) for a in args if a for m in marks):
            hits.append(int(e))
    return hits


def load_cache():
    try:
        return json.load(open(CACHE))
    except (OSError, ValueError):
        return {}


def save_cache(c):
    os.makedirs(cg.STATE, exist_ok=True)
    tmp = CACHE + '.tmp'
    json.dump(c, open(tmp, 'w'), indent=1, sort_keys=True)
    os.replace(tmp, CACHE)


def latest(package, refresh=False):
    """npm's latest version, cached for updates.check_hours; '' when the registry cannot be asked."""
    c = load_cache()
    hit = c.get(package, {})
    if not refresh and hit.get('latest') and time.time() - hit.get('at', 0) < float(CFG.get('check_hours', 6)) * 3600:
        return hit['latest']
    try:
        r = subprocess.run(['npm', 'view', package, 'version'], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        v = version_of(r.stdout) if r.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        v = ''
    if v:
        c[package] = {'latest': v, 'at': int(time.time())}
        save_cache(c)
        return v
    return hit.get('latest', '')


def npm_tool(name, refresh=False):
    package, find = TOOLS[name]
    b = find()
    info = {'name': name, 'package': package, 'bin': b, 'installed': '', 'latest': '', 'dir': '', 'busy': []}
    if not b:
        return info
    info['dir'] = package_dir(b, package)
    try:
        info['installed'] = json.load(open(os.path.join(info['dir'], 'package.json'))).get('version', '')
    except (OSError, ValueError):
        pass
    info['latest'] = latest(package, refresh)
    if info['dir']:
        info['busy'] = running_pids(needles(b, info['dir'], package))
    return info


def claude_pid():
    """The Claude Code process: CLAUDE_PID when set (Bash tool), else the nearest ancestor running a claude binary."""
    if os.environ.get('CLAUDE_PID', '').isdigit():
        return int(os.environ['CLAUDE_PID'])
    pid = os.getppid()
    for _ in range(8):
        try:
            exe = os.path.realpath('/proc/%d/exe' % pid)
            argv0 = open('/proc/%d/cmdline' % pid, 'rb').read().split(b'\0')[0].decode(errors='replace')
            if os.path.basename(argv0) == 'claude' or os.path.basename(os.path.dirname(exe)) == 'versions':
                return pid
            pid = int(open('/proc/%d/stat' % pid).read().rsplit(')', 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return 0
        if pid <= 1:
            return 0
    return 0


def claude_state(pid=None):
    """(pid, running, installed): running = the version directory name of /proc/<pid>/exe."""
    pid = claude_pid() if pid is None else pid
    running = ''
    if pid:
        try:
            running = version_of(os.path.basename(os.path.realpath('/proc/%d/exe' % pid)))
        except OSError:
            pass
    return pid, running, version_of(cg.claude_version())


def claude_restart(session_id, pid=None):
    """'' when the running Claude Code is the installed one, else the JSON the stop hook hands to sendcompact so
    the session restarts on the new version after the compaction: {pid, command, version, running}."""
    pid, running, installed = claude_state(pid)
    if not (pid and running and installed and session_id) or running == installed:
        return ''
    try:
        argv = [a for a in open('/proc/%d/cmdline' % pid, 'rb').read().decode().split('\0') if a]
    except OSError:
        return ''
    from harness import restart_command
    return json.dumps({'pid': str(pid), 'command': restart_command(argv, session_id, os.environ.get('CLAUDE_CONFIG_DIR', '')),
                       'version': installed, 'running': running})


def codex_job_running():
    try:
        q = json.load(open(os.path.join(cg.STATE, 'codex', 'queue.json')))
        return [t for t, v in q.get('tasks', {}).items() if v.get('state') == 'RUNNING']
    except (OSError, ValueError, AttributeError):
        return []


def run_version(binary):
    try:
        r = subprocess.run([binary, '--version'], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return version_of(r.stdout + r.stderr) if r.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def npm_install(info, version):
    args = install_args(info['dir'], info['package'])
    cmd = ['npm', 'install'] + args + ['--no-audit', '--no-fund', '%s@%s' % (info['package'], version)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout + r.stderr).strip().split('\n')[-1][:200]
    except (OSError, subprocess.SubprocessError) as ex:
        return 1, str(ex)[:200]


def apply_one(name, force=False):
    """Update one npm CLI to npm's latest. Returns (rc, line): 0 updated or current, 2 deferred, 1 failed."""
    info = npm_tool(name, refresh=force)
    old, new = info['installed'], info['latest']
    if not info['bin'] or not info['dir'] or not old:
        return 0, '%s: not installed' % name
    if not new:
        return 2, '%s %s: npm registry not reachable' % (name, old)
    if not newer(new, old):
        return 0, '%s %s: current' % (name, old)
    if install_args(info['dir'], info['package']) is None:
        return 1, '%s %s -> %s: install directory %s not understood; update by hand' % (name, old, new, info['dir'])
    if info['busy']:
        return 2, '%s %s -> %s deferred: running as pid %s' % (name, old, new, ','.join(map(str, info['busy'][:5])))
    if name == 'codex' and codex_job_running():
        return 2, '%s %s -> %s deferred: Codex job %s running' % (name, old, new, ','.join(codex_job_running()))
    rc, tail = npm_install(info, new)
    got = run_version(info['bin']) if rc == 0 else ''
    if rc == 0 and got == new:
        return 0, '%s updated %s -> %s' % (name, old, new)
    back, btail = npm_install(info, old)
    bgot = run_version(info['bin']) if back == 0 else ''
    return 1, ('%s update %s -> %s failed (npm rc %d, --version %r: %s); old version %s' % (
        name, old, new, rc, got, tail, 'restored' if bgot == old else 'NOT restored (%s)' % btail))


def locked(fn):
    with open(LOCK, 'a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 2, 'another update check is running'
        return fn()


def cmd_apply(names, force):
    def go():
        rcs = []
        for n in names:
            rc, line = apply_one(n, force)
            print(line)
            if rc != 0 or 'updated' in line:
                cg.clog('tool update: ' + line)
            rcs.append(rc)
        return max(rcs or [0]), ''
    rc, why = locked(go)
    if why:
        print(why)
    return rc


def status_lines(refresh=False):
    pid, running, installed = claude_state()
    if not running:
        c = 'claude: installed %s; running version unknown (no Claude Code process above this one)' % (installed or '?')
    elif running == installed:
        c = 'claude: %s, current (Claude Code installs its own updates)' % running
    else:
        c = 'claude: running %s, installed %s -> restart and resume at the next self-compaction' % (running, installed)
    out = [c]
    auto = CFG.get('apply', True)
    for n in TOOLS:
        i = npm_tool(n, refresh)
        if not i['bin'] or not i['installed']:
            out.append('%s: not installed' % n)
        elif not i['latest']:
            out.append('%s: %s, latest unknown (npm registry not reachable)' % (n, i['installed']))
        elif newer(i['latest'], i['installed']):
            nxt = ('deferred while running (pid %s)' % ','.join(map(str, i['busy'][:3])) if i['busy']
                   else 'at the next session start' if auto else 'run: ./hx updates --apply')
            out.append('%s: %s, latest %s -> update %s' % (n, i['installed'], i['latest'], nxt))
        else:
            out.append('%s: %s, current' % (n, i['installed']))
    try:
        import release_watch
        import route_run
        key = route_run.default_free_key() or None
        lines = release_watch.status_lines(cg.ROOT, refresh=refresh, fetch=release_watch.fetch, key=key)
        out += ['models: ' + str(x) for x in lines]
    except Exception as ex:
        out.append('models: release watch failed: %s' % type(ex).__name__)
    return out


def selftest():
    fails = []

    def ok(cond, what):
        if not cond:
            fails.append(what)
    ok(version_of('codex-cli 0.169.0') == '0.169.0', 'codex --version parse')
    ok(version_of('2.1.329 (Claude Code)') == '2.1.329', 'claude --version parse')
    ok(version_of('/home/x/.local/share/claude/versions/2.1.330') == '2.1.330', 'exe path parse')
    ok(newer('0.171.0', '0.169.0') and not newer('0.169.0', '0.171.0') and not newer('0.70.0', '0.70.0'), 'newer()')
    ok(newer('0.10.0', '0.9.9') and newer('1.0.0', '1.0.0-rc.1') and not newer('1.0.0-rc.1', '1.0.0'), 'newer() edge')
    ok(install_args('/h/.local/lib/node_modules/@google/gemini-cli', '@google/gemini-cli') == ['-g', '--prefix', '/h/.local'],
       'global install keeps its prefix')
    ok(install_args('/h/share/codex/node_modules/@openai/codex', '@openai/codex') == ['--prefix', '/h/share/codex'],
       'project install keeps its directory')
    ok(install_args('/opt/odd/@openai/codex', '@openai/codex') is None, 'odd layout refused')
    m = needles('/h/share/codex/node_modules/.bin/codex', '/h/share/codex/node_modules/@openai/codex', '@openai/codex')
    ok('/h/share/codex/node_modules/' in m, 'project install: its whole node_modules counts as running')
    m = needles('/h/.local/bin/gemini', '/h/.local/lib/node_modules/@google/gemini-cli', '@google/gemini-cli')
    ok('/h/.local/lib/node_modules/' not in m and '/h/.local/bin/gemini' in m, 'global install: only its own package')
    ok(running_pids(['/nonexistent/harness-selftest/']) == [], 'process scan finds nothing for a missing path')
    me = os.path.realpath(sys.executable)
    ok(os.getpid() not in running_pids([me]), 'process scan skips itself')
    ok(claude_restart('S1', pid=os.getpid()) == '', 'no restart when the process is not a Claude Code version')
    try:
        import release_watch

        def _no_net(url, headers=None):
            raise RuntimeError('selftest: no network')
        with tempfile.TemporaryDirectory(prefix='hx-relwatch-') as d:
            res = release_watch.status_lines(d, refresh=True, fetch=_no_net, key=None)
        ok(isinstance(res, list), 'release watch: a failing fetch gives a list, no exception')
    except Exception as ex:
        ok(False, 'release watch: a failing fetch gives a list, no exception (%s)' % type(ex).__name__)
    print('tool_updates selftest: %s, %d failures%s' % ('PASS' if not fails else 'FAIL', len(fails),
                                                         ''.join('\n  FAIL ' + f for f in fails)))
    return 1 if fails else 0


def main():
    a = sys.argv[1:]
    cmd = a[0] if a else 'status'
    if cmd == 'status':
        print('\n'.join(status_lines('--refresh' in a)))
        return 0
    if cmd == 'apply':
        names = [n for n in a[1:] if n in TOOLS] or list(TOOLS)
        return cmd_apply(names, force=True)
    if cmd == 'auto':
        try:
            if not CFG.get('apply', True):
                return 0
            return cmd_apply(list(TOOLS), force=False)
        except BaseException as ex:
            cg.clog('tool update crashed: %s: %s' % (type(ex).__name__, ex))
            return 1
    if cmd == 'selftest':
        return selftest()
    print(__doc__.strip())
    return 1


if __name__ == '__main__':
    sys.exit(main())
