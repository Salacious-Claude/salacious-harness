#!/usr/bin/env python3
"""Only session_api.py may spell a tmux command line (docs/specs/2026-12-22-session-api-design.md)."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
PATTERN = re.compile(r"""\[\s*['"]tmux['"]\s*,|Popen\(\s*\[?\s*['"]tmux|\[\s*['"]tmux['"]\s*\]\s*\+|['"]tmux['"]\s*\+|execvp\(\s*['"]tmux""")
# The `./hx start` attach replaces the process with tmux: no pane is read or written.
ALLOWED = {('templates/harness/session_api.py', None), ('templates/harness/harness.py', 'execvp')}


def sources():
    for base in ('templates', ''):
        top = os.path.join(ROOT, base)
        for dirpath, dirs, files in os.walk(top):
            rel = os.path.relpath(dirpath, ROOT)
            dirs[:] = [d for d in dirs if d not in ('tests', '__pycache__', 'node_modules', 'target', '.git', 'tests')
                       and not (base == '' and rel == '.' and d != 'templates')]
            for f in files:
                if f.endswith('.py') and (base or rel == '.'):
                    yield os.path.join(rel, f).replace('\\', '/'), os.path.join(dirpath, f)


class NoDirectTmux(unittest.TestCase):
    def test_only_session_api_runs_tmux(self):
        bad = []
        seen = set()
        for rel, path in sources():
            if rel in seen or rel == 'templates/harness/session_api.py':
                continue
            seen.add(rel)
            for n, line in enumerate(open(path, encoding='utf-8', errors='replace'), 1):
                if PATTERN.search(line) and not ('execvp' in line and rel == 'templates/harness/harness.py'):
                    bad.append('%s:%d: %s' % (rel, n, line.strip()[:100]))
        self.assertEqual(bad, [], 'direct tmux call outside session_api.py')


if __name__ == '__main__':
    unittest.main()
