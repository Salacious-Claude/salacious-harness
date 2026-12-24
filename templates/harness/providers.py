#!/usr/bin/env python3
"""Manual provider switch: one machine-wide file that turns Codex or Gemini off in every project.

Owner 2026-11-24: "for the rest of the Codex reset ... we need to not use codex ... /codex off or /gemeni off,
claude is the main AI llm we use so it needs to always be on." A provider turned off by hand is skipped by
`./hx route` and `./hx codex add|run|resume` refuses; turning it off counts as the owner's fallback approval
(owner "yes", docs/STANDING.md Model routing), so its work moves to the next model with no Fallback ask.

  ./hx provider off codex|gemini|gemini_free   turn it off
  ./hx provider on codex|gemini|gemini_free    turn it back on
  ./hx provider [status]           show the switch (exit 0)

codex = the Codex CLI (OpenAI: Sol, Luna, Astra). gemini = the Gemini CLI agy on the Pro plan (Neon, Hydrogen,
Carbon). The free lane (gemini_free: Flash-Lite on the API key for the route router, scout, checks and web reading,
plus ./hx digest and ./hx explore) has its own switch (owner 2026-12-03, "Separate switch"): `gemini off` leaves it
on; `gemini_free off` stops it everywhere (route falls to Haiku/Luna or skips the free-only check with a note;
digest and explore exit 2). Claude can never be turned off.
"""
import json, os, sys, time

FILE = os.path.expanduser(os.environ.get('HARNESS_PROVIDERS_FILE') or '~/.claude/harness-providers-off.json')
NAMES = {'codex': 'openai', 'gemini': 'gemini', 'gemini_free': 'gemini_free'}   # switch name -> route.py provider
# Machine-wide switches that are not model lanes: same file and same off|on path as codex, never in off_providers().
# proposer = the always-on proposer daemon (docs/specs/2026-12-16-proposer-always-on-design.md Goal 7); default on.
EXTRA = ('proposer',)
SWITCHES = tuple(NAMES) + EXTRA
ALWAYS_ON = ('claude', 'anthropic', 'opus', 'fable', 'sonnet', 'haiku')
# Project config: a public install (PUBLIC_RELEASE marker) writes "labs": {"codex": false, "gemini": false}, so a
# new user's project runs on Claude only until they turn a lab on (./hx provider on codex|gemini).
CONFIG = os.environ.get('HARNESS_CONFIG') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')


def _config():
    try:
        with open(CONFIG) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def labs_off():
    """Switch names the project config turns off ("labs": {name: false})."""
    labs = _config().get('labs')
    return {k for k, v in labs.items() if k in NAMES and v is False} if isinstance(labs, dict) else set()


def state():
    """{name: {'since', 'by'}} for each provider turned off. A broken file turns nothing off."""
    try:
        with open(FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v if isinstance(v, dict) else {} for k, v in d.items() if k in SWITCHES} if isinstance(d, dict) else {}


def off_providers():
    """The route.py provider ids turned off, e.g. {'openai'}. Never 'proposer' (not a model lane)."""
    return {NAMES[k] for k in set(state()) | labs_off() if k in NAMES}


def proposer_enabled():
    """False only when the proposer switch is off (./hx provider off proposer); True otherwise (default on)."""
    return 'proposer' not in state()


def free_lane_off():
    """True when the owner turned the free lane off (./hx provider off gemini_free)."""
    return 'gemini_free' in off_providers()


def why(provider):
    """'' or the reason a route.py provider is off."""
    for name, row in state().items():
        if NAMES.get(name) == provider:
            return 'turned off by the owner since %s (./hx provider on %s)' % (row.get('since') or '?', name)
    for name in labs_off():
        if NAMES[name] == provider:
            return 'project default (Claude only) (./hx provider on %s)' % name
    return ''


def guard(name, what):
    """Exit 4 with a message when NAME is off; return otherwise."""
    row = state().get(name)
    if row is None:
        return
    sys.stderr.write('provider switch: %s refused: %s is turned off since %s. The owner turns it on with '
                     './hx provider on %s.\n' % (what, name, row.get('since') or '?', name))
    raise SystemExit(4)


def set_off(name, off, by=''):
    d = state()
    if off:
        d[name] = {'since': time.strftime('%Y-%m-%d %H:%M'), 'by': by or os.path.basename(os.getcwd())}
    else:
        d.pop(name, None)
    os.makedirs(os.path.dirname(FILE) or '.', exist_ok=True)
    tmp = FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, FILE)
    cfg = _config()
    if not off and isinstance(cfg.get('labs'), dict):
        cfg['labs'][name] = True
        tmp = CONFIG + '.tmp'
        with open(tmp, 'w') as f:
            f.write(json.dumps(cfg, indent=1) + '\n')
        os.replace(tmp, CONFIG)
    return d


def line():
    d = state()
    return ', '.join('%s %s' % (n, 'OFF since %s' % d[n].get('since', '?') if n in d else 'on')
                     for n in NAMES) + ', claude on (always)' + ''.join(
        ', %s %s' % (n, 'OFF since %s' % d[n].get('since', '?') if n in d else 'on') for n in EXTRA)


def main(argv):
    if argv in ([], ['status']):
        print('providers: ' + line())
        return 0
    if len(argv) == 2 and argv[0] in ('off', 'on'):
        name = argv[1].lower()
        if name in ALWAYS_ON:
            print('provider switch: claude is the main model and is always on; it cannot be turned off.')
            return 2
        if name in SWITCHES:
            set_off(name, argv[0] == 'off')
            print('providers: ' + line())
            return 0
    print(__doc__.strip())
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
