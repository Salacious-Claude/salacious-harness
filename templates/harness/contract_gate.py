#!/usr/bin/env python3
"""Pure contract checks for planned test names, diff test-definition gate, and judge defect quotes.

Stdlib only (imports only re); no I/O.
"""
import re

TEST_MAX = 5

# bug 20261203-001226: 'on app.test_client()' counted test_client as a named test. A method call on an
# object (word, '.', name, '(') is never a test name; a dotted test id without a call still counts.
# bug 20261203-122711: "-p 'test_sfx*.py'" counted test_sfx as a test. A name followed by a glob character
# (* or [; not ?, which can end a sentence) is a file pattern, never a test name.
_TEST_RE = re.compile(r'(?<![A-Za-z0-9_/])(test_[A-Za-z0-9_]+)(?![A-Za-z0-9_*\[]|\.[A-Za-z0-9]|\s*\()'
                      r'|(?<![A-Za-z0-9_/.])(test_[A-Za-z0-9_]+)(?=\s*\()')
# T-0234: the tail of a dotted module path ('pkg.tests.test_x') names a module; after 'test_api.' or '.TestX.' a test.
_DOTTED_RE = re.compile(r'(?<![A-Za-z0-9_])(?!test_)[a-z_][a-z0-9_]*\.$')
_MODULE_RE = re.compile(r'(?:^|[/\s])(test_[A-Za-z0-9_]+)\.[A-Za-z0-9]+(?=\s|$)')
_DEF_RE = re.compile(
    r'^\s*(?:#\[[^\]]*\]\s+)*'
    r'(?:(?:async|export|default|pub(?:\([^)]*\))?|unsafe|extern|const|static|private|protected|public)\s+)*'
    r'(?:def|function|fn|func)\s+(test_[A-Za-z0-9_]+)\b'
)
# bug 20261218-122824-DeviceHostLab: C, C++, Java and C# tests have no def keyword:
# 'static int test_x(void){', 'void test_x()', 'public void test_x() {'. A return type before the name,
# not a control keyword; a line that ends with ';' is a prototype or a call, not a definition.
_C_DEF_RE = re.compile(
    r'^\s*(?!(?:return|if|while|for|switch|else|case|do|goto|sizeof|assert|throw|await|yield|new|delete)\b)'
    r'(?:[A-Za-z_][A-Za-z0-9_:<>,]*[\s*&]+)+(test_[A-Za-z0-9_]+)\s*\((?!.*;\s*$)'
)


# bug 20261218-123919: 'blender ... --name test_src_mat --res 256 exits 0' named test_src_mat as a test.
# The value of a long command-line option ('--name test_x', '--name=test_x') is an argument, not a test. Short
# options stay: 'pytest -k test_x' does select a test.
_OPT_VALUE_RE = re.compile(r'(?:^|\s)--[A-Za-z][A-Za-z0-9_-]*(?:=|\s+)[`\'"]?$')
# bug 20261218 (route run 20261218-132608-1272067): the word list of a shell for-loop in a test command
# ('for t in test_a test_b; do python3 tests/$t.py; done') names scripts the command runs, not functions to define.
_FOR_LIST_RE = re.compile(r'\bfor\s+[A-Za-z_][A-Za-z0-9_]*\s+in\s+([^;\n]*?)\s*(?:;|\n|\bdo\b)')


def _for_list_spans(text):
    return [m.span(1) for m in _FOR_LIST_RE.finditer(text)]


def _contract_parts(item):
    item = item if isinstance(item, dict) else {}
    acceptance = item.get('acceptance') or []
    if not isinstance(acceptance, (list, tuple)):
        acceptance = [acceptance]
    return [str(item.get('goal') or '')] + [str(a or '') for a in acceptance]


def _norm(text):
    return ' '.join(str(text or '').split())


def contract_tests(item):
    """Ordered distinct names matching test_[A-Za-z0-9_]+ in goal and acceptance lines,
    excluding file names (followed by .ext or preceded by /; sentence-ending full stop counts)."""
    out = []
    seen = set()
    for text in _contract_parts(item):
        loops = _for_list_spans(text)
        for m in _TEST_RE.finditer(text):
            name = m.group(1) or m.group(2)
            if _OPT_VALUE_RE.search(text[:m.start()]) or _DOTTED_RE.search(text[:m.start()]):
                continue
            if any(a <= m.start() < b for a, b in loops):
                continue
            if name not in seen:
                seen.add(name)
                out.append(name)
    return out


def too_many_tests(item):
    """Return None when at most TEST_MAX distinct tests are named, else an error message."""
    names = contract_tests(item)
    if len(names) > TEST_MAX:
        return 'names %d tests (max %d): move the rest to a tests-only slice' % (len(names), TEST_MAX)
    return None


# bug 20261202-031912: 'rename test_old to test_new' made test_old a required test, so every attempt that
# did the rename was refused as missing_test. The source of a rename and a test the contract removes are not required.
_Q = r'[`\'"]?'
_SOURCE_RES = (
    re.compile(r'\brenam(?:e|es|ed|ing)\s+(?:the\s+)?(?:test\s+)?(?:from\s+)?' + _Q + r'(test_[A-Za-z0-9_]+)' + _Q
               + r'\s+(?:to|into|as)\b', re.I),
    re.compile(r'(test_[A-Za-z0-9_]+)' + _Q + r'\s*(?:->|=>|\u2192)\s*' + _Q + r'test_'),
    # bug 20261202-033542: 'Delete the legacy-only test function test_x' and 'If test_x is in this file,
    # delete it.' Up to 5 plain words may stand between the verb and the name, never a word that starts a new ask.
    re.compile(r'\b(?:remove|delete|drop)(?:s|d|ed)?\s+(?:(?!(?:and|or|then|but|add|write|create|keep|new)\b)'
               r'(?!test_)[A-Za-z][\w-]*\s+){0,5}' + _Q + r'(test_[A-Za-z0-9_]+)', re.I),
    re.compile(r'(test_[A-Za-z0-9_]+)' + _Q + r'[^.;]{0,80}?\b(?:delete|remove|drop)\s+it\b', re.I),
    re.compile(r'(test_[A-Za-z0-9_]+)' + _Q + r'\s+(?:is|are|gets?|must\s+be|should\s+be)\s+'
               r'(?:removed|deleted|dropped)\b', re.I),
)


def rename_sources(item):
    """Test names the contract renames away or removes: never required in the diff."""
    out = set()
    for text in _contract_parts(item):
        for rx in _SOURCE_RES:
            out.update(rx.findall(text))
    return out


# bug 20261202-035140: 'Remove every e2e=True argument' on a file that never had one; the self-check saw no
# removal hunk and refused a correct sub-slice. These are the code-like targets of removal clauses, so the engine can
# check the result tree: a target absent from the owned files after the change is a removal that is already met.
_C = r'(?:[^.;|\n]|\.(?=\S))'      # clause text: a full stop ends it only before a space (e2e.is_enabled)
_REMOVAL_RES = (
    re.compile(r'\b(?:remove|delete|drop|strip)(?:s|d|ed)?\b(' + _C + r'{0,200})', re.I),
    re.compile(r'\bno\s+(' + _C + r'{0,160}?)\s+(?:remains?|is\s+left|are\s+left|left)\b', re.I),
    # bug 20261202-040726: 'every `e2e=True` argument is removed' and 'nothing references e2e.is_enabled,
    # ... or the word `legacy`' gave no target, so 1.0.282 still refused the sub-slice
    re.compile(r'(' + _C + r'{1,160}?)\s+(?:is|are|gets?|must\s+be|should\s+be)\s+(?:removed|deleted|dropped|gone)\b',
               re.I),
    re.compile(r'\b(?:nothing|nowhere|no\s+(?:code|file|test|line|reference)s?)\s+(?:in\s+[^,.;]{1,40}\s+)?'
               r'(?:references?|mentions?|uses?|contains?|calls?|imports?)\s+(' + _C + r'{1,200})', re.I),
    re.compile(r'\bno\s+(?:references?|mentions?|uses?)\s+(?:to|of)\s+(' + _C + r'{1,200})', re.I),
)
# a negative acceptance grep ("! grep -nE 'legacy|e2e=|is_enabled' f.py"): its literal alternatives are targets
_NEG_GREP = re.compile(r'^\s*!\s*(?:git\s+)?grep\b[^\'"]*([\'"])(.+?)\1')
_FILE_EXT = re.compile(r'\.(?:py|pyi|js|mjs|cjs|ts|tsx|jsx|md|json|rs|go|toml|ya?ml|txt|sh|html|css|cfg|ini|lock)$', re.I)
_TOKEN = re.compile(r'`([^`\n]+)`|([A-Za-z_][\w.]*(?:=[\w.\'"]+)?)')


def removal_targets(item):
    """Ordered distinct code-like targets of the contract's removal clauses ('remove every e2e=True argument',
    'no LEGACY_FLAG remains'): backticked text, or a token with '_', '=', '.', a digit or an inner capital.
    File names are left out. Pure: no I/O."""
    out = []
    for text in _contract_parts(item):
        neg = _NEG_GREP.match(text)
        if neg:
            for alt in neg.group(2).split('|'):
                alt = alt.replace('\\b', '').strip('^$ ')
                if len(alt) >= 3 and not re.search(r'[\[\](){}*+?\\]', alt) and alt not in out:
                    out.append(alt)
            continue
        for rx in _REMOVAL_RES:
            for clause in rx.findall(text):
                # the passive form captures from the start of the sentence: keep the last list item only
                clause = re.split(r',|\)|\band\b|\bthen\b', clause)[-1] if rx is _REMOVAL_RES[2] else clause
                clause = re.sub(r'\S*/\S*', ' ', clause)      # paths (the clause may end inside 'x/y.py')
                for tick, word in _TOKEN.findall(clause):
                    tok = (tick or word).strip().rstrip('.,:')
                    if not tok or _FILE_EXT.search(tok) or '/' in tok:
                        continue
                    if not tick and not re.search(r'[_=.0-9]|.[A-Z]', tok):
                        continue
                    if tok not in out:
                        out.append(tok)
    return out


# bug 20261202-042645: a sub-slice contract said 'Every request to a path starting with /artifacts/file must
# assert status 404' and 'Keep every ... path-traversal ... test' for a file with no such request or test (they are in
# the sibling's file); the self-check called it unmet. A quantified clause about things the file never had is met.
_QUANT_RE = re.compile(r'(?=\b(?:every|each|all|any)\s+(' + _C + r'{1,200}))', re.I)   # overlapping: 'any' in 'every'
_QUANT_END = re.compile(r'\s(?:must|should|shall|is|are|has|have|gets?|needs?|stays?|remains?|to\s+(?:be|use))\b'
                        r'|[,:]\s*(?:with|including|so|then|build|and\s+(?:keep|use|build))\b|:', re.I)
_QUANT_TOKEN = re.compile(r'(/[\w.-]+(?:/[\w.-]+)+)|\b([a-z][a-z0-9]*(?:-[a-z0-9]+)+)\b', re.I)


def quantified_targets(item):
    """Ordered distinct subjects of 'every/each/all/any X' clauses: URL-like paths ('/artifacts/file'),
    hyphenated words ('path-traversal') and the code-like tokens removal_targets takes. File names are left out.
    Pure: no I/O."""
    out = []
    for text in _contract_parts(item):
        for clause in _QUANT_RE.findall(text):
            end = _QUANT_END.search(clause)
            clause = clause[:end.start()] if end else clause
            for path, hyph in _QUANT_TOKEN.findall(clause):
                tok = (path or hyph).rstrip('.')
                if tok and not _FILE_EXT.search(tok) and tok not in out and (path or not hyph[0].isdigit()):
                    out.append(tok)
            for tick, word in _TOKEN.findall(re.sub(r'\S*/\S*', ' ', clause)):
                tok = (tick or word).strip().rstrip('.,:')
                if not tok or _FILE_EXT.search(tok) or (not tick and not re.search(r'[_=.0-9]|.[A-Z]', tok)):
                    continue
                if tok not in out:
                    out.append(tok)
    return out


def loose_pattern(target):
    """An ERE for git grep -i -E: a hyphenated word also matches '_', ' ' or nothing between its parts
    ('path-traversal' finds test_path_traversal); any other target matches literally."""
    if re.fullmatch(r'[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+', target):
        return '[-_ ]?'.join(re.escape(p) for p in target.split('-'))
    return re.escape(target)


_UNITTEST_RE = re.compile(r'-m\s+unittest\b([^;&|\n]*)')


def unittest_modules(item):
    """test_* names given as module arguments to 'python -m unittest' in the contract (bug 20261215-050056):
    a test module, met by its file, not by a def."""
    out = set()
    for text in _contract_parts(item):
        for args in _UNITTEST_RE.findall(text):
            # bug 20261218-123029: a dotted module path (pipeline.tests.test_textures_pbr) names a
            # module too; in pkg.test_mod.TestCase.test_method the parts after the class are methods, not modules
            for token in re.findall(r'(?<![A-Za-z0-9_./])[A-Za-z_][A-Za-z0-9_.]*', args):
                for part in token.split('.'):
                    if part[:1].isupper():
                        break
                    if re.fullmatch(r'test_[A-Za-z0-9_]+', part):
                        out.add(part)
    return out


# bug CP722: a JS test registered by its name, "await check('test_x', ...)", was refused as missing_test
_JS_DEF_RE = re.compile(r"""^\s*(?:await\s+)?(?:check|test|it)\s*\(\s*(['"`])(test_[A-Za-z0-9_]+)\1""")


def missing_tests(item, diff_text, exists=None):
    """contract_tests(item) names, except rename sources and removed tests (rename_sources), that no added diff
    line ('+' line, not '+++') defines with def/function/fn/func NAME, or as a C-style function
    definition (return type, NAME, '('; no trailing ';'), and for which exists(name) is false or
    exists is None."""
    gone = rename_sources(item)
    names = [n for n in contract_tests(item) if n not in gone]
    if not names:
        return []
    modules = unittest_modules(item)
    defined = set()
    for line in str(diff_text or '').splitlines():
        # bug 20261215-050056: 'python3 -m unittest test_cache' names a test module, not a function:
        # a diff that adds or changes the file test_cache.<ext> meets it
        if line.startswith(('+++ ', '--- ', 'diff --git ')):
            defined.update(n for n in _MODULE_RE.findall(line) if n in modules)
            continue
        if not line.startswith('+'):
            continue
        match = _DEF_RE.match(line[1:]) or _C_DEF_RE.match(line[1:])
        if match:
            defined.add(match.group(1))
        registered = _JS_DEF_RE.match(line[1:])
        if registered:
            defined.add(registered.group(2))
    return [n for n in names if n not in defined and not (exists is not None and exists(n))]


def quote_in_contract(quote, item):
    """True when the whitespace-normalized quote has 8+ chars and is a substring of the
    whitespace-normalized goal plus acceptance text."""
    norm_quote = _norm(quote)
    if len(norm_quote) < 8:
        return False
    return norm_quote in _norm('\n'.join(_contract_parts(item)))


def split_defects(recs, item):
    """Partition defect records into (kept, judge_wrong) by whether rec['quote'] is in the contract."""
    kept = []
    judge_wrong = []
    for rec in recs or []:
        quote = rec.get('quote') if isinstance(rec, dict) else ''
        if quote_in_contract(quote, item):
            kept.append(rec)
        else:
            judge_wrong.append(rec)
    return kept, judge_wrong
