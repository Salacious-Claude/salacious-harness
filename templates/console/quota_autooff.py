"""Quota auto-off: switch codex or gemini off at a hard forecast and back on when that meter resets.

step() lifts only an off it set itself: the providers-off row must still carry by == 'quota-forecast' and the same
'since' text as the marker in autooff.json. Times (now, reset_at, off_at, last_on) are epoch seconds; 'since' is the
'YYYY-MM-DD HH:MM' text written by templates/harness/providers.py and is only ever compared as a string.
"""
import json
import math
import os
import tempfile

from quota_forecast import state_dir

__all__ = ["METER_PROVIDER", "step"]

METER_PROVIDER = {
    "codex5h": "codex",
    "codexwk": "codex",
    "geminipro5h": "gemini",
    "geminiprowk": "gemini",
}
PROVIDERS = tuple(dict.fromkeys(METER_PROVIDER.values()))
REOFF_GUARD_S = 600  # no new auto-off this soon after an auto-on
HARD_STEPS = 2  # consecutive hard evaluations before an auto-off
BY = "quota-forecast"
STATE_FILE = "autooff.json"
LOG_FILE = "autooff.log.jsonl"
CAP_FILE = "gemini_cap.json"  # the owner's Gemini week override, written by ./hx gemini-cap


def _is_number(value):
    """True for a finite int or float that is not a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_marker(value):
    return (
        isinstance(value, dict)
        and isinstance(value.get("meter"), str)
        and _is_number(value.get("reset_at"))
        and isinstance(value.get("since"), str)
        and _is_number(value.get("off_at"))
    )


def _dict(value):
    return value if isinstance(value, dict) else {}


# section of autooff.json -> (keys step() uses, check every value in the section must pass)
SECTIONS = {
    "markers": (PROVIDERS, _is_marker),
    "last_on": (PROVIDERS, _is_number),
    "hard": (tuple(METER_PROVIDER), _is_count),
}


def _load():
    """Read autooff.json. A missing, unreadable or in any part invalid file counts as empty state."""
    empty = {name: {} for name in SECTIONS}
    try:
        raw = json.loads((state_dir() / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return empty
    if not isinstance(raw, dict):
        return empty
    state = {}
    for name, (keys, valid) in SECTIONS.items():
        section = raw.get(name, {})
        if not isinstance(section, dict) or not all(valid(value) for value in section.values()):
            return empty
        state[name] = {key: value for key, value in section.items() if key in keys}
    return state


def _save(state):
    folder = state_dir()
    fd, tmp = tempfile.mkstemp(prefix=STATE_FILE + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, folder / STATE_FILE)
    except BaseException:
        os.unlink(tmp)
        raise


def _log(entries):
    if not entries:
        return
    with open(state_dir() / LOG_FILE, "a", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry) + "\n")


def _expire(state, now, providers_mod):
    """Remove each marker whose reset has passed; lift the off only when the row is still the one step() wrote.

    Returns (log entries, providers whose row was gone or not ours: no new off in this step).
    """
    entries, excluded = [], set()
    for provider, marker in list(state["markers"].items()):
        if now < marker["reset_at"]:
            continue
        row = providers_mod.state().get(provider)
        ours = row is not None and row.get("since") == marker["since"] and row.get("by") == BY
        if ours:
            providers_mod.set_off(provider, False, BY)
            state["last_on"][provider] = now
        else:
            excluded.add(provider)
            for key, owner in METER_PROVIDER.items():
                if owner == provider:
                    state["hard"][key] = 0
        del state["markers"][provider]
        entries.append({"ts": now, "action": "on" if ours else "drop_marker", "provider": provider,
                        "meter": marker.get("meter"), "reset_at": marker["reset_at"], "since": marker["since"]})
    return entries, excluded


def _count_hard(state, meters):
    for key in METER_PROVIDER:
        hard = _dict(meters.get(key)).get("state") == "hard"
        state["hard"][key] = state["hard"].get(key, 0) + 1 if hard else 0


def _gemini_cap(now):
    """Percent of the active Gemini week override (./hx gemini-cap), or None.

    The same check as read_cap in templates/harness/provider_week.py, which this module does not import.
    """
    try:
        raw = json.loads((state_dir() / CAP_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    percent, until = _dict(raw).get("percent"), _dict(raw).get("until")
    if not _is_number(percent) or not _is_number(until) or not 1 <= percent <= 100 or until <= now:
        return None
    return percent


def _below_cap(provider, pct, now):
    """True for a gemini meter whose pct is below the active override percent."""
    if provider != "gemini" or not _is_number(pct):
        return False
    cap = _gemini_cap(now)
    return cap is not None and pct < cap


def _lift_under_cap(state, meters, now, providers_mod):
    """Lift our own Gemini week off when the owner set a cap after it and the week is still below that cap.
    A cap only stops new offs, so without this the off made at the 90% line would hold until the reset.
    """
    marker = state["markers"].get("gemini")
    if not marker or marker.get("meter") != "geminiprowk":
        return []
    try:
        set_at = (state_dir() / CAP_FILE).stat().st_mtime
    except OSError:
        return []
    pct = _dict(meters.get("geminiprowk")).get("pct")
    if set_at <= marker["off_at"] or not _below_cap("gemini", pct, now):
        return []
    row = providers_mod.state().get("gemini")
    if row is None or row.get("since") != marker["since"] or row.get("by") != BY:
        return []
    providers_mod.set_off("gemini", False, BY)
    del state["markers"]["gemini"]
    return [{"ts": now, "action": "on", "provider": "gemini", "meter": "geminiprowk",
             "reset_at": marker["reset_at"], "since": marker["since"], "reason": "gemini_cap"}]


def _skip_reason(state, provider, reset_at, now, excluded, providers_mod):
    """Why the provider must not be switched off now, or None when it may be."""
    if provider in excluded:
        return "row_changed"
    if provider in state["markers"]:
        return "marker_exists"
    if provider in providers_mod.state():
        return "already_off"
    last_on = state["last_on"].get(provider)
    if last_on is not None and abs(now - last_on) <= REOFF_GUARD_S:
        return "recently_on"
    if not _is_number(reset_at):  # without a reset time the off could never be lifted
        return "no_reset_at"
    return None


def _switch_off(state, meters, now, excluded, providers_mod):
    """Switch off each provider with a meter that was hard in HARD_STEPS consecutive steps."""
    entries = []
    for key, provider in METER_PROVIDER.items():
        if state["hard"][key] < HARD_STEPS:
            continue
        reset_at = _dict(meters.get(key)).get("reset_at")
        entry = {"ts": now, "action": "off", "provider": provider, "meter": key, "reset_at": reset_at}
        reason = _skip_reason(state, provider, reset_at, now, excluded, providers_mod)
        if not reason and _below_cap(provider, _dict(meters.get(key)).get("pct"), now):
            reason = "below_gemini_cap"
        if reason:
            entries.append({**entry, "action": "skip_off", "reason": reason})
            continue
        providers_mod.set_off(provider, True, BY)
        since = _dict(providers_mod.state().get(provider)).get("since")
        if isinstance(since, str):  # else the row is already gone again: there is no off of ours to lift
            state["markers"][provider] = {"meter": key, "reset_at": reset_at, "since": since, "off_at": now}
        entries.append({**entry, "since": since})
    return entries


def step(forecast, now, providers_mod):
    """Run one auto-off evaluation and return its actions and decisions (the same dicts the log gets).

    forecast is {as_of, meters: {key: {state, eta_s, rate_per_h, pct, reset_at}}}. providers_mod is
    templates/harness/providers.py or anything with its state() -> {name: {since, by}} and set_off(name, off, by);
    the module owns the path of the providers-off file.
    """
    state = _load()
    meters = _dict(_dict(forecast).get("meters"))
    entries, excluded = _expire(state, now, providers_mod)
    entries += _lift_under_cap(state, meters, now, providers_mod)
    _count_hard(state, meters)
    entries += _switch_off(state, meters, now, excluded, providers_mod)
    _save(state)
    _log(entries)
    return entries
