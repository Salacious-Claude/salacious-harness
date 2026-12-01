"""clone_version() and --print-version in install.py: python3 tests/test_public_clone.py"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_PY = os.path.join(SKILL, 'install.py')

_spec = importlib.util.spec_from_file_location('install_under_test', INSTALL_PY)
install = importlib.util.module_from_spec(_spec)
_prev = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    _spec.loader.exec_module(install)
finally:
    sys.dont_write_bytecode = _prev

_GUARD_TOOLS = os.environ.get('HARNESS_GUARD_TOOLS') or \
    os.path.join(os.path.expanduser('~'), 'oni-publish', 'tools')
GUARD = os.path.join(_GUARD_TOOLS, 'guard.py')
if not os.path.isfile(GUARD):
    GUARD = None


def load_guard():
    spec = importlib.util.spec_from_file_location('release_guard', GUARD)
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


GIT = ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false']


def git(cwd, *args):
    r = subprocess.run(GIT + list(args), cwd=cwd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError('git %s failed: %s' % (' '.join(args), r.stderr))
    return r.stdout


def make_origin_and_clone(tmp):
    """Bare origin with one commit on main (PUBLIC_RELEASE + install.py at VERSION 9.9.9), cloned to tmp/clone."""
    origin = os.path.join(tmp, 'origin.git')
    seed = os.path.join(tmp, 'seed')
    clone = os.path.join(tmp, 'clone')
    os.makedirs(seed)
    git(tmp, 'init', '-q', '--bare', '--initial-branch=main', origin)
    git(seed, 'init', '-q', '--initial-branch=main')
    with open(INSTALL_PY, encoding='utf-8') as f:
        src = f.read()
    src, n = re.subn(r"^VERSION = .*$", "VERSION = '9.9.9'", src, count=1, flags=re.M)
    assert n == 1, 'no VERSION line in install.py'
    with open(os.path.join(seed, 'install.py'), 'w', encoding='utf-8') as f:
        f.write(src)
    open(os.path.join(seed, 'PUBLIC_RELEASE'), 'w').close()
    os.makedirs(os.path.join(seed, 'templates'))
    with open(os.path.join(seed, 'templates', 'CLAUDE.public-home.md'), 'w') as f:
        f.write('# Home\n\nFix in templates/, commit on local.\n')
    git(seed, 'add', 'install.py', 'PUBLIC_RELEASE', 'templates')
    git(seed, 'commit', '-q', '-m', 'initial')
    git(seed, 'push', '-q', origin, 'main:main')
    git(tmp, 'clone', '-q', '--branch', 'main', origin, clone)
    return clone


class PublicClone(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def test_version_plain(self):
        clone = make_origin_and_clone(self.tmp)
        self.assertEqual(install.clone_version(clone), '9.9.9')

    def test_version_local_suffix(self):
        clone = make_origin_and_clone(self.tmp)
        git(clone, 'checkout', '-q', '-b', 'local', 'origin/main')
        with open(os.path.join(clone, 'note.txt'), 'w') as f:
            f.write('local change\n')
        git(clone, 'add', 'note.txt')
        git(clone, 'commit', '-q', '-m', 'local only')
        sha = git(clone, 'rev-parse', '--short', 'HEAD').strip()
        self.assertEqual(install.clone_version(clone), '9.9.9+local.' + sha)

    def test_version_no_git(self):
        folder = os.path.join(self.tmp, 'plain')
        os.makedirs(folder)
        with open(os.path.join(folder, 'install.py'), 'w') as f:
            f.write("VERSION = '9.9.9'\n")
        self.assertEqual(install.clone_version(folder), '9.9.9')

    def test_print_version_flag(self):
        clone = make_origin_and_clone(self.tmp)
        r = subprocess.run([sys.executable, 'install.py', '--print-version'], cwd=clone,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), '9.9.9')


EXCLUDE_LINES = ['CLAUDE.md', '.claude/', 'hx', 'docs/inbox/', '.gitignore', 'docs/RESUME.md', '__pycache__/']


def read_exclude(clone):
    p = os.path.join(clone, '.git', 'info', 'exclude')
    if not os.path.exists(p):
        return ''
    with open(p) as f:
        return f.read()


def has_branch(clone, name):
    r = subprocess.run(['git', 'show-ref', '--verify', '--quiet', 'refs/heads/' + name], cwd=clone)
    return r.returncode == 0


class SetupClone(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def test_setup_creates_local_and_exclude(self):
        clone = make_origin_and_clone(self.tmp)
        self.assertEqual(install.setup_clone(clone, self_host=False), [])
        self.assertEqual(git(clone, 'rev-parse', '--abbrev-ref', 'HEAD').strip(), 'local')
        self.assertEqual(git(clone, 'rev-parse', '--abbrev-ref', 'local@{u}').strip(), 'origin/main')
        lines = read_exclude(clone).split('\n')
        for want in EXCLUDE_LINES:
            self.assertEqual(lines.count(want), 1, want)
        self.assertTrue(os.path.exists(os.path.join(clone, 'CLAUDE.md')))
        self.assertEqual(git(clone, 'status', '--porcelain').strip(), '')

    def test_setup_idempotent(self):
        clone = make_origin_and_clone(self.tmp)
        self.assertEqual(install.setup_clone(clone, self_host=False), [])
        doc = os.path.join(clone, 'CLAUDE.md')
        with open(doc, 'w') as f:
            f.write('hand edited\n')
        sha = git(clone, 'rev-parse', 'local').strip()
        exclude = read_exclude(clone)
        self.assertEqual(install.setup_clone(clone, self_host=False), [])
        lines = read_exclude(clone).split('\n')
        for want in EXCLUDE_LINES:
            self.assertEqual(lines.count(want), 1, want)
        self.assertEqual(read_exclude(clone), exclude)
        self.assertEqual(open(doc).read(), 'hand edited\n')
        self.assertEqual(git(clone, 'rev-parse', 'local').strip(), sha)
        self.assertEqual(git(clone, 'rev-parse', '--abbrev-ref', 'HEAD').strip(), 'local')

    def test_setup_skips(self):
        def fresh(name):
            d = os.path.join(self.tmp, name)
            os.makedirs(d)
            return make_origin_and_clone(d)

        no_git = os.path.join(self.tmp, 'nogit')
        os.makedirs(no_git)
        open(os.path.join(no_git, 'PUBLIC_RELEASE'), 'w').close()

        no_origin = fresh('noorigin')
        git(no_origin, 'remote', 'remove', 'origin')

        dirty = fresh('dirty')
        with open(os.path.join(dirty, 'install.py'), 'a') as f:
            f.write('# dirty\n')

        other = fresh('other')
        git(other, 'checkout', '-q', '-b', 'other')

        detached = fresh('detached')
        git(detached, 'checkout', '-q', '--detach')

        for name, folder in (('no .git', no_git), ('no origin', no_origin), ('dirty', dirty),
                             ('branch other', other), ('detached', detached)):
            before = read_exclude(folder)
            notes = install.setup_clone(folder, self_host=False)
            self.assertEqual(len(notes), 1, '%s: %r' % (name, notes))
            self.assertEqual(read_exclude(folder), before, name)
            self.assertFalse(os.path.exists(os.path.join(folder, 'CLAUDE.md')), name)
            if os.path.exists(os.path.join(folder, '.git')):
                self.assertFalse(has_branch(folder, 'local'), name)

    def test_setup_private_noop(self):
        clone = make_origin_and_clone(self.tmp)
        os.remove(os.path.join(clone, 'PUBLIC_RELEASE'))
        git(clone, 'add', '-A')
        git(clone, 'commit', '-q', '-m', 'drop PUBLIC_RELEASE')
        before = read_exclude(clone)
        self.assertEqual(install.setup_clone(clone, self_host=False), [])
        self.assertEqual(read_exclude(clone), before)
        self.assertFalse(os.path.exists(os.path.join(clone, 'CLAUDE.md')))
        self.assertFalse(has_branch(clone, 'local'))
        self.assertEqual(git(clone, 'rev-parse', '--abbrev-ref', 'HEAD').strip(), 'main')

    def test_public_home_template_clean(self):
        with open(os.path.join(SKILL, 'templates', 'CLAUDE.public-home.md'), encoding='utf-8') as f:
            text = f.read()
        for want in ('templates/', 'local', 'VERSION', './hx harness-bug list', '--note'):
            self.assertIn(want, text)
        # the secret and path scan of docs/superpowers/plans/2026-11-25-public-release.md; private
        # names are checked in test_public_home_template_no_private_names from the release guard rules
        scan = [
            r'sk-[A-Za-z0-9]{20,}',
            r'AIza[0-9A-Za-z_-]{35}',
            r'ghp_[A-Za-z0-9]{36}',
            r'BEGIN [A-Z ]*PRIVATE KEY',
            r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}',
            r'/home/',
            r'/Users/',
            r'\b[A-Za-z]:[\\/]',
        ]
        for pat in scan:
            self.assertIsNone(re.search(pat, text), pat)

    @unittest.skipUnless(GUARD, 'release guard not found (set HARNESS_GUARD_TOOLS to its tools folder)')
    def test_public_home_template_no_private_names(self):
        # The private-name patterns are read from the release guard at run time, so none of them
        # is written in this file; a clone without the guard skips this check.
        with open(os.path.join(SKILL, 'templates', 'CLAUDE.public-home.md'), encoding='utf-8') as f:
            text = f.read()
        guard = load_guard()
        rules = [r for r in guard.RULES if r[0] == 'person.name'] + list(guard.HARNESS_RULES)
        self.assertGreaterEqual(len(rules), 2)
        for rule, _cat, rx in rules:
            self.assertIsNone(rx.search(text), rule)


# files the private repository tracks that the public tree does not ship
PRIVATE_ONLY = {'.gitignore', 'CLAUDE.md', 'docs/RESUME.md'}


def make_full_clone(tmp):
    """Bare origin holding the tracked tree as on disk (minus PRIVATE_ONLY, plus PUBLIC_RELEASE), cloned."""
    origin = os.path.join(tmp, 'origin.git')
    seed = os.path.join(tmp, 'seed')
    clone = os.path.join(tmp, 'clone')
    os.makedirs(seed)
    files = subprocess.run(['git', '-C', SKILL, 'ls-files', '-z'], capture_output=True, text=True,
                           check=True).stdout.split('\0')
    for rel in files:
        src = os.path.join(SKILL, rel)
        if not rel or rel in PRIVATE_ONLY or not os.path.isfile(src):
            continue
        dst = os.path.join(seed, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    open(os.path.join(seed, 'PUBLIC_RELEASE'), 'w').close()
    git(tmp, 'init', '-q', '--bare', '--initial-branch=main', origin)
    git(seed, 'init', '-q', '--initial-branch=main')
    git(seed, 'add', '-A')
    git(seed, 'commit', '-q', '-m', 'initial')
    git(seed, 'push', '-q', origin, 'main:main')
    git(tmp, 'clone', '-q', '--branch', 'main', origin, clone)
    return clone


class BareInstall(unittest.TestCase):
    """python3 install.py with no --project-dir inside a public clone installs the harness into the clone."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def run_install(self, cwd, *args):
        home = os.path.join(self.tmp, 'home')
        os.makedirs(home, exist_ok=True)
        env = dict(os.environ, HOME=home)
        return subprocess.run([sys.executable, 'install.py'] + list(args), cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=300)

    def test_bare_run_self_hosts_clean(self):
        clone = make_full_clone(self.tmp)
        r = self.run_install(clone)
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        self.assertIn('New project', r.stdout)
        self.assertTrue(os.path.exists(os.path.join(clone, '.claude', 'harness', 'config.json')))
        self.assertTrue(os.path.exists(os.path.join(clone, 'hx')))
        self.assertTrue(os.path.exists(os.path.join(clone, 'CLAUDE.md')))
        self.assertEqual(git(clone, 'rev-parse', '--abbrev-ref', 'HEAD').strip(), 'local')
        self.assertEqual(git(clone, 'status', '--porcelain').strip(), '')
        # a second bare run updates in place and stays clean
        r = self.run_install(clone)
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        self.assertEqual(git(clone, 'status', '--porcelain').strip(), '')

    def test_bare_run_stops_on_skip(self):
        clone = make_full_clone(self.tmp)
        git(clone, 'checkout', '-q', '-b', 'other')
        r = self.run_install(clone)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('on branch other', r.stdout)
        self.assertFalse(os.path.exists(os.path.join(clone, '.claude', 'harness', 'config.json')))

    def test_explicit_project_dir_into_clone_refused(self):
        clone = make_full_clone(self.tmp)
        r = self.run_install(clone, '--project-dir', clone)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('refusing to install into the skill folder', r.stderr)


if __name__ == '__main__':
    unittest.main()
