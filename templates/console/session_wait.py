"""What a Claude Code pane waits for, read from its captured screen text (stdlib only).

classify() fails closed: 'input' needs a positive match of the idle input box, an empty prompt line framed by
the box's own top and bottom border. A draft in the box, a shell prompt or an unknown screen is 'unknown'.
"""
import re

ESCAPES = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
RULE = re.compile(r'^\s*[╭╰├┌└]?[─━]{3,}')
POINTER = re.compile(r'^[❯>](?:\s|$)')
OPTION = re.compile(r'^(?:[❯>]\s*)?\d+[.)]\s+\S')
PICKED = re.compile(r'^[❯>]\s*\d+[.)]\s+\S')
IDLE = re.compile(r'^[❯>](?:\s*|\s+Try ".*)$')
# Key hints under a dialog. Not 'esc to interrupt' (busy) nor '↓ to manage' (normal footer).
HINT = re.compile(r'(?:^|[·(,]\s*|\bpress )(?:'
                  r'(?:enter|return|space) to (?:confirm|select|continue|submit|set|apply|toggle|view|open|change|save)'
                  r'|esc(?:ape)? to (?:cancel|exit|close|go back|dismiss|reject)'
                  r'|(?:↑\s*/?\s*↓|arrow keys|arrows) to (?:navigate|select|move|adjust|change)'
                  r'|type to (?:filter|search))\b', re.I)
SELECT_HINT = re.compile(r'\benter to select\b', re.I)

SPINNER = re.compile(r'^(?:[·✢✳✶✻✽∗*]\s+\S.*|●\s+\S+)(?:…|\.\.\.)(?:\s|$)')
INTERRUPT = re.compile(r'(?:^|[(·]\s*)(?:esc|ctrl\+c) to interrupt\b', re.I)

TRUST = re.compile(r'\btrust (?:the files in )?this folder\b|\bquick safety check\b', re.I)
TRUST_LINE = re.compile(r'^(?:do you )?trust (?:the files in )?this folder\b|^quick safety check\b', re.I)
LOGIN = re.compile(r'^select login method\b|^paste code here if prompted\b|^browser didn.t open\b'
                   r'|^login successful\b.*\benter\b|\bnot logged in\b.*/login\b|^please run /login\b', re.I)
LOGIN_LINE = re.compile(r'^(?:please )?(?:log|sign)[ -]in\b|^login$', re.I)
QUESTION = re.compile(r'^(?:[❯>]\s*)?(?:\d+[.)]\s*)?(?:\[.\]\s*)?(?:type something|chat about this)\b'
                      r'|^review your answers\b|^ready to submit your answers\b', re.I)
QUESTION_TAB = re.compile(r'^(?:←\s*)?[☐☒]\s+\S')
PERMISSION = re.compile(r'^do you want to\b|^would you like to proceed\b|\brequires? (?:your )?(?:approval|permission)\b'
                        r'|^(?:[❯>]\s*)?\d+[.)]\s+(?:yes, (?:and|allow)\b|no, and tell claude\b)', re.I)
PERMISSION_LINE = re.compile(r'^do you want to\b|^would you like to proceed\b', re.I)
COMMAND_ROW = re.compile(r'^/[\w:-]+(?:\s{2,}|$)')
# Claude Code has exited and a shell prompt follows its last drawn box.
SHELL = re.compile(r'^resume this session with\b|^\S+@\S+:\S*[$#](?:\s|$)|[$#]$|^[❯>]', re.I)

MODE = re.compile(r"^(?:[⏵⏸]+\s*)?(bypass permissions|accept edits|plan mode|auto mode|don['’]t ask|manual mode) on\b", re.I)
# Same names as the transcript's permissionMode.
MODES = {'bypass permissions': 'bypassPermissions', 'accept edits': 'acceptEdits', 'plan mode': 'plan',
         'auto mode': 'auto', "don't ask": 'dontAsk', 'manual mode': 'default'}
SHELLS = re.compile(r'(?:^|[·,(]\s*)(\d+) (?:background |bg )?(?:shells?|bash(?:es)?)\b', re.I)


def _lines(screen_text):
    """(raw lines, the same lines without box sides and outer space); trailing blank lines dropped."""
    if not isinstance(screen_text, str):
        return [], []
    text = ESCAPES.sub('', screen_text).replace('\u00a0', ' ').rstrip()
    raw = [line.rstrip() for line in text.splitlines()]
    return raw, [line.strip(' \t│┃') for line in raw]


def _box(raw, lines):
    """(prompt line, bottom border) of the input box, idle or with a draft; None unless it is the last frame."""
    rules = [i for i, line in enumerate(raw) if RULE.match(line)]
    if len(rules) < 2:
        return None
    top, bottom = rules[-2:]
    return (top + 1, bottom) if bottom > top + 1 and POINTER.match(lines[top + 1]) else None


def _after(raw, lines, marks):
    """Index of the last line above the last border that starts with one of marks (0 when none).

    Rows below that border are footer or agent rows, never conversation."""
    last = max((i for i, line in enumerate(raw) if RULE.match(line)), default=0)
    return max((i for i in range(last) if lines[i].startswith(marks)), default=0)


def _options(lines, start, box):
    """True when a selected numbered option has another option near it (one alone may be a sent message)."""
    for i in range(start, len(lines)):
        if PICKED.match(lines[i]) and not (box and i == box[0]):
            near = range(max(start, i - 8), min(len(lines), i + 9))
            if any(j != i and OPTION.match(lines[j]) for j in near):
                return True
    return False


def classify(screen_text):
    """'input', 'busy', 'permission', 'question', 'menu', 'trust', 'login' or 'unknown' for one screen."""
    raw, lines = _lines(screen_text)
    if not any(lines):
        return 'unknown'
    box = _box(raw, lines)
    turn = _after(raw, lines, ('●', '⏺'))
    spinners = [i for i in range(turn, len(lines)) if SPINNER.match(lines[i])]
    busy = bool(spinners) or any(INTERRUPT.search(line) for line in lines[turn:])

    # A dialog is only live below the last conversation row; a sent numbered list above a spinner is not one.
    start = _after(raw, lines, ('●', '⏺', '⎿'))
    if box:
        start = max([start] + [i for i in spinners if i < box[0]])
    live = lines[start:]

    def shows(pattern):
        return any(pattern.search(line) for line in live)

    if shows(LOGIN):
        return 'login'
    if _options(lines, start, box) or shows(HINT):
        if shows(TRUST):
            return 'trust'
        if shows(LOGIN_LINE):
            return 'login'
        if shows(QUESTION) or shows(SELECT_HINT) and (
                shows(QUESTION_TAB) or any(line.endswith('?') for line in live)):
            return 'question'
        return 'permission' if shows(PERMISSION) else 'menu'
    if box and lines[box[0]][1:].strip().startswith('/') and any(
            COMMAND_ROW.match(line) for line in lines[box[1] + 1:]):
        return 'menu'
    if busy:
        return 'busy'
    if box:
        idle = (IDLE.match(lines[box[0]]) and not any(lines[box[0] + 1:box[1]])
                and not any(SHELL.search(line) for line in lines[box[1] + 1:]))
        return 'input' if idle else 'unknown'
    # No box at all: the prompt's own words are enough, even with its options cut off.
    for kind, pattern in (('trust', TRUST_LINE), ('login', LOGIN_LINE), ('permission', PERMISSION_LINE)):
        if shows(pattern):
            return kind
    return 'unknown'


def screen_facts(screen_text):
    """permission_mode and bg_shells from the footer row; None for each one the footer does not show."""
    raw, lines = _lines(screen_text)
    box = _box(raw, lines)
    facts = dict(permission_mode=None, bg_shells=None)
    for line in lines[box[1] + 1:] if box else lines[-1:]:
        mode, shells = MODE.search(line), SHELLS.search(line)
        if mode and facts['permission_mode'] is None:
            facts['permission_mode'] = MODES[mode.group(1).lower().replace('’', "'")]
        if shells and facts['bg_shells'] is None:
            facts['bg_shells'] = int(shells.group(1))
    return facts
