#!/usr/bin/env python3
"""Pure diagnostic log normalization and before/after delta for route. No I/O.

Public functions:
- normalize(line, tree_root) -> str: strips tree_root path prefixes at path
  boundaries, drops source-location line/col numbers, and strips whitespace.
- parse(log, tree_root) -> list[str]: normalized non-empty lines in order,
  keeping duplicates.
- delta(before_log, after_log, tree_root) -> dict: multiset diff with keys
  new, fixed, new_count, fixed_count; lists capped at MAX_ITEMS (20), counts
  uncapped.
"""
import collections
import itertools
import re

MAX_ITEMS = 20

_ROOT_BEFORE = r"""(?<![^\s'"(\[{<=,;:`])"""
_ROOT_AFTER = r"""(?:[/\\]+|(?=$|[\s'"`)\]}:;,]))"""

# A file-like token: drive path, path containing a slash, or dotted name with a letter/underscore.
_PATH_LIKE = (
    r'(?:[A-Za-z]:[/\\][^\s:()]+'
    r'|[^\s:()]*[/\\][^\s:()]+'
    r'|(?=[^\s:()]*[A-Za-z_])[^\s:()/\\]+\.[^\s:()/\\]+)'
)
# An extensionless filename (e.g. Makefile) containing at least one letter/underscore.
_WORD_FILE = r'(?=[^\s:()]*[A-Za-z_])[^\s:()/\\]+'

_POS_COLON = r':\d+(?::\d+)?(?:-\d+(?::\d+)?)?'
_POS_COLON_STRICT = r'(?::\d+:\d+(?:-\d+(?::\d+)?)?(?=:|\s|$)|:\d+(?:-\d+)?(?=:))'
_POS_PAREN = r'\(\d+(?:\s*,\s*\d+){0,3}\)'

_LEAD_INTRO = (
    r'(?:(?:-->|In file included from|from|at'
    r'|(?:error|warning|note|info|fatal|ERROR|WARNING|WARN|NOTE|INFO):)\s+)?'
)

_LOCATION_PATTERNS = (
    # Python traceback: File "path", line 12[, col 3][, in func]
    (re.compile(r'^(\s*File\s+"[^"]+")(?:,\s*line\s+\d+(?:,\s*col(?:umn)?\s+\d+)?)(?=,|\s|$)'), r'\1'),
    # Stack frame: at fn (path:12:5)
    (re.compile(r'^(\s*at\s+.+?\(' + _PATH_LIKE + r')' + _POS_COLON + r'(\)\s*)$'), r'\1\2'),
    # Leading parenthesized location: path(12,5): ...
    (re.compile(r'^(\s*' + _LEAD_INTRO + _PATH_LIKE + r')' + _POS_PAREN + r'(?=\s*:|\s*$)'), r'\1'),
    # Leading colon location: path:12[:5] ...
    (re.compile(r'^(\s*' + _LEAD_INTRO + _PATH_LIKE + r')' + _POS_COLON + r'(?=:|\s|$)'), r'\1'),
    # Extensionless file location: Makefile:12: ... / Makefile:12:5 ... / Makefile(12): ...
    (re.compile(r'^(\s*' + _WORD_FILE + r')(?:' + _POS_COLON_STRICT + r'|' + _POS_PAREN + r'(?=\s*:))'), r'\1'),
    # Leading "path: line 12:" style location
    (re.compile(r'^(\s*' + _PATH_LIKE + r'):\s*line\s+\d+(?:,\s*col(?:umn)?\s+\d+)?(?=:|\s|$)'), r'\1'),
    # Indented position-only line (e.g. ESLint stylish): "  12:5  error  ..."
    (re.compile(r'^\s*\d+:\d+(?=\s+(?:error|warning|info|note|help)\b|\s{2,})'), ''),
)


def _strip_root(line, tree_root):
    root = str(tree_root or '').rstrip('/\\')
    if not root:
        return line
    pattern = re.compile(_ROOT_BEFORE + re.escape(root) + _ROOT_AFTER)
    return pattern.sub('', line)


def _strip_positions(line):
    for pattern, repl in _LOCATION_PATTERNS:
        updated, count = pattern.subn(repl, line, count=1)
        if count:
            return updated
    return line


def normalize(line, tree_root):
    """Return line with tree_root prefix and source line/col positions removed, stripped."""
    text = _strip_root(line or '', tree_root)
    text = _strip_positions(text)
    return text.strip()


def parse(log, tree_root):
    """Return normalized non-empty lines of log, in order, keeping duplicates."""
    items = []
    for raw in (log or '').splitlines():
        norm = normalize(raw, tree_root)
        if norm:
            items.append(norm)
    return items


def delta(before_log, after_log, tree_root):
    """Return multiset diff {new, fixed, new_count, fixed_count} between two logs."""
    before = collections.Counter(parse(before_log, tree_root))
    after = collections.Counter(parse(after_log, tree_root))
    new_diff = after - before
    fixed_diff = before - after
    return {
        'new': list(itertools.islice(new_diff.elements(), MAX_ITEMS)),
        'fixed': list(itertools.islice(fixed_diff.elements(), MAX_ITEMS)),
        'new_count': sum(new_diff.values()),
        'fixed_count': sum(fixed_diff.values()),
    }
